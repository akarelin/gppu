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
        sqls = [sql for sql, _ in con.calls]
        assert "CREATE TABLE IF NOT EXISTS sessions.quotas" in sqls[0] and "idx_sessions_quotas_latest" in sqls[1]
        assert "INSERT INTO sessions.quotas" in sqls[2] and "NOT EXISTS" in sqls[2] and "DELETE FROM ONLY sessions.quotas" in sqls[3]
        assert con.calls[2][1][-1] == m.QUOTA_DEDUPE_SECONDS and con.calls[3][1] == (m.QUOTA_RETENTION_DAYS,)
        assert tc.post(f"{base}/quotas", json={"snapshots": [snap, snap]}).json() == {"inserted": 2, "deduped": 0}  # .. pruned once an hour
        assert tc.get(f"{base}/quotas").json()["items"] == []
        assert tc.get(f"{base}/usage", params={"group_by": "planet"}).status_code == 422
        usage = tc.get(f"{base}/usage", params={"window": "15m", "group_by": "agent"}).json()
        assert usage["window"] == "15m" and "missing.yaml" in usage["pricing_error"] and "litellm_spend" not in usage
