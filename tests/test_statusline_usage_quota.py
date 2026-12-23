"""Token usage the hook sends with live-ingest, and quota snapshots pushed to `POST {api}/sessions/manager/quotas`."""

from __future__ import annotations

import io
import json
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
    """A local stand-in answering every POST with `answer` (an object, or `(status, object)`), recording the calls."""
    calls: list[tuple[str, dict, dict]] = []
    state = SimpleNamespace(answer={"ok": True})

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            calls.append((self.path, json.loads(raw) if raw.strip() else {}, dict(self.headers)))
            status, obj = state.answer if isinstance(state.answer, tuple) else (200, state.answer)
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


def test_agy_quotas_group_models_by_family_from_the_live_hub(tmp_path, monkeypatch, api):
    gemini_reset, orchestrator_reset, claude_reset = _in(days=5, minutes=2), _in(days=5), _in(hours=3)
    api.state.answer = {"userStatus": {
        "email": "someone@example.invalid",
        "planStatus": {"planInfo": {"planName": "Ultra"}, "availablePromptCredits": 500},
        "cascadeModelConfigData": {"clientModelConfigs": [
            {"label": "Gemini Neon (High)", "quotaInfo": {"remainingFraction": 0.4, "resetTime": gemini_reset}},
            {"label": "Orchestrator (Neon)", "quotaInfo": {"remainingFraction": 0.25, "resetTime": orchestrator_reset}},
            {"label": "Claude Opus 5.5 (High)", "quotaInfo": {"resetTime": claude_reset}},
            {"label": "No quota model"},
        ]}}}
    daemon = tmp_path / "agy-daemon"
    daemon.mkdir()
    (daemon / "ls_dead.json").write_text(json.dumps({"httpPort": 1, "csrfToken": "old"}))
    time.sleep(0.01)
    (daemon / "ls_live.json").write_text(json.dumps({"httpPort": api.port, "csrfToken": "tok"}))
    snaps = quota_push.discover_agy_quotas(timeout=2)
    assert [(s["bucket"], round(s["used_pct"], 2), s["resets_at"], s["window_label"], s["account"]) for s in snaps] == [
        ("claude", 100.0, claude_reset, "5h", "someone@example.invalid"),
        ("gemini", 75.0, orchestrator_reset, "5d", "someone@example.invalid")]
    assert snaps[1]["raw_json"]["plan_name"] == "Ultra" and snaps[1]["raw_json"]["models"] == ["Gemini Neon (High)", "Orchestrator (Neon)"]
    path, body, headers = api.calls[0]
    assert path == quota_push.AGY_STATUS and body == {} and headers["X-Codeium-Csrf-Token"] == "tok"
    (daemon / "ls_live.json").unlink()
    with pytest.raises(OSError):
        quota_push.discover_agy_quotas(timeout=0.3)  # .. only a dead hub's file left: the failure, not an empty answer


def test_agy_window_is_5d_beyond_a_day_to_reset_else_5h_and_needs_a_reset_time(tmp_path, api):
    assert quota_push._agy_window(_in(hours=24, minutes=1)) == "5d"
    assert quota_push._agy_window(_in(hours=23, minutes=59)) == "5h"
    assert quota_push._agy_window(_in(minutes=-5)) == "5h"
    assert quota_push._agy_window((datetime.now(timezone.utc) + timedelta(days=2)).replace(tzinfo=None).isoformat()) == "5d"
    for missing in (None, ""):
        with pytest.raises(ValueError, match="without resetTime"):
            quota_push._agy_window(missing)
    with pytest.raises(ValueError):
        quota_push._agy_window("next week")
    api.state.answer = {"userStatus": {"cascadeModelConfigData": {"clientModelConfigs": [
        {"label": "Gemini Neon (High)", "quotaInfo": {"remainingFraction": 0.5}}]}}}
    daemon = tmp_path / "agy-daemon"
    daemon.mkdir()
    (daemon / "ls.json").write_text(json.dumps({"httpPort": api.port, "csrfToken": "tok"}))
    with pytest.raises(ValueError, match="without resetTime"):
        quota_push.discover_agy_quotas(timeout=2)  # .. no guessed window label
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
def _head(remaining=60.0, burn=20.0, eta=108.0, window="5d", stale=30.0, **more):
    return {"min_remaining_pct": remaining, "burn_rate_pct_per_hr": burn, "eta_floor_minutes": eta, "window_label": window,
            "stale_seconds": stale, "resets_at": _in(days=3), "floor_before_reset": True, **more}


def _cache_eta(tmp_path, fetched=0.0, **cache):
    now = time.time()
    (tmp_path / "cache").mkdir(exist_ok=True)
    (tmp_path / "cache" / "quota_eta.json").write_text(json.dumps({"attempted_at": now, "fetched_at": now - fetched, **cache}))


@pytest.mark.parametrize("head, expected", [
    (_head(), ("⏳ 1.8h→5% (5d)", "red")),
    (_head(eta=480.0), ("⏳ 8.0h→5% (5d)", "orange")),
    (_head(eta=1002.0, window="5h"), ("⏳ 16.7h→5% (5h)", "dim")),
    (_head(floor_before_reset=False), ("⏳ 1.8h→5% (5d)", "dim")),  # .. the window resets first
    (_head(remaining=5.0, burn=0.0, eta=0.0), ("⏳ 0h→5% (5d)", "red")),
    (_head(burn=0.0, eta=None), None),
    (_head(burn=None, eta=None), None),
    (_head(stale=1900.0), None),
    (_head(resets_at="2020-01-01T00:00:00+00:00"), None),
    (None, None),
])
def test_quota_eta_text_and_urgency(tmp_path, head, expected):
    _cache_eta(tmp_path, providers={"openai": head} if head else {}, accounts={})
    assert quota_push.quota_eta("openai") == (dict(zip(("text", "urgency"), expected)) if expected else {})


def test_quota_eta_is_of_the_account_signed_in_here(tmp_path, monkeypatch):
    monkeypatch.setattr(quota_push, "_host", lambda: "box")
    other, mine = _head(remaining=3.0, eta=0.0), _head(eta=600.0)
    _cache_eta(tmp_path, providers={"google": other},
               accounts={"google:retired@example.invalid": other, "google:user@example.invalid": mine})
    assert quota_push.quota_eta("google")["text"] == "⏳ 0h→5% (5d)"  # .. no local account known
    state = {"probe|google|box": 9e9, "last_error": None, "google|gemini|box|retired@example.invalid": 100.0,
             "google|gemini|box|user@example.invalid": 200.0, "google|gemini|elsewhere|third@example.invalid": 300.0}
    (tmp_path / "cache" / "quota_push.json").write_text(json.dumps(state))
    assert quota_push.quota_eta("google") == {"text": "⏳ 10.0h→5% (5d)", "urgency": "dim"}
    _cache_eta(tmp_path, providers={"google": other}, accounts={"google:retired@example.invalid": other})
    assert quota_push.quota_eta("google") == {}  # .. never another account's number
    _cache_eta(tmp_path, fetched=1800, providers={}, accounts={"google:user@example.invalid": mine})
    assert quota_push.quota_eta("google") == {}  # .. a refresh that keeps failing lets the number age out


def test_a_render_starts_one_background_refresh_a_minute_and_reads_what_it_wrote(tmp_path, monkeypatch, capsys, no_background_statusline):
    assert quota_push.quota_eta("google") == {} and quota_push.quota_eta("google") == {}
    quota_push.refresh_due("http://api.example.invalid")
    assert no_background_statusline == [["quotas"]]

    probes = []
    monkeypatch.setattr(quota_push, "push_due", lambda *a, **k: probes.append(a[0]))
    answer = {"providers": {"google": _head()}, "accounts": {}}
    monkeypatch.setattr(ld_task, "_api_get", lambda url, timeout: answer if url.endswith("/quotas?floor_pct=5") else pytest.fail(url))
    quota_push.main(["--api", "http://api.example.invalid"])
    assert probes == ["google"] and quota_push.quota_eta("google")["text"] == "⏳ 1.8h→5% (5d)"

    def down(url, timeout):
        raise OSError("down")

    monkeypatch.setattr(ld_task, "_api_get", down)
    with pytest.raises(SystemExit):
        quota_push.main(["--api", "http://api.example.invalid"])
    state = json.loads((tmp_path / "cache" / "quota_eta.json").read_text())
    assert "down" in state["last_error"]["error"] and state["providers"] and "down" in capsys.readouterr().err


@pytest.mark.parametrize("width", [100, 140])
def test_quota_eta_shows_in_all_three_status_lines(tmp_path, monkeypatch, capsys, width):
    monkeypatch.setenv("OPENVIKING_HOME", str(tmp_path / "ov"))
    _cache_eta(tmp_path, accounts={}, providers={p: _head() for p in ("google", "anthropic", "openai")})
    monkeypatch.setattr(agy, "_get_git", lambda _cwd: {"branch": "a-rather-long-branch-name", "remote": "example/repository", "dirty": True})
    monkeypatch.setattr(agy, "_get_ov", lambda _sid: {"health": "ok", "latency_ms": 5})
    row1 = agy.format_agy_line({"session_id": "s", "terminal_width": width, "cwd": "/work/some/deep/folder/project",
                                "context_window": {"total_input_tokens": 90000, "total_output_tokens": 9000}}).splitlines()[0]
    assert "\x1b[38;5;196;1m⏳ 1.8h→5% (5d)" in row1 and agy._visible_len(row1) <= width
    tree = codex.render_codex({"thread": {"id": "cx"}})
    assert {"type": "text", "props": {"color": "red"}, "children": ["⏳ 1.8h→5% (5d)"]} in tree["children"]
    monkeypatch.setattr(status_line, "StatusLine", lambda: None)
    monkeypatch.setattr(status_line.sys, "stdin", io.StringIO(json.dumps({"session_id": "cc", "model": {"display_name": "Opus"},
                                                                          "workspace": {"current_dir": str(tmp_path)}})))
    status_line.main([])
    assert "⏳ 1.8h→5% (5d)" in capsys.readouterr().out.splitlines()[0]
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
