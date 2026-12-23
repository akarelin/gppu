"""Quota snapshots of Claude Code, Codex and Antigravity to `POST {api}/sessions/manager/quotas`, and the hours left to
the 5% floor read back from it (`quota_eta`).

At most one push a minute per `(provider, bucket, host, account)`, gated by `quota_push.json` in the status line cache;
a failed push or probe is written to that file (`last_error`) and to stderr, never to stdout, and returns False. Stdlib
only, and urllib is imported only when a push is due: the status line and hooks call this on every render.

`quota_eta` only reads `quota_eta.json`. Once a minute it starts a detached `statusline quotas`, which probes the
Antigravity hub, pushes its quotas and fetches the fleet's into that file: no render or hook waits for any of it.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from statusline.cache import _cache_dir

AGY_DAEMON = Path.home() / ".gemini" / "antigravity-cli" / "daemon"
AGY_STATUS = "/exa.language_server_pb.LanguageServerService/GetUserStatus"
ETA_TTL = 60  # .. seconds between refreshes of `quota_eta.json`
FRESH_SECONDS = 1800  # .. an older snapshot says nothing about now
FLOOR_PCT = 5
AGY_FAMILIES = ("claude", "gpt")  # .. any other Antigravity model is a Gemini one
FIELDS = ("provider", "harness", "bucket", "window_label", "used_pct", "remaining_pct", "resets_at", "host", "account",
          "captured_at", "raw_json")


def _host() -> str:
    return socket.gethostname().split(".")[0].lower()


def _iso(ts: Any) -> str | None:
    """An epoch (seconds) or ISO text as ISO UTC."""
    if ts in (None, ""):
        return None
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(float(ts), timezone.utc).isoformat()
    return str(ts)


def _window(minutes: Any, default: str) -> str:
    if not minutes:
        return default
    m = int(minutes)
    return f"{m // 1440}d" if m % 1440 == 0 else f"{m // 60}h" if m % 60 == 0 else f"{m}m"


def snapshot(provider: str, harness: str, bucket: str, window_label: str, used_pct: Any, resets_at: Any = None, *,
             host: str | None = None, account: str | None = None, raw: dict | None = None) -> dict[str, Any]:
    used = round(float(used_pct), 4)
    return {"provider": provider, "harness": harness, "bucket": bucket, "window_label": window_label, "used_pct": used,
            "remaining_pct": round(100.0 - used, 4), "resets_at": _iso(resets_at), "host": host or _host(),
            "account": account, "captured_at": datetime.now(timezone.utc).isoformat(), "raw_json": raw or {}}


def extract_claude_rate_limits(data: dict[str, Any], host: str | None = None) -> list[dict[str, Any]]:
    """`rate_limits.five_hour` and `seven_day` of Claude Code's status line input, with the session's cost in `raw_json`."""
    limits = data.get("rate_limits") or {}
    cost = (data.get("cost") or {}).get("total_cost_usd")
    return [snapshot("anthropic", "cc", bucket, label, w["used_percentage"], w.get("resets_at"), host=host,
                     raw={**w, "total_cost_usd": cost})
            for bucket, label in (("five_hour", "5h"), ("seven_day", "7d"))
            if isinstance(w := limits.get(bucket), dict) and w.get("used_percentage") is not None]


def extract_codex_rate_limits(rate_limits: Any, host: str | None = None) -> list[dict[str, Any]]:
    """Codex windows: the status line's list of snaps (`primary_limit`, `secondary_limit`) or a transcript's `token_count`
    `rate_limits` (`primary`, `secondary`), each with `used_percent` and `resets_at` (or `resets_in_seconds`)."""
    snaps = [rate_limits] if isinstance(rate_limits, dict) else rate_limits or []
    now = time.time()
    out = []
    for snap in snaps:
        if not isinstance(snap, dict):
            continue
        limit_id = str(snap.get("limit_id") or "")
        for bucket in ("primary_limit", "secondary_limit"):
            w = snap.get(bucket) or snap.get(bucket.removesuffix("_limit"))
            if not isinstance(w, dict) or w.get("used_percent") is None:
                continue
            resets = w.get("resets_at")
            if resets is None and w.get("resets_in_seconds") is not None:
                resets = now + float(w["resets_in_seconds"])
            raw = {**w, **{k: v for k, v in snap.items() if not isinstance(v, dict)}}
            out.append(snapshot("openai", "cx", f"{limit_id}/{bucket}" if limit_id and limit_id != "codex" else bucket,
                                _window(w.get("window_minutes"), bucket), w["used_percent"], resets, host=host, raw=raw))
    return out


def _post(url: str, body: Any, timeout: float, headers: dict[str, str] | None = None) -> Any:
    from urllib.request import Request, urlopen
    req = Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                  headers={"Content-Type": "application/json", "Accept": "application/json", **(headers or {})})
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw) if raw.strip() else {}


def _agy_window(reset_time: Any) -> str:
    """`5d` while the quota's reset is more than a day away, else `5h`; a quota without a parseable resetTime is an error."""
    if not reset_time:
        raise ValueError("Antigravity quota without resetTime")
    reset = datetime.fromisoformat(str(reset_time))
    reset = reset if reset.tzinfo else reset.replace(tzinfo=timezone.utc)
    return "5d" if (reset - datetime.now(timezone.utc)).total_seconds() > 86400 else "5h"


def discover_agy_quotas(timeout: float = 2.0, host: str | None = None) -> list[dict[str, Any]]:
    """Antigravity's quota per model family (the most used model of each) from the local hub's `GetUserStatus`, found by
    its daemon file (port, CSRF token); the newest file whose hub answers wins. No daemon file: no snapshots. The window
    label comes from each family's resetTime (`_agy_window`), the account from the hub's user email."""
    files = sorted(AGY_DAEMON.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True) if AGY_DAEMON.is_dir() else []
    error: Exception | None = None
    for f in files:
        d = json.loads(f.read_text(encoding="utf-8"))
        if not d.get("httpPort"):
            continue
        try:
            status = _post(f"http://127.0.0.1:{d['httpPort']}{AGY_STATUS}", {}, timeout,
                           {"X-Codeium-Csrf-Token": str(d.get("csrfToken") or ""), "Connect-Protocol-Version": "1"})
        except OSError as exc:  # .. a hub that exited left its file: the next one
            error = exc
            continue
        user = status.get("userStatus") or {}
        plan = user.get("planStatus") or {}
        families: dict[str, dict[str, Any]] = {}
        for cfg in (user.get("cascadeModelConfigData") or {}).get("clientModelConfigs") or []:
            quota = cfg.get("quotaInfo") or {}
            if not quota:
                continue
            label = str(cfg.get("label") or "")
            rem = float(quota.get("remainingFraction") or 0.0)  # .. JSON of an exhausted quota omits the zero fraction
            fam = families.setdefault(next((f for f in AGY_FAMILIES if f in label.lower()), "gemini"),
                                      {"rem": rem, "resets": quota.get("resetTime"), "models": []})
            if rem < fam["rem"]:
                fam["rem"], fam["resets"] = rem, quota.get("resetTime")
            fam["models"].append(label)
        raw_plan = {"plan_name": (plan.get("planInfo") or {}).get("planName"),
                    "available_prompt_credits": plan.get("availablePromptCredits"),
                    "available_flow_credits": plan.get("availableFlowCredits")}
        return [snapshot("google", "agy", family, _agy_window(v["resets"]), (1.0 - v["rem"]) * 100.0, v["resets"],
                         host=host, account=user.get("email") or None,
                         raw={**raw_plan, "remaining_fraction": v["rem"], "models": v["models"]})
                for family, v in sorted(families.items())]
    if error:
        raise error
    return []


def _state_path(state_path: Any) -> Path:
    return Path(state_path) if state_path else _cache_dir() / "quota_push.json"


def _load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    return data if isinstance(data, dict) else {}


def _save(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _finish(path: Path, state: dict[str, Any], error: str | None) -> bool:
    """`state` saved with the attempt's outcome; True without an error."""
    state["last_error"] = {"at": datetime.now(timezone.utc).isoformat(), "error": error} if error else None
    _save(path, state)
    if error:
        print(f"statusline quota_push: {error}", file=sys.stderr)
    return error is None


def push_quotas(snapshots: list[dict[str, Any]], api_url: str | None = None, state_path: Any = None, timeout: float = 0.4,
                min_interval_sec: float = 60) -> bool:
    """The snapshots whose `(provider, bucket, host, account)` was not pushed in the last `min_interval_sec`, to the API;
    True when sent. The attempt is stamped either way, so an unreachable API costs one timeout a minute."""
    if not snapshots:
        return False
    path = _state_path(state_path)
    state = _load(path)
    now = time.time()
    fresh = []
    for s in snapshots:
        s = {k: s.get(k) for k in FIELDS}
        s["host"] = s["host"] or _host()
        key = f"{s['provider']}|{s['bucket']}|{s['host']}|{s['account'] or ''}"
        if now - float(state.get(key) or 0) >= min_interval_sec:
            state[key] = now
            fresh.append(s)
    if not fresh:
        return False
    error = None
    try:
        _post(f"{_api(api_url)}/sessions/manager/quotas", {"snapshots": fresh}, timeout)
    except Exception as exc:  # .. declared recovery: the status line and hooks go on; the error is kept and printed
        error = f"{type(exc).__name__}: {exc}"
    return _finish(path, state, error)


def push_due(provider: str, extract: Callable[..., list[dict[str, Any]]], *args: Any, api_url: str | None = None,
             state_path: Any = None, min_interval_sec: float = 60) -> bool:
    """`extract(*args)` pushed when `provider` was not probed on this host in the last `min_interval_sec`. The probe is
    stamped before it runs, so a failing one (a stale hub, a malformed payload) costs one try a minute."""
    path = _state_path(state_path)
    state = _load(path)
    key = f"probe|{provider}|{_host()}"
    now = time.time()
    if now - float(state.get(key) or 0) < min_interval_sec:
        return False
    state[key] = now
    try:
        snapshots = extract(*args)
    except Exception as exc:  # .. declared recovery, as in push_quotas
        _finish(path, state, f"{provider} probe: {type(exc).__name__}: {exc}")
        return False
    _save(path, state)
    return push_quotas(snapshots, api_url, state_path, min_interval_sec=min_interval_sec)


def _api(api_url: str | None) -> str:
    api = (api_url or os.environ.get("LD_API_URL", "").strip() or _api_base()).rstrip("/")
    if not api:
        raise RuntimeError("no Linked Data API: pass api_url, set LD_API_URL or LD_API, or configure ld_api in gppu")
    return api


def _api_base() -> str:
    from statusline.ld_task import _api_base as base  # .. the status line's own discovery: LD_API, cache, gppu config
    return base()


# region - hours to the floor
def _eta_path() -> Path:
    return _cache_dir() / "quota_eta.json"


def _spawn(args: list[str]) -> None:
    """`statusline <args>` detached: it outlives this process and holds none of its pipes."""
    import subprocess
    frozen = getattr(sys, "frozen", False)
    detach = {"creationflags": 0x08000200} if sys.platform == "win32" else {"start_new_session": True}  # .. no window, own group
    subprocess.Popen([sys.executable, *([] if frozen else ["-m", "statusline"]), *args],
                     cwd=None if frozen else Path(__file__).parent.parent,
                     env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},  # .. a onefile parent's unpacked folder goes with it
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **detach)


def refresh_due(api_url: str | None = None) -> dict[str, Any]:
    """The cached quotas as they are; a refresh is started in the background when the last one is ETA_TTL seconds old."""
    path = _eta_path()
    cache = _load(path)
    now = time.time()
    if now - float(cache.get("attempted_at") or 0) >= ETA_TTL:
        cache["attempted_at"] = now
        _save(path, cache)
        _spawn(["quotas", *(["--api", api_url] if api_url else [])])
    return cache


def refresh(api_url: str | None = None) -> bool:
    """Antigravity's quotas pushed when due, then the fleet's `providers` and `accounts` fetched into `quota_eta.json`."""
    push_due("google", discover_agy_quotas, api_url=api_url)
    path = _eta_path()
    cache = _load(path)
    error = None
    try:
        from statusline.ld_task import _api_get
        data = _api_get(f"{_api(api_url)}/sessions/manager/quotas?floor_pct={FLOOR_PCT}", timeout=10)
        cache.update(fetched_at=time.time(), providers=data["providers"], accounts=data["accounts"])
    except Exception as exc:  # .. declared recovery: the error is kept beside the last answer, which ages out by itself
        error = f"{type(exc).__name__}: {exc}"
    return _finish(path, cache, error)


def main(argv: list[str]) -> None:
    import argparse
    ap = argparse.ArgumentParser(prog="statusline quotas", description="Push this host's Antigravity quotas and refresh the cached quota ETA.")
    ap.add_argument("--api", help="Linked Data API base URL (default: LD_API_URL, LD_API, else the gppu configuration)")
    if not refresh(ap.parse_args(argv).api):
        sys.exit(1)


def _local_account(provider: str) -> str:
    """The account of `provider` this host pushed last: the one signed in here."""
    mine = [(float(ts), key.split("|", 3)[3]) for key, ts in _load(_state_path(None)).items()
            if key.startswith(f"{provider}|") and key.split("|", 3)[2] == _host()]
    return max(mine)[1] if mine else ""


def quota_eta(provider: str) -> dict[str, str]:
    """`{text, urgency}` (`⏳ 1.8h→5% (5d)`; red, orange or dim) of the tightest quota of this host's own account, or of
    the provider when no local account is known. `{}` without a fresh snapshot, and while nothing burns above the floor.
    A quota whose window resets before it reaches the floor stays dim."""
    cache = refresh_due()
    account = _local_account(provider)
    head = (cache.get("accounts") or {}).get(f"{provider}:{account}") if account else (cache.get("providers") or {}).get(provider)
    if not head:
        return {}
    now = time.time()
    if head["stale_seconds"] + now - cache["fetched_at"] > FRESH_SECONDS:
        return {}
    if head["resets_at"] and datetime.fromisoformat(head["resets_at"]).timestamp() <= now:
        return {}
    if head["min_remaining_pct"] <= FLOOR_PCT:
        hours, urgency = "0", "red"
    elif head["burn_rate_pct_per_hr"] and head["eta_floor_minutes"] is not None:
        eta = head["eta_floor_minutes"] / 60
        hours = f"{eta:.1f}"
        urgency = "dim" if eta > 8 or head.get("floor_before_reset") is False else "orange" if eta > 2 else "red"
    else:
        return {}
    return {"text": f"⏳ {hours}h→{FLOOR_PCT}% ({head['window_label']})", "urgency": urgency}
# endregion
