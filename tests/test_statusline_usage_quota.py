"""Token usage the hook sends with live-ingest, and quota snapshots pushed to `POST {api}/sessions/manager/quotas`."""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from statusline import agy, codex, hook, ld_task, quota_push, status_line


@pytest.fixture
def api():
    """A local stand-in answering every POST with `answer` (an object, `(status, object)`, or callable `(path, body)`)."""
    calls: list[tuple[str, dict, dict]] = []
    state = SimpleNamespace(answer={"ok": True})

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = json.loads(raw) if raw.strip() else {}
            calls.append((self.path, body, dict(self.headers)))
            ans = state.answer(self.path, body) if callable(state.answer) else state.answer
            status, obj = ans if isinstance(ans, tuple) else (200, ans)
            data = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}/ld/v1", port=server.server_port, calls=calls, state=state)
    server.shutdown()


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    for key in ("LD_API", "LD_API_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("STATUSLINE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(ld_task, "glob", lambda _key: None)
    monkeypatch.setattr(quota_push, "AGY_DAEMON", tmp_path / "agy-daemon")


def _quota_posts(api) -> list[dict]:
    return [snap for path, body, _ in api.calls if path.endswith("/sessions/manager/quotas") for snap in body["snapshots"]]


# region - extraction
def test_claude_rate_limits_become_two_snapshots_with_cost():
    data = {"rate_limits": {"five_hour": {"used_percentage": 23.5, "resets_at": 1767000000},
                            "seven_day": {"used_percentage": 61, "resets_at": 1767500000}},
            "cost": {"total_cost_usd": 4.2}}
    snaps = quota_push.extract_claude_rate_limits(data, host="box")
    assert [(s["bucket"], s["window_label"], s["used_pct"], s["remaining_pct"]) for s in snaps] == [
        ("five_hour", "5h", 23.5, 76.5), ("seven_day", "7d", 61.0, 39.0)]
    assert snaps[0]["provider"] == "anthropic" and snaps[0]["harness"] == "cc" and snaps[0]["host"] == "box"
    assert snaps[0]["resets_at"].startswith("2025-12-29T09:20:00") and snaps[0]["raw_json"]["total_cost_usd"] == 4.2
    assert quota_push.extract_claude_rate_limits({}) == []


def test_codex_rate_limits_from_status_line_snaps_and_transcript_windows(monkeypatch):
    monkeypatch.setattr(quota_push.time, "time", lambda: 1_000_000.0)
    line = quota_push.extract_codex_rate_limits([{"limit_id": "codex", "primary_limit": {"used_percent": 12, "window_minutes": 300},
                                                  "secondary_limit": {"used_percent": 40, "resets_at": 1767000000}}])
    assert [(s["bucket"], s["window_label"], s["used_pct"]) for s in line] == [
        ("primary_limit", "5h", 12.0), ("secondary_limit", "secondary_limit", 40.0)]
    transcript = quota_push.extract_codex_rate_limits({"primary": {"used_percent": 3.0, "window_minutes": 10080, "resets_in_seconds": 60},
                                                       "plan_type": "pro"})
    assert [(s["bucket"], s["window_label"], s["provider"], s["harness"]) for s in transcript] == [("primary_limit", "7d", "openai", "cx")]
    assert transcript[0]["resets_at"].startswith("1970-01-12T13:47:40") and transcript[0]["raw_json"]["plan_type"] == "pro"
    other = quota_push.extract_codex_rate_limits([{"limit_id": "spark", "primary_limit": {"used_percent": 1}}])
    assert other[0]["bucket"] == "spark/primary_limit"


def _in(**delta) -> str:
    return (datetime.now(timezone.utc) + timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_agy_quotas_read_retrieve_user_quota_summary_for_all_windows(tmp_path, api):
    gem_wk, gem_5h, cl_wk = _in(days=5, hours=18), _in(minutes=50), _in(days=1, hours=20)
    summary_payload = {"response": {"groups": [
        {"displayName": "Gemini Models", "buckets": [
            {"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.813, "resetTime": gem_wk,
             "description": "5 days, 18 hours"},
            {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.822, "resetTime": gem_5h},
        ]},
        {"displayName": "Claude and GPT models", "buckets": [
            {"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 0.245, "resetTime": cl_wk},
            {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 1},  # .. untouched 100% bucket omits resetTime
        ]},
    ]}}
    status_payload = {"userStatus": {
        "email": "someone@example.invalid",
        "userTier": {"name": "Google AI Ultra"},
        "planStatus": {"planInfo": {"planName": "Pro"}, "availablePromptCredits": 500, "availableFlowCredits": 100},
    }}
    api.state.answer = lambda path, _body: summary_payload if path == quota_push.AGY_QUOTA_SUMMARY else status_payload
    daemon = tmp_path / "agy-daemon"
    daemon.mkdir()
    (daemon / "ls_dead.json").write_text(json.dumps({"httpPort": 1, "csrfToken": "old"}))
    time.sleep(0.01)
    (daemon / "ls_live.json").write_text(json.dumps({"httpPort": api.port, "csrfToken": "tok"}))
    snaps = quota_push.discover_agy_quotas(timeout=2)
    assert [(s["bucket"], s["window_label"], round(s["remaining_pct"], 1), s["resets_at"], s["account"]) for s in snaps] == [
        ("claude", "5h", 100.0, None, "someone@example.invalid"),
        ("claude", "7d", 24.5, cl_wk, "someone@example.invalid"),
        ("gemini", "5h", 82.2, gem_5h, "someone@example.invalid"),
        ("gemini", "7d", 81.3, gem_wk, "someone@example.invalid"),
    ]
    assert snaps[3]["raw_json"]["user_tier"] == "Google AI Ultra"
    assert snaps[3]["raw_json"]["plan_name"] == "Pro"
    assert snaps[3]["raw_json"]["bucket_id"] == "gemini-weekly"
    assert [p for p, _, _ in api.calls] == [quota_push.AGY_QUOTA_SUMMARY, quota_push.AGY_STATUS]
    assert all(b == {} and h["X-Codeium-Csrf-Token"] == "tok" and h["Connect-Protocol-Version"] == "1" for _, b, h in api.calls)
    (daemon / "ls_live.json").unlink()
    with pytest.raises(OSError):
        quota_push.discover_agy_quotas(timeout=0.3)  # .. only a dead hub's file left: the failure, not an empty answer


def test_agy_explicit_window_never_guesses_from_reset_time_and_rejects_missing_window(tmp_path, api):
    # .. weekly bucket resetting in 4 hours STILL keeps window_label='7d', and omitted remainingFraction is 0% left
    soon = _in(hours=4)
    summary_payload = {"response": {"groups": [
        {"displayName": "Gemini Models", "buckets": [
            {"bucketId": "gemini-weekly", "window": "weekly", "resetTime": soon},
        ]},
    ]}}
    api.state.answer = lambda path, _b: summary_payload if path == quota_push.AGY_QUOTA_SUMMARY else {"userStatus": {}}
    daemon = tmp_path / "agy-daemon"
    daemon.mkdir()
    (daemon / "ls.json").write_text(json.dumps({"httpPort": api.port, "csrfToken": "tok"}))
    snaps = quota_push.discover_agy_quotas(timeout=2)
    assert [(s["bucket"], s["window_label"], s["used_pct"], s["remaining_pct"]) for s in snaps] == [("gemini", "7d", 100.0, 0.0)]

    # .. missing window field raises ValueError instead of guessing
    bad = {"response": {"groups": [{"displayName": "Gemini Models", "buckets": [{"bucketId": "gemini-weekly", "remainingFraction": 0.5}]}]}}
    api.state.answer = lambda path, _b: bad if path == quota_push.AGY_QUOTA_SUMMARY else {"userStatus": {}}
    with pytest.raises(ValueError, match="without window"):
        quota_push.discover_agy_quotas(timeout=2)

    # .. empty summary raises ValueError instead of silently succeeding
    api.state.answer = lambda path, _b: {"response": {"groups": []}} if path == quota_push.AGY_QUOTA_SUMMARY else {"userStatus": {}}
    with pytest.raises(ValueError, match="no quota buckets"):
        quota_push.discover_agy_quotas(timeout=2)


def test_push_quotas_sends_both_5h_and_7d_for_same_bucket_without_self_gating(api):
    snaps = [
        quota_push.snapshot("google", "agy", "gemini", "7d", 18.7, _in(days=5), host="box", account="a@example.invalid"),
        quota_push.snapshot("google", "agy", "gemini", "5h", 17.8, _in(minutes=50), host="box", account="a@example.invalid"),
        quota_push.snapshot("google", "agy", "claude", "7d", 75.5, _in(days=1), host="box", account="a@example.invalid"),
        quota_push.snapshot("google", "agy", "claude", "5h", 0.0, None, host="box", account="a@example.invalid"),
    ]
    assert quota_push.push_quotas(snaps, api_url=api.url) is True
    assert [(s["bucket"], s["window_label"]) for s in _quota_posts(api)] == [
        ("gemini", "7d"), ("gemini", "5h"), ("claude", "7d"), ("claude", "5h"),
    ]
    assert quota_push.push_quotas(snaps, api_url=api.url) is False


def test_idle_claude_terminals_do_not_push_stale_rate_limits_or_block_active_siblings(tmp_path, api):
    idle_log = tmp_path / "idle.jsonl"
    idle_log.write_text("{}\n")
    old_mtime = time.time() - 600
    os.utime(idle_log, (old_mtime, old_mtime))

    # .. 1. Unseen terminal with old transcript mtime (>120s) is idle: skipped without stamping host probe gate
    idle_stale = {"session_id": "cc-old-idle", "transcript_path": str(idle_log),
                  "cost": {"total_cost_usd": 1.29, "total_api_duration_ms": 5000},
                  "rate_limits": {"seven_day": {"used_percentage": 1.0}}}
    assert quota_push.push_claude_rate_limits(idle_stale, api_url=api.url) is False
    assert _quota_posts(api) == []

    # .. 2. Zero-usage newly opened terminal: skipped without blocking active siblings
    zero_cc = {"session_id": "cc-zero", "cost": {"total_cost_usd": 0, "total_api_duration_ms": 0},
               "rate_limits": {"seven_day": {"used_percentage": 3.0}}}
    assert quota_push.push_claude_rate_limits(zero_cc, api_url=api.url) is False
    assert _quota_posts(api) == []

    # .. 3. Active sibling pushes immediately because idle terminals never touched the host probe timer
    active_log = tmp_path / "active.jsonl"
    active_log.write_text("{}\n")
    active = {"session_id": "cc-active", "transcript_path": str(active_log),
              "cost": {"total_cost_usd": 10.5, "total_api_duration_ms": 12000},
              "rate_limits": {"five_hour": {"used_percentage": 42.0}, "seven_day": {"used_percentage": 49.0}}}
    assert quota_push.push_claude_rate_limits(active, api_url=api.url, min_interval_sec=0) is True
    assert [(s["bucket"], s["used_pct"]) for s in _quota_posts(api)] == [("five_hour", 42.0), ("seven_day", 49.0)]

    # .. 4. Same active session redrawing while idle (unchanged cost/usage): skipped even with min_interval_sec=0
    assert quota_push.push_claude_rate_limits(active, api_url=api.url, min_interval_sec=0) is False
    assert len(_quota_posts(api)) == 2

    # .. 5. Next real API turn increments cost -> pushes again
    next_turn = {**active, "cost": {"total_cost_usd": 12.0, "total_api_duration_ms": 15000},
                 "rate_limits": {"five_hour": {"used_percentage": 48.0}, "seven_day": {"used_percentage": 50.0}}}
    assert quota_push.push_claude_rate_limits(next_turn, api_url=api.url, min_interval_sec=0) is True
    assert len(_quota_posts(api)) == 4
# endregion


# region - push and its gate
def test_push_sends_once_a_minute_per_bucket_and_keeps_failures(tmp_path, monkeypatch, capsys, api):
    snaps = quota_push.extract_claude_rate_limits({"rate_limits": {"five_hour": {"used_percentage": 10}}}, host="box")
    assert quota_push.push_quotas(snaps, api_url=api.url) is True
    assert quota_push.push_quotas(snaps, api_url=api.url) is False  # .. gated
    assert [p for p, _, _ in api.calls] == ["/ld/v1/sessions/manager/quotas"]
    sent = _quota_posts(api)[0]
    assert set(sent) == set(quota_push.FIELDS) and sent["bucket"] == "five_hour"

    other = quota_push.extract_claude_rate_limits({"rate_limits": {"seven_day": {"used_percentage": 50}}}, host="box")
    api.state.answer = (500, {"detail": "down"})
    assert quota_push.push_quotas(other, api_url=api.url) is False
    out, err = capsys.readouterr()
    assert out == "" and "statusline quota_push: HTTPError" in err
    state = json.loads((tmp_path / "cache" / "quota_push.json").read_text())
    assert "HTTP Error 500" in state["last_error"]["error"]
    assert quota_push.push_quotas(other, api_url=api.url) is False and len(api.calls) == 2  # .. a failed try waits its minute too

    monkeypatch.setenv("LD_API_URL", api.url)
    api.state.answer = {"ok": True}
    assert quota_push.push_quotas(other, min_interval_sec=0) is True
    assert json.loads((tmp_path / "cache" / "quota_push.json").read_text())["last_error"] is None


def test_push_without_any_api_is_an_error_not_silence(capsys):
    snaps = quota_push.extract_claude_rate_limits({"rate_limits": {"five_hour": {"used_percentage": 10}}})
    assert quota_push.push_quotas(snaps) is False
    assert "no Linked Data API" in capsys.readouterr().err


def test_push_due_probes_once_a_minute_even_when_the_probe_fails(api, capsys):
    calls = []

    def broken():
        calls.append(1)
        raise ValueError("bad payload")

    assert quota_push.push_due("google", broken, api_url=api.url) is False
    assert quota_push.push_due("google", broken, api_url=api.url) is False
    assert calls == [1] and "google probe: ValueError: bad payload" in capsys.readouterr().err
    data = {"rate_limits": {"five_hour": {"used_percentage": 5}}}
    assert quota_push.push_due("anthropic", quota_push.extract_claude_rate_limits, data, api_url=api.url) is True
    assert quota_push.push_due("anthropic", quota_push.extract_claude_rate_limits, data, api_url=api.url) is False
    assert len(_quota_posts(api)) == 1


def test_status_line_and_codex_push_their_rate_limits(tmp_path, monkeypatch, capsys, api):
    monkeypatch.setenv("LD_API_URL", api.url)
    monkeypatch.setenv("OPENVIKING_HOME", str(tmp_path / "ov"))
    monkeypatch.setattr(status_line, "StatusLine", lambda: None)
    payload = {"session_id": "cc-1", "model": {"display_name": "Opus"}, "workspace": {"current_dir": str(tmp_path)},
               "rate_limits": {"five_hour": {"used_percentage": 33, "resets_at": 1767000000}}}
    monkeypatch.setattr(status_line.sys, "stdin", io.StringIO(json.dumps(payload)))
    status_line.main([])
    state = {"account": {"rate_limits": [{"limit_id": "codex", "secondary_limit": {"used_percent": 20}}]}, "thread": {"id": "cx-1"}}
    codex.mcp_respond("resources/read", {"uri": codex.CODEX_RESOURCE_URI, "_meta": {"com.openai/codex-statusline-state": state}})
    assert [(s["provider"], s["bucket"], s["used_pct"]) for s in _quota_posts(api)] == [
        ("anthropic", "five_hour", 33.0), ("openai", "secondary_limit", 20.0)]
    assert "quota_push" not in capsys.readouterr().out
# endregion


# region - hours to the floor
def _item(provider="openai", bucket="primary_limit", remaining=60.0, burn=20.0, eta=108.0, window="7d", stale=0.0,
          resets_in=None, account=None, floor_before_reset=True, **more):
    resets = _in(**resets_in) if isinstance(resets_in, dict) else (_in(days=3) if resets_in is None else resets_in)
    return {"provider": provider, "bucket": bucket, "remaining_pct": remaining, "burn_rate_pct_per_hr": burn,
            "eta_floor_minutes": eta, "window_label": window, "stale_seconds": stale, "resets_at": resets,
            "account": account, "floor_before_reset": floor_before_reset, **more}


def _cache_eta(tmp_path, fetched=0.0, items=None, **cache):
    now = time.time()
    (tmp_path / "cache").mkdir(exist_ok=True)
    payload = {"attempted_at": now, "fetched_at": now - fetched, "items": items or [], **cache}
    (tmp_path / "cache" / "quota_eta.json").write_text(json.dumps(payload))


@pytest.mark.parametrize("provider, spec, expected", [
    # .. Safe / idle (not hitting 5% before reset): muted sage (>20%) or amber (<=20%), NO bg fill, NO provider glyph
    ("google", {"provider": "google", "bucket": "gemini", "remaining": 87.0, "burn": 0.2, "eta": None, "window": "7d",
                "resets_in": {"days": 5, "hours": 18}, "floor_before_reset": False},
     ("87%", "38;5;108", False)),
    ("google", {"provider": "google", "bucket": "gemini", "remaining": 12.0, "burn": 0.0, "eta": None, "window": "7d",
                "resets_in": {"days": 3}, "floor_before_reset": False},
     ("12%", "38;5;214", False)),
    # .. <= 6h burning with shortfall < 12h (e.g. 2h to reset, 1h left): red bg on dur ONLY, ⏳ on black, NO '!'
    ("google", {"provider": "google", "bucket": "gemini", "remaining": 9.0, "burn": 4.0, "eta": 60.0, "window": "7d",
                "resets_in": {"hours": 2}, "floor_before_reset": True},
     ("⏳ 1h/2h", "48;5;196;38;5;15;1", True)),
    # .. 6h < runway <= 12h: orange bg (208) on dur ONLY, ⏳ on black, '!!' when >=48h short
    ("google", {"provider": "google", "bucket": "gemini", "remaining": 40.0, "burn": 4.375, "eta": 480.0, "window": "7d",
                "resets_in": {"days": 5}, "floor_before_reset": True},
     ("⏳ 8h/5d!!", "48;5;208;38;5;16;1", True)),
    # .. > 12h, <= 24h: bold temperature fg (NO bg fill), '!!'
    ("google", {"provider": "google", "bucket": "gemini", "remaining": 50.0, "burn": 2.0, "eta": 1380.0, "window": "7d",
                "resets_in": {"hours": 123}, "floor_before_reset": True},
     ("⏳ 23h/5d!!", "38;5;214;1", True)),
    # .. > 24h: non-bold temperature fg (NO bg fill), '!' when >=12h short & pace>=1.25
    ("google", {"provider": "google", "bucket": "gemini", "remaining": 50.0, "burn": 0.80, "eta": 3375.0, "window": "7d",
                "resets_in": {"days": 3}, "floor_before_reset": True},
     ("⏳ 56h/3d!", "38;5;118", True)),
    # .. Live scenario: 85% left, 123h to reset, 1.74%/h, 46h left -> '⏳ 46h/5d!!'
    ("google", {"provider": "google", "bucket": "gemini", "remaining": 85.0, "burn": 1.74, "eta": 2760.0, "window": "7d",
                "resets_in": {"hours": 123}, "floor_before_reset": True},
     ("⏳ 46h/5d!!", "38;5;190", True)),
    # .. Under 1h runway -> minutes ('30m')
    ("google", {"provider": "google", "bucket": "gemini", "remaining": 7.0, "burn": 4.0, "eta": 30.0, "window": "7d",
                "resets_in": {"days": 3}, "floor_before_reset": True},
     ("⏳ 30m/3d!!", "48;5;196;38;5;15;1", True)),
    # .. Above 96h runway -> days ('4d')
    ("google", {"provider": "google", "bucket": "gemini", "remaining": 95.0, "burn": 0.86, "eta": 6280.0, "window": "7d",
                "resets_in": {"days": 6}, "floor_before_reset": True},
     ("⏳ 4d/6d!", "38;5;46", True)),
    # .. Already at <= 5% floor with 3d left -> red bg '0m', '!!'
    ("openai", {"remaining": 3.0, "burn": 0.0, "eta": 0.0, "window": "7d"},
     ("⏳ 0m/3d!!", "48;5;196;38;5;15;1", True)),
    # .. Anthropic & OpenAI safe (no duplicate provider glyph in quota widget)
    ("anthropic", {"provider": "anthropic", "bucket": "seven_day", "remaining": 70.0, "burn": 0.0, "eta": None,
                   "window": "7d", "resets_in": {"days": 4}, "floor_before_reset": False},
     ("70%", "38;5;108", False)),
    ("openai", {"provider": "openai", "bucket": "secondary_limit", "remaining": 80.0, "burn": 0.0, "eta": None,
                "window": "7d", "resets_in": {"days": 4}, "floor_before_reset": False},
     ("80%", "38;5;108", False)),
    # .. 5h windows are completely ignored across all providers
    ("google", {"provider": "google", "bucket": "gemini", "remaining": 2.0, "burn": 40.0, "eta": 0.0, "window": "5h",
                "resets_in": {"minutes": 30}, "floor_before_reset": True}, None),
    ("anthropic", {"provider": "anthropic", "bucket": "five_hour", "remaining": 10.0, "burn": 20.0, "eta": 15.0,
                   "window": "5h", "resets_in": {"hours": 2}, "floor_before_reset": True}, None),
    ("openai", {"provider": "openai", "bucket": "primary_limit", "remaining": 15.0, "burn": 20.0, "eta": 30.0,
                "window": "5h", "resets_in": {"hours": 2}, "floor_before_reset": True}, None),
    # .. stale or already-reset items return empty
    ("openai", {"stale": 1900.0}, None),
    ("openai", {"resets_in": "2020-01-01T00:00:00+00:00"}, None),
    ("openai", None, None),
])
def test_quota_eta_text_and_urgency(tmp_path, provider, spec, expected):
    item = _item(**spec) if spec is not None else None
    _cache_eta(tmp_path, items=[item] if item else [])
    res = quota_push.quota_eta(provider)
    if expected is None:
        assert res == {}
    else:
        text, ansi, hits_floor = expected
        assert (res["text"], res["ansi"], res["hits_floor"]) == (text, ansi, hits_floor)
        for forbidden in ("→5%", "↻", "7d", "×", "✦", "✴", "◎"):
            assert forbidden not in res["text"]
        if hits_floor:
            # .. ⏳ with trailing space is ALWAYS on black, never inside a bg fill
            assert res["formatted"].startswith("⏳ \x1b[")
        else:
            assert "48;5;" not in res["formatted"]


def test_quota_eta_ignores_5h_and_claude_and_subtracts_elapsed_cache_age(tmp_path, monkeypatch):
    monkeypatch.setattr(quota_push, "_host", lambda: "box")
    items = [
        _item(provider="google", bucket="claude", window="7d", remaining=24.5, burn=10.0, eta=117.0,
              account="user@example.invalid", resets_in={"days": 1, "hours": 20}, floor_before_reset=True),
        _item(provider="google", bucket="gemini", window="7d", remaining=87.0, burn=0.2, eta=None,
              account="user@example.invalid", resets_in={"days": 5, "hours": 18, "minutes": 5}, floor_before_reset=False),
        _item(provider="google", bucket="gemini", window="5h", remaining=5.0, burn=25.0, eta=0.0,
              account="user@example.invalid", resets_in={"minutes": 31}, floor_before_reset=True),
    ]
    _cache_eta(tmp_path, items=items)
    res = quota_push.quota_eta("google")
    assert res["text"] == "87%" and res["hits_floor"] is False

    # .. elapsed cache age (fetched=600s + stale=300s = 15m) is subtracted from eta_floor_minutes (135m -> 120m = 2h)
    burning = _item(provider="google", bucket="gemini", window="7d", remaining=40.0, burn=15.0, eta=135.0,
                    stale=300.0, account="user@example.invalid", resets_in={"days": 4}, floor_before_reset=True)
    _cache_eta(tmp_path, fetched=600.0, items=[burning])
    res2 = quota_push.quota_eta("google")
    assert res2["text"] == "⏳ 2h/4d!!" and res2["ansi"] == "48;5;196;38;5;15;1" and res2["hits_floor"] is True


def test_quota_eta_is_of_the_account_signed_in_here(tmp_path, monkeypatch):
    monkeypatch.setattr(quota_push, "_host", lambda: "box")
    other = _item(provider="google", bucket="gemini", remaining=3.0, eta=0.0, account="retired@example.invalid")
    mine = _item(provider="google", bucket="gemini", remaining=60.0, burn=5.5, eta=600.0, resets_in={"days": 3},
                 account="user@example.invalid")
    _cache_eta(tmp_path, items=[other, mine])
    assert quota_push.quota_eta("google")["text"] == "⏳ 0m/3d!!"  # .. no local account known
    state = {"probe|google|box": 9e9, "last_error": None,
             "google|gemini|box|retired@example.invalid": 100.0,  # .. legacy 4-part key still parsed
             "google|gemini|7d|box|user@example.invalid": 200.0,  # .. new 5-part key wins
             "google|gemini|7d|elsewhere|third@example.invalid": 300.0}
    (tmp_path / "cache" / "quota_push.json").write_text(json.dumps(state))
    assert quota_push.quota_eta("google")["text"] == "⏳ 10h/3d!!"
    assert quota_push.quota_eta("google")["ansi"] == "48;5;208;38;5;16;1"
    _cache_eta(tmp_path, items=[other])
    assert quota_push.quota_eta("google") == {}  # .. never another account's number
    _cache_eta(tmp_path, fetched=1801, items=[mine])
    assert quota_push.quota_eta("google") == {}  # .. a refresh that keeps failing lets the number age out


def test_a_render_starts_one_background_refresh_a_minute_and_reads_what_it_wrote(tmp_path, monkeypatch, capsys, no_background_statusline):
    assert quota_push.quota_eta("google") == {} and quota_push.quota_eta("google") == {}
    quota_push.refresh_due("http://api.example.invalid")
    assert no_background_statusline == [["quotas"]]

    probes = []
    monkeypatch.setattr(quota_push, "push_due", lambda *a, **k: probes.append(a[0]))
    gem = _item(provider="google", bucket="gemini", remaining=60.0, eta=108.0, window="7d")
    answer = {"items": [gem], "providers": {"google": gem}, "accounts": {}}
    monkeypatch.setattr(ld_task, "_api_get", lambda url, timeout: answer if url.endswith("/quotas?floor_pct=5") else pytest.fail(url))
    quota_push.main(["--api", "http://api.example.invalid"])
    assert probes == ["google"] and quota_push.quota_eta("google")["text"] == "⏳ 1.8h/3d!!"

    def down(url, timeout):
        raise OSError("down")

    monkeypatch.setattr(ld_task, "_api_get", down)
    with pytest.raises(SystemExit):
        quota_push.main(["--api", "http://api.example.invalid"])
    state = json.loads((tmp_path / "cache" / "quota_eta.json").read_text())
    assert "down" in state["last_error"]["error"] and state["items"] and "down" in capsys.readouterr().err


@pytest.mark.parametrize("width", [100, 140])
def test_quota_eta_shows_in_all_three_status_lines(tmp_path, monkeypatch, capsys, width):
    monkeypatch.setenv("OPENVIKING_HOME", str(tmp_path / "ov"))
    items = [
        _item(provider="google", bucket="gemini", remaining=60.0, eta=108.0, window="7d"),
        _item(provider="anthropic", bucket="seven_day", remaining=60.0, eta=108.0, window="7d"),
        _item(provider="openai", bucket="secondary_limit", remaining=60.0, eta=108.0, window="7d"),
    ]
    _cache_eta(tmp_path, items=items)
    monkeypatch.setattr(agy, "_get_git", lambda _cwd: {"branch": "a-rather-long-branch-name", "remote": "example/repository", "dirty": True})
    monkeypatch.setattr(agy, "_get_ov", lambda _sid: {"health": "ok", "latency_ms": 5})
    lines = agy.format_agy_line({"session_id": "s", "terminal_width": width, "cwd": "/work/some/deep/folder/project",
                                 "context_window": {"total_input_tokens": 90000, "total_output_tokens": 9000}}).splitlines()
    # .. Provider glyph ✦ lives on Row 1; weekly limit lives at col 0 on Row 2 with ⏳ on black
    assert "\x1b[38;5;75m✦\x1b[0m" in lines[0]
    assert lines[1].startswith("⏳ \x1b[48;5;196;38;5;15;1m 1.8h \x1b[0m\x1b[38;5;244m/3d\x1b[0m\x1b[38;5;196;1m!!\x1b[0m")
    assert agy._visible_len(lines[0]) <= width and agy._visible_len(lines[1]) <= width

    tree = codex.render_codex({"thread": {"id": "cx"}})
    assert {"type": "text", "props": {"color": "red"}, "children": ["⏳ 1.8h/3d!!"]} in tree["children"]

    # .. Claude Code renders 3 harmonized rows: Row 2 has ✴ host, Row 3 starts with limit
    monkeypatch.setattr(status_line, "StatusLine", lambda: None)
    monkeypatch.setattr(status_line.sys, "stdin", io.StringIO(json.dumps({"session_id": "cc", "model": {"display_name": "Opus"},
                                                                          "workspace": {"current_dir": str(tmp_path)}})))
    status_line.main([])
    cc_lines = capsys.readouterr().out.splitlines()
    assert len(cc_lines) == 3
    assert "\x1b[38;5;215m✴\x1b[0m" in cc_lines[1]
    assert cc_lines[2].startswith("⏳ \x1b[48;5;196;38;5;15;1m 1.8h \x1b[0m\x1b[38;5;244m/3d\x1b[0m\x1b[38;5;196;1m!!\x1b[0m")


def test_cc_and_codex_do_not_duplicate_weekly_badge_and_fallback_when_cache_empty(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPENVIKING_HOME", str(tmp_path / "ov"))
    items = [
        _item(provider="anthropic", bucket="seven_day", remaining=51.0, burn=0.0, eta=None, window="7d",
              resets_in={"days": 5, "hours": 2}, floor_before_reset=False),
        _item(provider="openai", bucket="secondary_limit", remaining=80.0, burn=0.0, eta=None, window="7d",
              resets_in={"days": 3, "hours": 2}, floor_before_reset=False),
    ]
    _cache_eta(tmp_path, items=items)
    monkeypatch.setattr(status_line, "StatusLine", lambda: None)
    payload = {"session_id": "cc", "model": {"display_name": "Opus"}, "workspace": {"current_dir": str(tmp_path)},
               "rate_limits": {"seven_day": {"used_percentage": 49, "resets_at": time.time() + 5 * 86400}}}
    monkeypatch.setattr(status_line.sys, "stdin", io.StringIO(json.dumps(payload)))
    status_line.main([])
    cc_lines = capsys.readouterr().out.splitlines()
    assert len(cc_lines) == 3
    assert "51%" in cc_lines[2] and "📅 51%" not in "\n".join(cc_lines)

    cx_tree = codex.render_codex({"thread": {"id": "cx"}, "account": {"rate_limits": [
        {"limit_id": "codex", "secondary_limit": {"used_percent": 20, "resets_at": time.time() + 3 * 86400}}]}})
    cx_text = json.dumps(cx_tree, ensure_ascii=False)
    assert '"80%"' in cx_text and "📅 80%" not in cx_text

    # .. cold cache falls back cleanly to safe weekly % on Codex & CC Row 3
    _cache_eta(tmp_path, items=[])
    cx_fallback = json.dumps(codex.render_codex({"thread": {"id": "cx"}, "account": {"rate_limits": [
        {"limit_id": "codex", "secondary_limit": {"used_percent": 20, "resets_at": time.time() + 73 * 3600}}]}}), ensure_ascii=False)
    assert '"80%"' in cx_fallback
# endregion


# region - hook: usage in live-ingest
def _records(lines: list[dict]) -> list[tuple[dict, int, int]]:
    return [(r, (i + 1) * 100, i + 1) for i, r in enumerate(lines)]


def test_agy_planner_responses_count_tokens_per_model():
    lines = [{"type": "PLANNER_RESPONSE", "step_index": 1, "model": "gemini-pro", "input_tokens": 100, "output_tokens": 10,
              "cache_read_tokens": 5, "content": "a"},
             {"type": "PLANNER_RESPONSE", "step_index": 2, "model": "gemini-pro", "input_tokens": 50, "output_tokens": 5,
              "cache_write_tokens": 7, "content": "b"}]
    turns, hints = hook.parse_turns("agy", "s", _records(lines))
    assert len(turns) == 2 and hints["rate_limits"] is None
    assert hints["usage"] == {"input_tokens": 150, "output_tokens": 15, "cache_read_tokens": 5, "cache_write_tokens": 7,
                              "by_model": {"gemini-pro": {"input_tokens": 150, "output_tokens": 15, "cache_read_tokens": 5,
                                                          "cache_write_tokens": 7}}}


def test_cc_counts_one_response_once_across_its_block_records_and_calls():
    usage = {"input_tokens": 2, "output_tokens": 279, "cache_read_input_tokens": 14092, "cache_creation_input_tokens": 46750}
    block = lambda n, mid, kind: {"type": "assistant", "uuid": f"a{n}", "message": {"id": mid, "model": "claude-opus-5-5", "usage": usage,
                                                                                    "content": [{"type": kind, "text": "x"}]}}
    first = [block(1, "m1", "thinking"), {"type": "user", "uuid": "u", "message": {"content": [{"type": "tool_result"}]}},
             block(2, "m1", "tool_use")]
    _, hints = hook.parse_turns("cc", "s", _records(first))
    assert hints["usage"]["output_tokens"] == 279 and hints["usage"]["cache_write_tokens"] == 46750
    _, more = hook.parse_turns("cc", "s", _records([block(3, "m1", "tool_use"), block(4, "m2", "text")]),
                               usage_cursor=hints["usage_cursor"])
    assert more["usage"]["by_model"]["claude-opus-5-5"]["output_tokens"] == 279  # .. m1 was counted in the call before


def test_cx_counts_growth_of_running_totals_per_model_and_keeps_rate_limits():
    def count(inp, cached, out, rl=None):
        return {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": rl,
                                                 "info": {"total_token_usage": {"input_tokens": inp, "cached_input_tokens": cached,
                                                                                "output_tokens": out}}}}
    rl = {"primary": {"used_percent": 7, "window_minutes": 300}}
    lines = [{"type": "turn_context", "payload": {"model": "gpt-a"}}, count(1000, 800, 50), count(1000, 800, 50),
             {"type": "turn_context", "payload": {"model": "gpt-b"}}, count(1500, 1000, 80, rl)]
    _, hints = hook.parse_turns("cx", "s", _records(lines))
    assert hints["usage"]["by_model"] == {
        "gpt-a": {"input_tokens": 200, "output_tokens": 50, "cache_read_tokens": 800, "cache_write_tokens": 0},
        "gpt-b": {"input_tokens": 300, "output_tokens": 30, "cache_read_tokens": 200, "cache_write_tokens": 0}}
    assert hints["rate_limits"] == rl
    _, later = hook.parse_turns("cx", "s", _records([count(1600, 1000, 90)]), usage_cursor=hints["usage_cursor"])
    assert later["usage"]["by_model"] == {"gpt-b": {"input_tokens": 100, "output_tokens": 10, "cache_read_tokens": 0, "cache_write_tokens": 0}}


def test_live_ingest_carries_the_session_total_without_counting_twice(tmp_path, monkeypatch, api):
    monkeypatch.setattr(hook, "api_call", lambda base, method, path, body, timeout: api.calls.append((path, body, {})) or {})
    transcript = tmp_path / "t.jsonl"
    rec = lambda n, out: {"type": "PLANNER_RESPONSE", "step_index": n, "model": "gemini-pro", "input_tokens": 10,
                          "output_tokens": out, "content": f"step {n}", "created_at": f"2026-12-22T10:{n * 10:02d}:00Z"}
    transcript.write_text(json.dumps(rec(1, 1)) + "\n" + json.dumps(rec(2, 2)) + "\n")
    hook.send(api.url, "agy", "sess", transcript, False)
    transcript.write_text(transcript.read_text() + json.dumps(rec(3, 4)) + "\n")
    hook.send(api.url, "agy", "sess", transcript, False)
    hook.send(api.url, "agy", "sess", transcript, False, deadline=0)  # .. a replay from the top
    bodies = [b for p, b, _ in api.calls if p == "/sessions/live-ingest"]
    assert [b["usage"]["output_tokens"] for b in bodies] == [3, 7, 7]
    assert [{k: v["output_tokens"] for k, v in b["usage"]["buckets"].items()} for b in bodies] == [
        {"2026-12-22T10:00Z": 1, "2026-12-22T10:15Z": 2},
        {"2026-12-22T10:00Z": 1, "2026-12-22T10:15Z": 2, "2026-12-22T10:30Z": 4},
        {"2026-12-22T10:00Z": 1, "2026-12-22T10:15Z": 2, "2026-12-22T10:30Z": 4}]
    assert bodies[-1]["usage"]["by_model"]["gemini-pro"]["input_tokens"] == 30 and "rate_limits" not in bodies[-1]
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert state[str(transcript)]["usage"]["output_tokens"] == 7


def test_usage_buckets_floor_turn_timestamps_to_15_minutes_utc_and_skip_turns_without_one():
    def rec(mid, ts, out):
        return {"type": "assistant", "uuid": f"{mid}-{out}", **({"timestamp": ts} if ts else {}),
                "message": {"id": mid, "model": "claude-opus-5-5", "content": [{"type": "text", "text": "x"}],
                            "usage": {"input_tokens": 1, "output_tokens": out, "cache_read_input_tokens": 2,
                                      "cache_creation_input_tokens": 3}}}
    lines = [rec("m1", "2026-12-22T10:14:59.900Z", 10), rec("m1", "2026-12-22T10:15:01Z", 10),  # .. one response, two blocks
             rec("m2", "2026-12-22T10:29:00+00:00", 20), rec("m3", "2026-12-22T02:45:00-08:00", 40), rec("m4", None, 80)]
    _, hints = hook.parse_turns("cc", "s", _records(lines))
    usage = hints["usage"]
    assert usage["output_tokens"] == 150 and usage["by_model"]["claude-opus-5-5"]["input_tokens"] == 4
    row = lambda out: {"input_tokens": 1, "output_tokens": out, "cache_read_tokens": 2, "cache_write_tokens": 3}
    assert usage["buckets"] == {key: {**row(out), "by_model": {"claude-opus-5-5": row(out)}} for key, out in (
        ("2026-12-22T10:00Z", 10), ("2026-12-22T10:15Z", 20), ("2026-12-22T10:45Z", 40))}  # .. m4 is in the totals only
    before = json.dumps(usage, sort_keys=True)
    twice = hook.merge_usage(usage, usage)
    assert json.dumps(usage, sort_keys=True) == before  # .. the total merged into is not changed
    assert twice["output_tokens"] == 300 and twice["buckets"]["2026-12-22T10:45Z"]["by_model"]["claude-opus-5-5"]["output_tokens"] == 80


def test_cx_hook_pushes_transcript_rate_limits(tmp_path, monkeypatch, api):
    monkeypatch.setattr(hook, "api_call", lambda *a, **k: {})
    transcript = tmp_path / "rollout.jsonl"
    transcript.write_text(json.dumps({"type": "event_msg", "payload": {
        "type": "token_count", "info": None, "rate_limits": {"secondary": {"used_percent": 55, "window_minutes": 10080}}}}) + "\n")
    hook.send(api.url, "cx", "sess", transcript, False)
    assert [(s["bucket"], s["window_label"], s["used_pct"]) for s in _quota_posts(api)] == [("secondary_limit", "7d", 55.0)]
    assert json.loads((tmp_path / "state" / "state.json").read_text())[str(transcript)]["usage"] == {}
# endregion
