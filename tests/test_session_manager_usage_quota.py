"""`gppu.sessions.manager` quotas, usage and pricing, offline: a fake DB-API connection answers canned rows."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gppu.sessions import manager as m

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
PRICING = {"models": {"claude-opus": {"input": 15, "output": 75, "cache_read": 1.5, "cache_write": 18.75},
                      "claude-opus-5-5": {"input": 10, "output": 50, "cache_read": 1, "cache_write": 12.5},
                      "gemini-pro": {"input": 1.25, "output": 10}},
           "aliases": {"opus-latest": "claude-opus-5-5"}, "pricing_error": None}


class FakeConnection:
    """Answers each execute with the next of `responses` (rows as dicts) and records `(sql, params)`."""

    def __init__(self, *responses: list[dict]):
        self.responses = list(responses)
        self.calls: list[tuple[str, tuple]] = []
        self.commits = 0

    def cursor(self):
        con = self

        class Cursor:
            description = None
            rowcount = 1
            rows: list[dict] = []

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def execute(self, sql, params=()):
                con.calls.append((sql, tuple(params)))
                self.rows = con.responses.pop(0) if con.responses else []

            def fetchall(self):
                return list(self.rows)

            def fetchone(self):
                return self.rows[0] if self.rows else None

        return Cursor()

    def commit(self):
        self.commits += 1

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def test_pricing_table_from_a_path_or_the_environment_and_its_errors(tmp_path, monkeypatch):
    monkeypatch.delenv("LLM_PRICING_PATH", raising=False)
    assert m.load_pricing_table()["pricing_error"].startswith("no pricing table")
    path = tmp_path / "pricing.yaml"
    path.write_text("unit: per_1m_tokens\nmodels:\n  Claude-Opus:\n    input: 15\naliases:\n  Opus-Latest: Claude-Opus\n")
    monkeypatch.setenv("LLM_PRICING_PATH", str(path))
    table = m.load_pricing_table()
    assert table["pricing_error"] is None and table["models"] == {"claude-opus": {"input": 15}}
    assert table["aliases"] == {"opus-latest": "claude-opus"}
    assert "No such file" in m.load_pricing_table(str(tmp_path / "missing.yaml"))["pricing_error"]
    (tmp_path / "bad.yaml").write_text("models: [1, 2]\n")
    assert "no `models` mapping" in m.load_pricing_table(str(tmp_path / "bad.yaml"))["pricing_error"]


def test_model_rates_match_exactly_by_alias_then_by_longest_prefix():
    assert m.model_rates("claude-opus-5-5", PRICING)["input"] == 10
    assert m.model_rates("Opus-Latest", PRICING)["input"] == 10
    assert m.model_rates("claude-opus-5-5-20261201", PRICING)["input"] == 10
    assert m.model_rates("claude-opus-4-1", PRICING)["input"] == 15
    assert m.model_rates("gpt-6", PRICING) is None


def test_cost_estimate_prices_each_model_and_names_the_unpriced():
    by_model = {"claude-opus-5-5": {"input_tokens": 1_000_000, "output_tokens": 100_000, "cache_read_tokens": 2_000_000,
                                    "cache_write_tokens": 40_000},
                "gemini-pro-orchestrator": {"input_tokens": 400_000, "output_tokens": 20_000},
                "gpt-6": {"input_tokens": 5}}
    cost = m.estimate_cost_usd(by_model, PRICING)
    assert cost["model_costs"] == {"claude-opus-5-5": 17.5, "gemini-pro-orchestrator": 0.7}
    assert cost["estimated_cost_usd"] == 18.2 and cost["unpriced_models"] == ["gpt-6"]


def test_snapshot_validation_derives_the_missing_percentage():
    snap = m.normalize_quota_snapshot({"provider": "google", "bucket": "gemini", "window_label": "rolling",
                                       "remaining_pct": 15, "resets_at": "2026-12-28T06:02:37Z", "captured_at": 1767000000})
    assert snap["used_pct"] == 85 and snap["resets_at"] == datetime(2026, 12, 28, 6, 2, 37, tzinfo=UTC)
    assert snap["captured_at"].tzinfo is not None and snap["host"] is None
    for bad, message in (({"provider": "x", "bucket": "b"}, "no window_label"),
                         ({"provider": "x", "bucket": "b", "window_label": "w"}, "neither used_pct nor remaining_pct"),
                         ({"provider": "x", "bucket": "b", "window_label": "w", "used_pct": "lots"}, "not a number"),
                         ({"provider": "x", "bucket": "b", "window_label": "w", "used_pct": 1, "resets_at": "soon"}, "invalid resets_at")):
        with pytest.raises(ValueError, match=message):
            m.normalize_quota_snapshot(bad)


def test_burn_rate_uses_the_same_window_over_15_to_60_minutes():
    reset = NOW + timedelta(hours=3)
    latest = NOW - timedelta(seconds=30)
    history = [(NOW - timedelta(minutes=90), 5, reset),           # .. older than 60 minutes before the latest
               (NOW - timedelta(minutes=40), 90, reset - timedelta(hours=5)),  # .. the window before the reset
               (NOW - timedelta(minutes=30), 30, reset + timedelta(seconds=20)),
               (latest, 40, reset)]
    burn = m.quota_burn(history, used_pct=40, resets_at=reset, captured_at=latest, now=NOW)
    assert burn["burn_rate_pct_per_hr"] == pytest.approx(10 / (29.5 / 60), abs=0.001) and burn["stale_seconds"] == 30
    assert burn["exhausts_before_reset"] is True
    assert datetime.fromisoformat(burn["projected_exhaustion_at"]) == pytest.approx(latest + timedelta(hours=60 / burn["burn_rate_pct_per_hr"]), abs=timedelta(seconds=5))
    short = m.quota_burn([(NOW - timedelta(minutes=10), 30, None), (NOW, 40, None)], used_pct=40, resets_at=None, captured_at=NOW, now=NOW)
    assert short["burn_rate_pct_per_hr"] is None  # .. under 15 minutes of snapshots
    slow = m.quota_burn([(NOW - timedelta(minutes=30), 30, None), (NOW, 31, None)], used_pct=31, resets_at=None, captured_at=NOW, now=NOW)
    assert slow["burn_rate_pct_per_hr"] == 2.0 and slow["exhausts_before_reset"] is True


def test_floor_eta_projects_when_floor_pct_remains_and_is_zero_once_there():
    reset = NOW + timedelta(hours=2)
    history = [(NOW - timedelta(minutes=30), 30, reset), (NOW, 40, reset)]
    burn = m.quota_burn(history, used_pct=40, resets_at=reset, captured_at=NOW, now=NOW, floor_pct=5)
    assert burn["burn_rate_pct_per_hr"] == 20.0 and burn["projected_floor_pct"] == 5
    assert burn["eta_floor_minutes"] == 165.0 and burn["floor_before_reset"] is False  # .. 55 points at 20 an hour
    assert datetime.fromisoformat(burn["projected_floor_at"]) == NOW + timedelta(minutes=165)
    assert burn["projected_exhaustion_at"] == (NOW + timedelta(hours=3)).isoformat() and burn["exhausts_before_reset"] is False
    later = NOW + timedelta(hours=5)
    soon = m.quota_burn([(NOW - timedelta(minutes=30), 30, later), (NOW, 40, later)], used_pct=40, resets_at=later,
                        captured_at=NOW, now=NOW, floor_pct=20)
    assert soon["eta_floor_minutes"] == 120.0 and soon["floor_before_reset"] is True
    there = m.quota_burn([(NOW - timedelta(minutes=30), 90, reset), (NOW, 96, reset)], used_pct=96, resets_at=reset,
                         captured_at=NOW, now=NOW)
    assert there["eta_floor_minutes"] == 0.0 and there["projected_floor_at"] == NOW.isoformat() and there["floor_before_reset"] is True
    flat = m.quota_burn([(NOW - timedelta(minutes=30), 40, reset), (NOW, 40, reset)], used_pct=40, resets_at=reset,
                        captured_at=NOW, now=NOW)
    assert flat["burn_rate_pct_per_hr"] == 0.0 and flat["eta_floor_minutes"] is None and flat["projected_floor_at"] is None
    assert flat["floor_before_reset"] is None and flat["projected_floor_pct"] == m.FLOOR_PCT
    with pytest.raises(ValueError, match="floor_pct"):
        m.list_quotas(FakeConnection(), floor_pct=100)


def test_quota_burn_filters_by_host_and_collapses_cache_dips_monotonically():
    reset = NOW + timedelta(hours=3)
    # .. cross-host 4-tuple history: host-b jitter never distorts host-a's burn slope
    mixed = [
        (NOW - timedelta(minutes=30), 10.0, reset, "host-a"),
        (NOW - timedelta(minutes=29), 11.5, reset, "host-b"),
        (NOW - timedelta(minutes=15), 14.0, reset, "host-a"),
        (NOW - timedelta(minutes=10), 12.2, reset, "host-b"),
        (NOW, 16.0, reset, "host-a"),
    ]
    burn_a = m.quota_burn(mixed, used_pct=16.0, resets_at=reset, captured_at=NOW, now=NOW, host="host-a")
    assert burn_a["burn_rate_pct_per_hr"] == 12.0  # .. (16 - 10) / 0.5h

    # .. same-host sawtooth dips (e.g. stale cached terminal reading lower %) never invert or distort burn
    sawtooth = [
        (NOW - timedelta(minutes=30), 20.0, reset),
        (NOW - timedelta(minutes=20), 12.0, reset),
        (NOW - timedelta(minutes=10), 20.0, reset),
        (NOW, 14.0, reset),
    ]
    flat = m.quota_burn(sawtooth, used_pct=14.0, resets_at=reset, captured_at=NOW, now=NOW)
    assert flat["burn_rate_pct_per_hr"] == 0.0 and flat["eta_floor_minutes"] is None


def test_current_quotas_prefers_higher_used_pct_within_same_window_among_fresh_hosts():
    reset = NOW + timedelta(hours=2)
    trix = {**_quota("trix", A, 2, resets=timedelta(hours=2), window="5h"), "used_pct": 18.68, "remaining_pct": 81.32}
    five = {**_quota("five", A, 1, resets=timedelta(hours=2), window="5h"), "used_pct": 18.08, "remaining_pct": 81.92}
    for rows in ([trix, five], [five, trix]):
        kept, excluded = m.current_quotas(rows, NOW)
        assert excluded == {} and len(kept) == 1
        assert kept[0]["host"] == "trix" and kept[0]["used_pct"] == 18.68

    # .. once five catches up to the same used_pct later, fresher captured_at wins
    five_caught_up = {**five, "used_pct": 18.68, "remaining_pct": 81.32}
    kept, _ = m.current_quotas([trix, five_caught_up], NOW)
    assert kept[0]["host"] == "five"


def test_quotas_inherit_records_and_use_a_guarded_primary_key():
    con = FakeConnection()
    m.ensure_quotas_schema(con)
    table, key, latest, harness = (" ".join(sql.split()) for sql, _ in con.calls)
    assert table == "CREATE TABLE IF NOT EXISTS sessions.quotas () INHERITS (sessions.records);"
    assert "ALTER COLUMN id SET DEFAULT shard_uuidv8(8196)" in key
    assert "IF NOT EXISTS" in key and "conrelid = 'sessions.quotas'::regclass AND contype = 'p'" in key
    assert "ALTER TABLE ONLY sessions.quotas ADD PRIMARY KEY (id)" in key
    assert "CREATE INDEX IF NOT EXISTS idx_sessions_quotas_latest" in latest
    assert "((data->>'provider'), (data->>'bucket'), (data->>'window_label'), ts DESC)" in latest
    assert "CREATE INDEX IF NOT EXISTS idx_sessions_quotas_harness" in harness
    assert "((data->>'provider'), (data->>'harness'), ts DESC)" in harness
    assert con.commits == 0


def test_quota_snapshot_record_mapping_preserves_timestamps_and_raw_payload():
    con = FakeConnection()
    raw = {"provider": "example", "bucket": "primary", "window_label": "5h", "used_pct": 12.25}
    full = m.normalize_quota_snapshot({**raw, "harness": "cli", "account": "one", "host": "a",
                                       "resets_at": "2026-12-22T17:00:00Z", "captured_at": NOW.isoformat(),
                                       "raw_json": {"samples": [1, None]}})
    minimal = m.normalize_quota_snapshot(raw)
    assert m.insert_quota_snapshots(con, [full, minimal]) == {"inserted": 2, "deduped": 0}
    (sql, first), (_, second) = con.calls
    assert "INSERT INTO sessions.quotas (id, type, kind, status, flags, meta, span, data)" in sql
    assert "s.id, 'quota', s.kind, 'active', 0, jsonb_build_object('display_name', s.title)" in sql
    assert "tstzrange(s.captured_at, s.captured_at + interval '1 second', '[)')" in sql
    assert "coalesce(%s::timestamptz, now())" in sql
    assert first[0] != second[0]
    assert all(m.ShardUUID.parse(s[0]).shard == 0x2004 for s in (first, second))
    assert first[1:4] == ("cli", "example/cli/one/5h", NOW)
    assert second[1:4] == ("example", "example/5h", None)
    assert json.loads(first[4]) == {**raw, "harness": "cli", "account": "one", "host": "a", "remaining_pct": 87.75,
                                    "resets_at": "2026-12-22T17:00:00+00:00", "raw_json": {"samples": [1, None]}}
    assert json.loads(second[4]) == {**raw, "harness": None, "account": None, "host": None, "remaining_pct": 87.75,
                                     "resets_at": None, "raw_json": None}
    assert full["captured_at"] == NOW and isinstance(full["resets_at"], datetime)


def test_quotas_of_two_accounts_keep_their_own_rows_history_and_dedupe():
    con = FakeConnection()
    snap = m.normalize_quota_snapshot({"provider": "google", "bucket": "gemini", "window_label": "5d", "used_pct": 10,
                                       "account": "one@example.invalid", "host": "a"})
    m.insert_quota_snapshots(con, [snap])
    sql, params = con.calls[0]
    assert "coalesce(q.data->>'account', '') = coalesce(s.data->>'account', '')" in sql
    assert "q.data->>'host' IS NOT DISTINCT FROM s.data->>'host'" in sql
    assert "round((q.data->>'used_pct')::numeric, 2)" in sql and "q.ts > now()" in sql
    assert "(q.data->>'resets_at')::timestamptz IS NOT DISTINCT FROM (s.data->>'resets_at')::timestamptz" in sql
    assert json.loads(params[4])["account"] == "one@example.invalid"
    reset = NOW + timedelta(days=5)
    row = lambda account, used, history: {
        "provider": "google", "harness": "agy", "bucket": "gemini", "window_label": "5d", "used_pct": used,
        "remaining_pct": 100.0 - used, "resets_at": reset, "host": "a", "account": account, "raw_json": {},
        "captured_at": NOW, "history": history}
    rows = [row("one@example.invalid", 50.0, [[(NOW - timedelta(minutes=30)).isoformat(), 40.0, reset.isoformat()]]),
            row("two@example.invalid", 80.0, []), row(None, 20.0, [])]
    con = FakeConnection(rows)
    out = m.list_quotas(con, now=NOW, floor_pct=10)
    sql = con.calls[0][0]
    assert "DISTINCT ON (data->>'provider', data->>'bucket', data->>'window_label', coalesce(data->>'account', ''), data->>'host')" in " ".join(sql.split())
    assert "coalesce(q.data->>'account', '') = coalesce(l.data->>'account', '')" in sql
    assert "q.data->>'host' IS NOT DISTINCT FROM l.data->>'host'" in sql
    assert "q.ts >= l.ts - make_interval" in sql and "l.ts AS captured_at" in sql
    assert "l.data->'raw_json' AS raw_json" in sql
    for pct in ("used_pct", "remaining_pct"):
        assert f"(l.data->>'{pct}')::double precision AS {pct}" in sql
    assert set(out) == {"generated_at", "floor_pct", "items", "providers", "accounts", "excluded"}
    assert set(out["items"][0]) == {
        "provider", "harness", "bucket", "window_label", "used_pct", "remaining_pct", "host", "account", "raw_json",
        "resets_at", "captured_at", "burn_rate_pct_per_hr", "projected_exhaustion_at", "exhausts_before_reset",
        "projected_floor_pct", "projected_floor_at", "eta_floor_minutes", "floor_before_reset", "stale_seconds"}
    assert [(i["account"], i["burn_rate_pct_per_hr"], i["projected_floor_pct"]) for i in out["items"]] == [
        ("one@example.invalid", 20.0, 10), ("two@example.invalid", None, 10), (None, None, 10)]
    assert out["floor_pct"] == 10 and out["items"][0]["eta_floor_minutes"] == 120.0
    assert out["providers"] == {"google": out["accounts"]["google:two@example.invalid"]}
    assert {k: v["min_remaining_pct"] for k, v in out["accounts"].items()} == {
        "google:one@example.invalid": 50.0, "google:two@example.invalid": 20.0, "google:": 80.0}
    assert out["accounts"]["google:one@example.invalid"]["projected_floor_at"] == (NOW + timedelta(hours=2)).isoformat()


def test_list_quotas_reports_each_quota_and_the_tightest_per_provider():
    reset = NOW + timedelta(days=5)
    rows = [{"provider": "anthropic", "harness": "cc", "bucket": "five_hour", "window_label": "5h", "used_pct": 40.0,
             "remaining_pct": 60.0, "resets_at": NOW + timedelta(hours=2), "host": "a", "account": None, "raw_json": {},
             "captured_at": NOW, "history": json.dumps([[(NOW - timedelta(minutes=30)).isoformat(), 30.0, (NOW + timedelta(hours=2)).isoformat()]])},
            {"provider": "anthropic", "harness": "cc", "bucket": "seven_day", "window_label": "7d", "used_pct": 70.0,
             "remaining_pct": 30.0, "resets_at": reset, "host": "a", "account": None, "raw_json": {}, "captured_at": NOW, "history": []}]
    out = m.list_quotas(FakeConnection(rows), now=NOW)
    assert [(i["bucket"], i["burn_rate_pct_per_hr"]) for i in out["items"]] == [("five_hour", 20.0), ("seven_day", None)]
    assert out["providers"]["anthropic"]["bucket"] == "seven_day" and out["providers"]["anthropic"]["min_remaining_pct"] == 30.0


def test_list_quotas_never_lets_a_stale_account_mask_a_fresh_one():
    def row(account, remaining, minutes_old, provider="google", window="5d", host="host-a"):
        return {"provider": provider, "harness": "agy", "bucket": "gemini", "window_label": window, "used_pct": 100 - remaining,
                "remaining_pct": remaining, "resets_at": NOW + timedelta(days=3), "host": host, "account": account, "raw_json": {},
                "captured_at": NOW - timedelta(minutes=minutes_old), "history": []}
    retired, active = row("retired@example.invalid", 3.0, 250), row("user@example.invalid", 88.0, 1)
    for rows in ([retired, active], [active, retired]):
        out = m.list_quotas(FakeConnection(rows), now=NOW)
        assert out["providers"]["google"]["account"] == "user@example.invalid"
        assert {k: v["min_remaining_pct"] for k, v in out["accounts"].items()} == {
            "google:user@example.invalid": 88.0}
    # .. the least headroom still wins among fresh ones, up to exactly 1800 seconds
    out = m.list_quotas(FakeConnection([active, row("second@example.invalid", 40.0, 30, host="host-b")]), now=NOW)
    assert out["providers"]["google"]["account"] == "second@example.invalid"
    # .. every account stale: the tightest is still reported, with its age
    out = m.list_quotas(FakeConnection([row(None, 50.0, 60, "openai"), row("user@example.invalid", 8.0, 250, "openai", host="host-b")]), now=NOW)
    assert out["providers"]["openai"]["min_remaining_pct"] == 8.0 and out["providers"]["openai"]["stale_seconds"] == 15000.0
    # .. one account whose window label changed: its old label does not stand for it
    out = m.list_quotas(FakeConnection([row("user@example.invalid", 2.0, 250), row("user@example.invalid", 88.0, 1, window="5h")]), now=NOW)
    assert out["accounts"]["google:user@example.invalid"]["window_label"] == "5h"
    assert "floor_before_reset" in out["accounts"]["google:user@example.invalid"]


def _quota(host, account, minutes_old, provider="google", bucket="gemini", resets=timedelta(days=3), window="5d"):
    return {"provider": provider, "harness": "cli", "bucket": bucket, "window_label": window, "used_pct": 97.0,
            "remaining_pct": 3.0, "resets_at": None if resets is None else NOW + resets, "host": host, "account": account, "raw_json": {},
            "captured_at": NOW - timedelta(minutes=minutes_old), "history": []}


A, B = "user-a@example.com", "user-b@example.com"


@pytest.mark.parametrize("rows, kept, excluded", [
    # .. a host's newer account replaces its older one, in every bucket, fresh or not
    ([_quota("host-a", A, 20), _quota("host-a", A, 20, bucket="claude"), _quota("host-a", B, 1)],
     [("host-a", B)], {"superseded_on_host": 2}),
    ([_quota("host-a", None, 200), _quota("host-a", A, 100)], [("host-a", A)], {"superseded_on_host": 1}),
    # .. the superseded host's snapshot does not hide the account where another host still uses it
    ([_quota("host-a", A, 10), _quota("host-a", B, 1), _quota("host-b", A, 12)],
     [("host-a", B), ("host-b", A)], {"superseded_on_host": 1}),
    # .. the legacy provider name: replaced on its own host at once, by the fleet once stale
    ([_quota("host-a", None, 10, "antigravity"), _quota("host-a", A, 5)], [("host-a", A)], {"legacy_provider": 1}),
    ([_quota("host-a", None, 300, "antigravity"), _quota("host-b", A, 1)], [("host-b", A)], {"legacy_provider": 1}),
    ([_quota("host-a", None, 10, "antigravity"), _quota("host-b", A, 1)], [("host-a", None), ("host-b", A)], {}),
    # .. a window that has reset, up to this very moment; its host's newer account still supersedes the older one
    ([_quota("host-a", A, 1, resets=timedelta(0)), _quota("host-a", A, 1, bucket="claude", resets=timedelta(seconds=1))],
     [("host-a", A)], {"expired_window": 1}),
    ([_quota("host-a", A, 50), _quota("host-a", B, 20, resets=timedelta(minutes=-1))], [],
     {"superseded_on_host": 1, "expired_window": 1}),
    # .. a stale account behind a fresh one of the same bucket on another host
    ([_quota("host-a", A, 31), _quota("host-b", B, 30)], [("host-b", B)], {"retired_account": 1}),
    ([_quota("host-a", A, 30), _quota("host-b", B, 1)], [("host-a", A), ("host-b", B)], {}),
    ([_quota("host-a", A, 300), _quota("host-b", B, 1, bucket="claude")], [("host-a", A), ("host-b", B)], {}),
    # .. a provider's only account stays however old, once, from the host that saw it last
    ([_quota("host-a", None, 900, "anthropic"), _quota("host-b", None, 800, "anthropic"), _quota("host-a", A, 1)],
     [("host-b", None), ("host-a", A)], {}),
])
def test_list_quotas_leaves_out_superseded_host_snapshots(rows, kept, excluded):
    for given in (rows, rows[::-1]):
        out = m.list_quotas(FakeConnection(given), now=NOW)
        assert sorted((i["host"], str(i["account"])) for i in out["items"]) == sorted((h, str(a)) for h, a in kept)
        assert out["excluded"] == excluded
        assert set(out["accounts"]) == {f"{i['provider']}:{i['account'] or ''}" for i in out["items"]}
        assert set(out["providers"]) == {i["provider"] for i in out["items"]}


def _session(sid, host, harness, usage, agent=None, parent=None):
    return {"id": sid, "uid": f"u-{sid}", "host": host, "harness": harness, "title": f"t-{sid}", "parent_id": parent,
            "subagent": parent is not None, "models": None, "usage": usage, "agent": agent}


def _usage(model, inp, out, cr=0, cw=0):
    row = {"input_tokens": inp, "output_tokens": out, "cache_read_tokens": cr, "cache_write_tokens": cw}
    return {**row, "by_model": {model: dict(row)}}


def test_usage_report_groups_shares_top_sessions_and_spend():
    rows = [_session("sess-1", "a", "cc", _usage("claude-opus-5-5", 1_000_000, 0), agent="dev"),
            _session("sess-2", "a", "codex", _usage("gpt-6", 100, 10), agent="dev", parent="sess-1"),
            _session("sess-3", "b", "agy", json.dumps(_usage("gemini-pro", 2_000_000, 100_000)))]
    seen = {}

    def spend(**kw):
        seen.update(kw)
        return {"spend_usd": 3.0}

    con = FakeConnection(rows)
    report = m.usage_report(con, window="1h", group_by="host", pricing=PRICING, litellm_spend_fn=spend, now=NOW)
    assert con.calls[0][1][-1] == NOW - timedelta(hours=1)
    assert report["totals"]["sessions"] == 3 and report["totals"]["estimated_cost_usd"] == 13.5
    assert [(g["key"], g["estimated_cost_usd"], g["cost_share_pct"]) for g in report["groups"]] == [("a", 10.0, 74.07), ("b", 3.5, 25.93)]
    assert report["unpriced_models"] == ["gpt-6"] and report["pricing_error"] is None
    assert report["litellm_spend"] == {"spend_usd": 3.0} and report["litellm_error"] is None and seen["window"] == "1h"
    top = report["top_sessions"]
    assert [s["id"] for s in top] == ["sess-1", "sess-3", "sess-2"] and top[2]["harness"] == "cx" and top[2]["subagent"] is True
    assert set(top[0]) >= {"id", "uid", "host", "harness", "agent", "title", "subagent", "parent_id", "models", "input_tokens",
                           "output_tokens", "cache_read_tokens", "cache_write_tokens", "estimated_cost_usd"}

    by_model = m.usage_report(FakeConnection(rows), window="24h", group_by="model", pricing=PRICING, now=NOW)
    assert [g["key"] for g in by_model["groups"]] == ["claude-opus-5-5", "gemini-pro", "gpt-6"]
    by_agent = m.usage_report(FakeConnection(rows), window="24h", group_by="agent", pricing=PRICING, now=NOW)
    assert [(g["key"], g["sessions"]) for g in by_agent["groups"]] == [("dev", 2), ("(none)", 1)]

    def broken(**_kw):
        raise ConnectionError("proxy down")
    failed = m.usage_report(FakeConnection(rows), window="7d", group_by="session", pricing={"models": {}, "pricing_error": "no table"},
                            litellm_spend_fn=broken, now=NOW)
    assert failed["litellm_spend"] is None and failed["litellm_error"] == "ConnectionError: proxy down"
    assert failed["pricing_error"] == "no table" and failed["groups"][0]["cost_share_pct"] is None
    with pytest.raises(ValueError, match="window"):
        m.usage_report(FakeConnection(), window="2h", pricing=PRICING)


def test_usage_report_counts_only_buckets_inside_the_window():
    five_days = {**_usage("claude-opus-5-5", 5_000_000, 0), "buckets": {
        "2026-12-17T12:00Z": _usage("claude-opus-5-5", 4_000_000, 0),
        "2026-12-22T11:00Z": _usage("claude-opus-5-5", 600_000, 0),
        "2026-12-22T11:45Z": _usage("claude-opus-5-5", 400_000, 0)}}
    old_only = {**_usage("gemini-pro", 1_000_000, 0), "buckets": {"2026-12-21T09:15Z": _usage("gemini-pro", 1_000_000, 0)}}
    rows = [_session("five", "a", "cc", five_days), _session("old", "b", "agy", json.dumps(old_only)),
            _session("legacy", "c", "agy", _usage("gemini-pro", 2_000_000, 0))]

    def report(window):
        r = m.usage_report(FakeConnection(rows), window=window, group_by="session", pricing=PRICING, now=NOW)
        return ([(s["id"], s["input_tokens"], s["estimated_cost_usd"]) for s in r["top_sessions"]], r["totals"]["sessions"],
                r["totals"]["input_tokens"], r["bucketed_sessions"], r["legacy_sessions"])

    assert report("15m") == ([("five", 400_000, 4.0), ("legacy", 2_000_000, 2.5)], 2, 2_400_000, 1, 1)
    assert report("1h") == ([("five", 1_000_000, 10.0), ("legacy", 2_000_000, 2.5)], 2, 3_000_000, 1, 1)
    assert report("7d") == ([("five", 5_000_000, 50.0), ("legacy", 2_000_000, 2.5), ("old", 1_000_000, 1.25)], 3, 8_000_000, 2, 1)
    assert m.window_usage(five_days["buckets"], NOW + timedelta(hours=1)) == {}
    with pytest.raises(ValueError, match="invalid usage bucket"):
        m.window_usage({"lunchtime": {}}, NOW)


def test_routes_validate_store_dedupe_and_serve(tmp_path):
    con = FakeConnection()
    app = FastAPI()
    m.register_session_manager_routes(app, lambda: con, pricing_path=str(tmp_path / "missing.yaml"))
    base = m.DEFAULT_ROUTE_PREFIX
    snap = {"provider": "anthropic", "bucket": "five_hour", "window_label": "5h", "used_pct": 12.5, "host": "a"}
    with TestClient(app) as tc:
        assert tc.post(f"{base}/quotas", json={"snapshots": [{"provider": "x"}]}).status_code == 422
        assert tc.post(f"{base}/quotas", json={"snapshots": []}).status_code == 422
        res = tc.post(f"{base}/quotas", json=snap).json()
        assert res == {"inserted": 1, "deduped": 0, "pruned": 1}
        *schema, (insert, params), (prune, retention) = con.calls
        assert tuple(sql for sql, _ in schema) == m.QUOTAS_DDL_STATEMENTS
        assert "INSERT INTO sessions.quotas" in insert and "NOT EXISTS" in insert and params[-1] == m.QUOTA_DEDUPE_SECONDS
        assert "DELETE FROM ONLY sessions.quotas WHERE ts < now()" in prune and retention == (m.QUOTA_RETENTION_DAYS,)
        assert tc.post(f"{base}/quotas", json={"snapshots": [snap, snap]}).json() == {"inserted": 2, "deduped": 0}  # .. pruned once an hour
        assert tc.get(f"{base}/quotas").json()["items"] == []
        assert tc.get(f"{base}/quotas", params={"floor_pct": 12.5}).json()["floor_pct"] == 12.5
        assert [tc.get(f"{base}/quotas", params={"floor_pct": v}).status_code for v in (-1, 100, "low")] == [422, 422, 422]
        assert tc.get(f"{base}/usage", params={"group_by": "planet"}).status_code == 422
        usage = tc.get(f"{base}/usage", params={"window": "15m", "group_by": "agent"}).json()
        assert usage["window"] == "15m" and "missing.yaml" in usage["pricing_error"] and "litellm_spend" not in usage
