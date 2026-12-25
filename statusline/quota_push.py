"""Quota snapshots of Claude Code, Codex and Antigravity to `POST {api}/sessions/manager/quotas`, and the hours left to
the 5% floor read back from it (`quota_eta`).

At most one push a minute per `(provider, bucket, window_label, host, account)`, gated by `quota_push.json` in the status line cache;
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
AGY_QUOTA_SUMMARY = "/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
ETA_TTL = 60  # .. seconds between refreshes of `quota_eta.json`
FRESH_SECONDS = 1800  # .. an older snapshot says nothing about now
FRESH_CC_SESSION_SECONDS = 120  # .. a Claude Code terminal idle longer than this carries cached rate_limits
CC_USAGE_RETENTION_SECONDS = 7 * 86400
FLOOR_PCT = 5
AGY_WINDOW_LABELS = {"weekly": "7d", "7d": "7d", "5h": "5h"}
ETA_ITEM_FIELDS = ("provider", "harness", "bucket", "window_label", "used_pct", "remaining_pct", "resets_at",
                   "account", "burn_rate_pct_per_hr", "eta_floor_minutes", "floor_before_reset", "stale_seconds")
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
    sid = str(data.get("session_id") or "").strip() or None
    extra = {"total_cost_usd": cost, **({"session_id": sid} if sid else {})}
    return [snapshot("anthropic", "cc", bucket, label, w["used_percentage"], w.get("resets_at"), host=host,
                     raw={**w, **extra})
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


def _agy_bucket_family(bucket_id: str, group_name: str) -> str:
    """Canonical bucket name (`gemini`, `claude`, `gpt`, else explicit prefix) from `RetrieveUserQuotaSummary`."""
    bid = bucket_id.strip().lower()
    prefix = bid.split("-", 1)[0] if bid else ""
    group = group_name.strip().lower()
    if prefix == "gemini" or "gemini" in group:
        return "gemini"
    if prefix in ("3p", "claude") or "claude" in group:
        return "claude"
    if prefix == "gpt" or "gpt" in group:
        return "gpt"
    if prefix:
        return prefix
    raise ValueError(f"Antigravity quota bucket without bucketId or group: {bucket_id!r} / {group_name!r}")


def _agy_window_label(window: Any, bucket_id: str) -> str:
    """Explicit window label (`7d` for `weekly`, `5h` for `5h`) from `RetrieveUserQuotaSummary`, never guessed from resetTime."""
    raw = str(window or "").strip().lower()
    if not raw:
        raise ValueError(f"Antigravity quota bucket {bucket_id!r} without window")
    return AGY_WINDOW_LABELS.get(raw, raw)


def discover_agy_quotas(timeout: float = 2.0, host: str | None = None) -> list[dict[str, Any]]:
    """Antigravity's explicit quota buckets (`5h` and `7d`/weekly for Gemini and 3p/Claude) from the local hub's
    `RetrieveUserQuotaSummary`, enriched with account/tier/plan from `GetUserStatus`. Found by daemon file (port, CSRF
    token); the newest file whose hub answers wins. No daemon file: no snapshots."""
    files = sorted(AGY_DAEMON.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True) if AGY_DAEMON.is_dir() else []
    error: Exception | None = None
    for f in files:
        d = json.loads(f.read_text(encoding="utf-8"))
        if not d.get("httpPort"):
            continue
        base = f"http://127.0.0.1:{d['httpPort']}"
        headers = {"X-Codeium-Csrf-Token": str(d.get("csrfToken") or ""), "Connect-Protocol-Version": "1"}
        try:
            summary = _post(f"{base}{AGY_QUOTA_SUMMARY}", {}, timeout, headers)
            status = _post(f"{base}{AGY_STATUS}", {}, timeout, headers)
        except OSError as exc:  # .. a hub that exited left its file: the next one
            error = exc
            continue
        user = status.get("userStatus") or {}
        plan = user.get("planStatus") or {}
        tier = user.get("userTier") or {}
        raw_plan = {
            "user_tier": tier.get("name"),
            "plan_name": (plan.get("planInfo") or {}).get("planName"),
            "available_prompt_credits": plan.get("availablePromptCredits"),
            "available_flow_credits": plan.get("availableFlowCredits"),
        }
        body = summary.get("response") if isinstance(summary.get("response"), dict) else summary
        groups = body.get("groups") or []
        snaps: list[dict[str, Any]] = []
        for grp in groups:
            if not isinstance(grp, dict):
                continue
            group_name = str(grp.get("displayName") or "")
            for b in grp.get("buckets") or []:
                if not isinstance(b, dict):
                    continue
                bucket_id = str(b.get("bucketId") or "")
                family = _agy_bucket_family(bucket_id, group_name)
                window_label = _agy_window_label(b.get("window"), bucket_id)
                rem = float(b.get("remainingFraction") or 0.0)  # .. protobuf JSON omits a zero fraction
                resets = b.get("resetTime") or None  # .. untouched 100% buckets (e.g. 3p-5h) omit resetTime
                snaps.append(snapshot(
                    "google", "agy", family, window_label, (1.0 - rem) * 100.0, resets,
                    host=host, account=user.get("email") or None,
                    raw={
                        **raw_plan,
                        "bucket_id": bucket_id,
                        "group": group_name,
                        "window": b.get("window"),
                        "description": b.get("description"),
                        "remaining_fraction": rem,
                    },
                ))
        if not snaps:
            raise ValueError("Antigravity RetrieveUserQuotaSummary returned no quota buckets")
        return sorted(snaps, key=lambda s: (s["bucket"], s["window_label"]))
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
    """The snapshots whose `(provider, bucket, window_label, host, account)` was not pushed in the last `min_interval_sec`,
    to the API; True when sent. The attempt is stamped either way, so an unreachable API costs one timeout a minute."""
    if not snapshots:
        return False
    path = _state_path(state_path)
    state = _load(path)
    now = time.time()
    fresh = []
    for s in snapshots:
        s = {k: s.get(k) for k in FIELDS}
        s["host"] = s["host"] or _host()
        key = f"{s['provider']}|{s['bucket']}|{s['window_label']}|{s['host']}|{s['account'] or ''}"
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


def _claude_usage_fingerprint(data: dict[str, Any]) -> list[float | int | None] | None:
    """Session API-activity counters from Claude Code stdin; None when stdin carries no cost/token fields."""
    cost = data.get("cost") if isinstance(data.get("cost"), dict) else {}
    ctx = data.get("context_window") if isinstance(data.get("context_window"), dict) else {}
    vals = [cost.get("total_cost_usd"), cost.get("total_api_duration_ms"),
            ctx.get("total_input_tokens"), ctx.get("total_output_tokens")]
    return vals if any(v is not None for v in vals) else None


def push_claude_rate_limits(data: dict[str, Any], api_url: str | None = None, state_path: Any = None,
                            min_interval_sec: float = 60) -> bool:
    """Push Claude Code `rate_limits` only when the session has active API usage/cost growth.

    Idle terminals keep re-rendering stale cached `rate_limits` from hours earlier; skipping unchanged or zero-usage
    sessions before `push_due` prevents stale percentages from poisoning `sessions.quotas` without blocking active
    siblings on the same host."""
    if not data.get("rate_limits"):
        return False
    sid = str(data.get("session_id") or "").strip()
    fp = _claude_usage_fingerprint(data)
    path = _state_path(state_path)
    now = time.time()
    if sid and fp is not None:
        state = _load(path)
        ukey = f"cc_usage|{sid}"
        prev = state.get(ukey)
        prev_fp = prev.get("fp") if isinstance(prev, dict) else None
        if prev_fp == fp:
            return False
        if prev_fp is None:
            zero_usage = all(v in (None, 0, 0.0) for v in fp)
            stale_transcript = False
            tpath = str(data.get("transcript_path") or "").strip()
            if not zero_usage and tpath:
                try:
                    tp = Path(tpath)
                    if tp.is_file() and now - tp.stat().st_mtime > FRESH_CC_SESSION_SECONDS:
                        stale_transcript = True
                except OSError:
                    pass
            if zero_usage or stale_transcript:
                state = {k: v for k, v in state.items()
                         if not (k.startswith("cc_usage|") and isinstance(v, dict)
                                 and now - float(v.get("at") or 0) > CC_USAGE_RETENTION_SECONDS)}
                state[ukey] = {"fp": fp, "at": now}
                _save(path, state)
                return False
    pushed = push_due("anthropic", extract_claude_rate_limits, data, api_url=api_url, state_path=state_path,
                      min_interval_sec=min_interval_sec)
    if pushed and sid and fp is not None:
        state = _load(path)
        state = {k: v for k, v in state.items()
                 if not (k.startswith("cc_usage|") and isinstance(v, dict)
                         and now - float(v.get("at") or 0) > CC_USAGE_RETENTION_SECONDS)}
        state[f"cc_usage|{sid}"] = {"fp": fp, "at": now}
        _save(path, state)
    return pushed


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
    if now - float(cache.get("attempted_at") or 0) >= ETA_TTL or "items" not in cache:
        cache["attempted_at"] = now
        cache.setdefault("items", [])
        _save(path, cache)
        _spawn(["quotas", *(["--api", api_url] if api_url else [])])
    return cache


def refresh(api_url: str | None = None) -> bool:
    """Antigravity's quotas pushed when due, then the fleet's `items`, `providers` and `accounts` fetched into `quota_eta.json`."""
    push_due("google", discover_agy_quotas, api_url=api_url)
    path = _eta_path()
    cache = _load(path)
    error = None
    try:
        from statusline.ld_task import _api_get
        data = _api_get(f"{_api(api_url)}/sessions/manager/quotas?floor_pct={FLOOR_PCT}", timeout=10)
        items = [{k: it.get(k) for k in ETA_ITEM_FIELDS} for it in data.get("items") or [] if isinstance(it, dict)]
        cache.update(fetched_at=time.time(), items=items, providers=data["providers"], accounts=data["accounts"])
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
    host = _host()
    mine: list[tuple[float, str]] = []
    for key, ts in _load(_state_path(None)).items():
        if not isinstance(ts, (int, float)):
            continue
        parts = key.split("|")
        if len(parts) in (4, 5) and parts[0] == provider and parts[-2] == host:
            mine.append((float(ts), parts[-1]))
    return max(mine)[1] if mine else ""


WEEKLY_WINDOWS = ("7d", "5d")
_GRADIENT = (196, 202, 208, 214, 220, 226, 190, 154, 118, 82, 46)


def _fmt_dur_units(hours: float, *, at_floor: bool = False) -> str:
    """Compact duration with m/h/d units: `0m` if <=0, `{m}m` <1h, `{h:.1f}h` (strip `.0`) <10h, `{h}h` <=96h, `{d}d` >96h."""
    if at_floor or hours <= 0.0:
        return "0m"
    if hours < 1.0:
        mins = max(1, round(hours * 60.0))
        return "1h" if mins >= 60 else f"{mins}m"
    if round(hours, 1) < 10.0:
        txt = f"{hours:.1f}"
        if txt.endswith(".0"):
            txt = txt[:-2]
        return f"{txt}h"
    whole = round(hours)
    if whole <= 96:
        return f"{whole}h"
    return f"{max(4, round(hours / 24.0))}d"


def _fmt_reset_part(hours_to_reset: float | None) -> str:
    """Compact reset suffix: `/{m}m` <1h, `/{h}h` <48h, `/{d}d` >=48h."""
    if hours_to_reset is None or hours_to_reset <= 0.0:
        return ""
    if hours_to_reset < 1.0:
        mins = max(1, round(hours_to_reset * 60.0))
        return "/1h" if mins >= 60 else f"/{mins}m"
    if hours_to_reset < 48.0:
        hrs = max(1, round(hours_to_reset))
        return "/2d" if hrs >= 48 else f"/{hrs}h"
    return f"/{max(2, round(hours_to_reset / 24.0))}d"


def _temp_fg_color(runway_hrs: float, max_hrs: float) -> int:
    f = float(runway_hrs) / float(max_hrs) if max_hrs > 0 else 0.0
    idx = min(len(_GRADIENT) - 1, max(0, round(f * (len(_GRADIENT) - 1))))
    return _GRADIENT[idx]


def format_safe_weekly_limit(provider: str, remaining_pct: float) -> dict[str, Any]:
    """Render a safe (non-burning) weekly limit indicator (`87%`, muted sage >20% or amber <=20%, no bg fill, no provider glyph)."""
    from statusline.templates import PROVIDER_GLYPHS, load_theme, theme_color, theme_threshold

    theme = load_theme()
    default_glyph, default_ansi = PROVIDER_GLYPHS.get(provider, ("◎", "38;5;252"))
    prov_glyph = str((theme.get("provider_glyphs") or {}).get(provider) or default_glyph)
    prov_ansi = str((theme.get("colors") or {}).get(f"provider_{provider}") or default_ansi)
    rem_int = max(0, min(100, round(float(remaining_pct))))
    low_pct = theme_threshold("safe_low_pct")
    safe_ansi = theme_color("limit_safe_low") if float(remaining_pct) <= low_pct else theme_color("limit_safe")
    text = f"{rem_int}%"
    formatted = f"\x1b[{safe_ansi}m{rem_int}%\x1b[0m"
    urgency = "orange" if float(remaining_pct) <= low_pct else "dim"
    return {
        "text": text,
        "formatted": formatted,
        "ansi": safe_ansi,
        "provider_glyph": prov_glyph,
        "provider_ansi": prov_ansi,
        "urgency": urgency,
        "window_label": "7d",
        "hits_floor": False,
        "remaining_pct": float(remaining_pct),
    }


def quota_eta(provider: str) -> dict[str, Any]:
    """Weekly (`7d`/`5d` ONLY — ignores `5h` completely) `C3` (`fg_then_bg`) limit indicator.

    `⏳ ` is ALWAYS on black with a trailing space (never inside a background fill):
      - Safe (`not hits_floor`): `✦ 87%` muted sage `38;5;108` (`>20%`) or amber `38;5;214` (`<=20%`), NO bg fill.
      - Burning to 5% floor before reset:
        * `<= 6h` (or at floor): `✦ ⏳ [48;5;196;38;5;15;1m {dur} [0m` + dim `{rst}` + `{bang}`
        * `6h < runway <= 12h`:  `✦ ⏳ [48;5;208;38;5;16;1m {dur} [0m` + dim `{rst}` + `{bang}`
        * `> 12h`:               temperature fg on `{dur}` over `[0, 72]`h (bold when `<=24h`, NO bg) + dim `{rst}` + `{bang}`
    """
    from statusline.templates import PROVIDER_GLYPHS, load_theme, theme_color, theme_threshold

    cache = refresh_due()
    fetched_at = cache.get("fetched_at")
    if not fetched_at:
        return {}
    now = time.time()
    elapsed = max(0.0, now - float(fetched_at))
    account = _local_account(provider)
    raw_items = cache.get("items") or []
    evaluated: list[dict[str, Any]] = []
    for it in raw_items:
        if not isinstance(it, dict) or it.get("provider") != provider:
            continue
        if account and (it.get("account") or "") != account:
            continue
        window_label = str(it.get("window_label") or "").strip().lower()
        if window_label not in WEEKLY_WINDOWS:
            continue
        if provider == "google" and it.get("bucket") != "gemini":
            continue
        if provider == "anthropic" and it.get("bucket") not in (None, "", "seven_day"):
            continue
        rem = it.get("remaining_pct")
        if rem is None:
            continue
        rem = float(rem)
        age = float(it.get("stale_seconds") or 0.0) + elapsed
        if age > FRESH_SECONDS:
            continue
        resets_at = it.get("resets_at")
        reset_ts = datetime.fromisoformat(resets_at).timestamp() if resets_at else None
        if reset_ts is not None and reset_ts <= now:
            continue
        time_left = (reset_ts - now) if reset_ts is not None else None
        hours_to_reset = (time_left / 3600.0) if (time_left is not None and time_left > 0.0) else None
        burn = float(it.get("burn_rate_pct_per_hr") or 0.0)
        usable = max(0.0, rem - FLOOR_PCT)
        at_floor = rem <= FLOOR_PCT

        runway_hrs: float | None = None
        if at_floor:
            runway_hrs = 0.0
        elif burn > 0.0:
            raw_hrs = (float(it["eta_floor_minutes"]) / 60.0) if it.get("eta_floor_minutes") is not None else (usable / burn)
            runway_hrs = max(0.0, raw_hrs - age / 3600.0)

        even_rate = (usable / hours_to_reset) if (hours_to_reset is not None and hours_to_reset > 0.0) else 0.0
        pace = (burn / even_rate) if (burn > 0.0 and even_rate > 0.0) else 0.0
        hits_floor = at_floor or (
            burn > 0.0
            and runway_hrs is not None
            and (hours_to_reset is None or runway_hrs < hours_to_reset)
        )
        shortfall_hrs = (
            max(0.0, hours_to_reset - runway_hrs)
            if (hours_to_reset is not None and runway_hrs is not None)
            else 0.0
        )
        evaluated.append({
            "window_label": window_label,
            "rem": rem,
            "hours_to_reset": hours_to_reset,
            "burn": burn,
            "at_floor": at_floor,
            "hits_floor": hits_floor,
            "runway_hrs": runway_hrs,
            "shortfall_hrs": shortfall_hrs,
            "pace": pace,
        })
    if not evaluated:
        return {}
    chosen = min(
        evaluated,
        key=lambda c: (0, c["runway_hrs"], c["rem"]) if c["hits_floor"] else (1, c["rem"], -(c["hours_to_reset"] or 0.0)),
    )
    window = chosen["window_label"]
    rem = chosen["rem"]
    pace = float(chosen["pace"])
    burn = float(chosen["burn"])
    hours_to_reset = chosen["hours_to_reset"]
    runway_hrs = chosen["runway_hrs"]
    shortfall_hrs = float(chosen["shortfall_hrs"])
    hits_floor = bool(chosen["hits_floor"])

    if not hits_floor:
        res = format_safe_weekly_limit(provider, rem)
        res["window_label"] = window
        res["pace"] = round(pace, 3)
        res["shortfall_hrs"] = 0.0
        return res

    theme = load_theme()
    default_glyph, default_ansi = PROVIDER_GLYPHS.get(provider, ("◎", "38;5;252"))
    prov_glyph = str((theme.get("provider_glyphs") or {}).get(provider) or default_glyph)
    prov_ansi = str((theme.get("colors") or {}).get(f"provider_{provider}") or default_ansi)

    r_hrs = float(runway_hrs or 0.0)
    dur = _fmt_dur_units(r_hrs, at_floor=chosen["at_floor"])
    rst = _fmt_reset_part(hours_to_reset)

    sf_warn = theme_threshold("shortfall_warn_hrs")
    sf_crit = theme_threshold("shortfall_crit_hrs")
    pace_warn = theme_threshold("pace_warn")
    pace_crit = theme_threshold("pace_crit")
    burn_warn = theme_threshold("burn_warn")
    burn_crit = theme_threshold("burn_crit")
    danger_h = theme_threshold("danger_runway_hrs")
    warn_h = theme_threshold("warn_runway_hrs")
    bold_h = theme_threshold("bold_runway_hrs")
    grad_max = theme_threshold("gradient_max_hrs")

    if shortfall_hrs < sf_warn:
        bang = ""
    elif shortfall_hrs >= sf_crit and (pace >= pace_crit or burn >= burn_crit or r_hrs <= warn_h):
        bang = "!!"
    elif shortfall_hrs >= sf_warn and (pace >= pace_warn or burn >= burn_warn):
        bang = "!"
    else:
        bang = ""

    rst_fmt = f"\x1b[{theme_color('limit_reset')}m{rst}\x1b[0m" if rst else ""
    if bang == "!!":
        bang_fmt = f"\x1b[{theme_color('limit_bang2')}m!!\x1b[0m"
    elif bang == "!":
        bang_fmt = f"\x1b[{theme_color('limit_bang1')}m!\x1b[0m"
    else:
        bang_fmt = ""

    if chosen["at_floor"] or r_hrs <= danger_h:
        ansi = theme_color("limit_danger_bg")
        dur_fmt = f"\x1b[{ansi}m {dur} \x1b[0m"
        urgency = "red"
    elif r_hrs <= warn_h:
        ansi = theme_color("limit_warn_bg")
        dur_fmt = f"\x1b[{ansi}m {dur} \x1b[0m"
        urgency = "orange"
    else:
        c = _temp_fg_color(r_hrs, grad_max)
        ansi = f"38;5;{c};1" if r_hrs <= bold_h else f"38;5;{c}"
        dur_fmt = f"\x1b[{ansi}m{dur}\x1b[0m"
        urgency = "orange" if c in (196, 202, 208, 214) else "dim"

    text = f"⏳ {dur}{rst}{bang}"
    formatted = f"⏳ {dur_fmt}{rst_fmt}{bang_fmt}"
    return {
        "text": text,
        "formatted": formatted,
        "ansi": ansi,
        "provider_glyph": prov_glyph,
        "provider_ansi": prov_ansi,
        "urgency": urgency,
        "window_label": window,
        "hits_floor": True,
        "pace": round(pace, 3),
        "shortfall_hrs": round(shortfall_hrs, 2),
        "remaining_pct": rem,
    }
# endregion
