"""Content-based detection of external data files (starting with bank statement CSV exports).

Single source of truth shared by `gppu.fs.handlers.CSVHandler`, `gppu.fs.gppufs`,
`FileIndexer`, `Dagster26/fs` (`d26.fs`), and `RAN/Systems/ld/external_catalog.py`.

Detection is content-first: CSV headers, bank summary preambles, delimiter/encoding
(including Cyrillic cp1251 `;`-delimited exports), headerless bank row shapes, date
values, and monetary amount columns drive classification rather than filenames alone.
A zero-I/O path-only matcher is provided separately for offline cloud placeholders and
remote M365 Graph metadata listings.
"""

from __future__ import annotations

import csv
import io
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..core import Flags, Span
from .identify import ARCHIVE_DIR_NAMES, IGNORED_DIR_NAMES_FOLD, WINDOWS_OFFLINE_ATTRS

MAX_INSPECT_BYTES: int = 16 * 1024 * 1024  # 16 MiB cap for CSV parsing in file indexing
MAX_HEADER_SCAN_ROWS: int = 25
SAMPLE_DATA_ROWS: int = 200
MIN_PLAUSIBLE_YEAR: int = 1990
MAX_FUTURE_DAYS: int = 35
CSV_SKIP_DIRS: frozenset[str] = frozenset(
    {
        *(IGNORED_DIR_NAMES_FOLD - {"cache", ".cache"}),
        "claude.not",
        "chunks",
        "sessions-samples",
    }
)
WALK_SKIP_DIRS: frozenset[str] = frozenset(
    {
        *IGNORED_DIR_NAMES_FOLD,
        "claude.not",
        "chunks",
        "sessions-samples",
    }
)

# Column-name sets (normalized: stripped, lowercase, collapsed whitespace/punctuation)
DATE_HEADER_EXACT: frozenset[str] = frozenset(
    {
        "date",
        "trans date",
        "trans. date",
        "transaction date",
        "txn date",
        "txn_date",
        "post date",
        "posting date",
        "posted date",
        "settlement date",
        "trade date",
        "value date",
        "booking date",
        "effective date",
        "setup date",
        "payment date",
        "statement date",
        "received date",
        "sent date",
        "datetime",
        "timestamp",
        "дата",
        "дата операции",
        "дата проводки",
        "дата списания",
        "дата платежа",
    }
)
AMOUNT_HEADER_EXACT: frozenset[str] = frozenset(
    {
        "amount",
        "transaction amount",
        "total line amount",
        "debit",
        "credit",
        "debit amount",
        "credit amount",
        "withdrawal",
        "deposit",
        "withdrawals",
        "deposits",
        "running bal.",
        "running bal",
        "running balance",
        "balance",
        "gross",
        "net",
        "total",
        "subtotal",
        "proceeds (usd)",
        "cost basis (usd)",
        "сумма",
        "сумма операции",
        "приход",
        "расход",
        "остаток",
    }
)
DESCRIPTION_HEADER_EXACT: frozenset[str] = frozenset(
    {
        "description",
        "description 1",
        "description 2",
        "merchant",
        "merchant name",
        "payee",
        "memo",
        "narrative",
        "details",
        "extended details",
        "appears on your statement as",
        "statement descriptor",
        "name",
        "to",
        "from",
        "counterparty",
        "beneficiary",
        "investment",
        "notes",
        "описание",
        "описание операции",
        "назначение платежа",
        "контрагент",
    }
)
STRONG_FINANCIAL_EXTRA_HEADERS: frozenset[str] = frozenset(
    {
        "running bal.",
        "running bal",
        "running balance",
        "balance",
        "post date",
        "posting date",
        "posted date",
        "settlement date",
        "trade date",
        "effective date",
        "statement descriptor",
        "appears on your statement as",
        "extended details",
        "card last 4",
        "last 4",
        "cardholder",
        "card nickname",
        "account #",
        "account number",
        "account registration",
        "merchant category",
        "debit",
        "credit",
        "withdrawal",
        "deposit",
        "check number",
        "check #",
        "reference",
        "reference number",
        "confirmation or transaction number",
        "currency",
        "transaction status",
        "transaction type",
        "payment type",
        "symbol/cusip #",
        "symbol/cusip",
        "statement_file",
        "statement_period_start",
        "txn_date",
        "номер счета",
        "тип счёта",
        "тип счета",
        "валюта",
        "референс проводки",
        "приход",
        "расход",
    }
)
# Non-financial telemetry / utility / time-tracking / health columns that block generic flagging
NEGATIVE_GUARD_HEADERS: frozenset[str] = frozenset(
    {
        "therms",
        "kwh",
        "billing period",
        "billed days",
        "date mailed",
        "bpm",
        "heart_rate",
        "heart rate",
        "hr",
        "steps",
        "sleep",
        "asleep",
        "inbed",
        "latitude",
        "longitude",
        "lat",
        "lon",
        "lng",
        "altitude",
        "elevation",
        "speed",
        "calories",
        "distance",
        "workout",
        "habit",
        "mood",
        "temperature",
        "humidity",
        "pressure",
        "sensor",
        "task",
        "task_id",
        "listname",
        "foldername",
        "duration",
        "time spent",
        "activity_name",
        "billable",
        "project",
        "client",
        "user_agent",
        "ip_address",
        "http_status",
        "episode",
        "track",
        "artist",
        "album",
    }
)

# Regex patterns for dates, amounts, accounts, currencies, and path hints
_AMEX_LEGACY_DATE_RE = re.compile(
    r"^(?P<m>\d{1,2})/(?P<d>\d{1,2})/(?P<y>\d{4})\s+(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\b",
    re.I,
)
_AMEX_MASKED_CARD_RE = re.compile(r"^X{4}-X{6}-(?P<last>\d{5})$", re.I)
_CITI_DATE_RE = re.compile(r"^(?P<d>\d{2})/(?P<m>\d{2})/(?P<y>\d{4})$")
_CITI_ACCT_RE = re.compile(r"^'?(?P<digits>\d{16,20})'?$")
_ISO_DATE_RE = re.compile(
    r"^(?P<y>(?:19|20)\d{2})-(?P<m>\d{2})-(?P<d>\d{2})"
    r"(?:[T ](?P<H>\d{2}):(?P<M>\d{2})(?::(?P<S>\d{2})(?:\.\d+)?)?"
    r"(?:\s*(?P<tz>Z|UTC|[+-]\d{2}:?\d{2}))?)?$",
    re.I,
)
_SLASH_DATE_RE = re.compile(
    r"^(?P<a>\d{1,2})/(?P<b>\d{1,2})/(?P<y>\d{2,4})(?:\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?)?$",
    re.I,
)
_DOT_DATE_RE = re.compile(r"^(?P<a>\d{1,2})\.(?P<b>\d{1,2})\.(?P<y>\d{2,4})$")
_DASH_SHORT_DATE_RE = re.compile(r"^(?P<a>\d{1,2})-(?P<b>\d{1,2})-(?P<y>\d{2,4})$")
_CITI_RAW_LINE_RE = re.compile(
    r'^"(?P<date>\d{2}/\d{2}/\d{4})","(?P<desc>.*)","(?P<amt>[+-]?\d[\d.,]*)","\'(?P<acct>\d{16,20})\'"\s*$'
)
_AMOUNT_RE = re.compile(
    r"^\s*(?P<neg1>-|\()?\s*(?P<sym>[$€£₽]|USD|RUB|RUR|EUR|GBP)?\s*"
    r"(?P<neg2>-)?\s*(?P<num>\d{1,3}(?:[,\s]\d{3})*(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"
    r"\s*(?P<sym2>USD|RUB|RUR|EUR|GBP)?\s*(?P<neg3>\))?\s*$",
    re.I,
)
_CURRENCY_CODE_RE = re.compile(r"\b(USD|RUB|RUR|EUR|GBP|CAD|CHF|JPY|USDC|USDT)\b")
_RU_ACCOUNT_RE = re.compile(r"\b(408\d{17}|407\d{17}|423\d{17})\b")
_LAST4_RE = re.compile(r"^'?(?:\*+|x+)?(?P<last>\d{4,5})$", re.I)
_LMA_ACCOUNT_RE = re.compile(r"\b([0-9A-Z]{3}-\d{5})\b")
_TRAILING_ACCT4_RE = re.compile(r"-\s*(?P<last>\d{4})\s*$")
_FINANCIAL_PATH_SEGMENTS: frozenset[str] = frozenset(
    {
        "finance",
        "bank",
        "banks",
        "banking",
        "statement",
        "statements",
        "transactions",
        "tax",
        "taxes",
        "accounting",
        "bookkeeping",
        "boa",
        "amex",
        "citi",
        "citibank",
        "alfabank",
        "alfa",
        "discover",
        "chase",
        "ml",
        "merrill",
        "rho",
        "suntrust",
        "coinbase",
        "paypal",
        "tulaco accounts",
    }
)
_PATH_BANK_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"boa.*(?:stmt|statement|checking|transactions|bill.?pay)", re.I), "bank_of_america", "bank_statement"),
    (re.compile(r"amex|amexpress", re.I), "amex", "credit_card"),
    (re.compile(r"^dfs-search-", re.I), "discover", "credit_card"),
    (re.compile(r"^acct_\d+_\d{2}_\d{2}_\d{4}", re.I), "citi", "bank_statement"),
    (re.compile(r"^rub\s+cc\s+\d+", re.I), "citi", "credit_card"),
    (re.compile(r"^lma\s+(?:pending|settled).*activity", re.I), "merrill_lynch", "brokerage"),
    (re.compile(r"\blma\.csv$", re.I), "merrill_lynch", "brokerage"),
    (re.compile(r"^chase\d*_?activity", re.I), "chase", "credit_card"),
    (re.compile(r"\brho\b.*transaction", re.I), "rho", "credit_card"),
    (re.compile(r"alfabank|alfa.?bank|выписка|movementlist", re.I), "alfabank", "bank_statement"),
    (re.compile(r"coinbase.*transaction", re.I), "coinbase", "crypto"),
    (re.compile(r"paypal.*(?:transaction|gains|statement|activity)", re.I), "paypal", "payment_processor"),
    (re.compile(r"(?:bank|credit.?card|checking|savings).*(?:stmt|statement|transactions|activity)", re.I), "", "bank_statement"),
)
_PATH_INSTITUTION_HINTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:boa|bank\s*of\s*america)\b", re.I), "bank_of_america"),
    (re.compile(r"\b(?:amex|american\s*express|amexpress)\b", re.I), "amex"),
    (re.compile(r"\b(?:citi|citibank)\b", re.I), "citi"),
    (re.compile(r"\b(?:alfabank|alfa\s*bank)\b", re.I), "alfabank"),
    (re.compile(r"\bdiscover\b", re.I), "discover"),
    (re.compile(r"\b(?:merrill|merrill\s*lynch|ml)\b", re.I), "merrill_lynch"),
    (re.compile(r"\bchase\b", re.I), "chase"),
    (re.compile(r"\brho\b", re.I), "rho"),
    (re.compile(r"\bsuntrust\b", re.I), "suntrust"),
    (re.compile(r"\bpaypal\b", re.I), "paypal"),
    (re.compile(r"\bcoinbase\b", re.I), "coinbase"),
)
_PLACEHOLDER_DATES: frozenset[tuple[int, int, int]] = frozenset({(1970, 1, 1), (1980, 1, 1)})


@dataclass(frozen=True)
class ExternalDataCandidate:
    """Structured classification of a file flagged as potential external data."""

    kind: str  # e.g. 'bank_statement'
    subtype: str  # 'bank_statement' | 'credit_card' | 'bill_pay' | 'brokerage' | 'crypto' | 'payment_processor' | 'derived_ledger'
    name: str
    institution: str | None = None
    confidence: str = "high"  # 'high' | 'medium'
    identification_mode: str = "parsed"  # 'parsed' | 'path_only'
    signals: tuple[str, ...] = ()
    columns: tuple[str, ...] = ()
    row_count: int | None = None
    header_row: int | None = None
    delimiter: str | None = None
    encoding: str | None = None
    account_hint: str | None = None
    currency: str | None = None
    span_start: datetime | None = None
    span_end: datetime | None = None
    in_archive: bool = False
    flags: Flags = Flags.NONE
    file_size: int | None = None

    @property
    def span(self) -> Span | None:
        if self.span_start is not None and self.span_end is not None:
            return Span(self.span_start, max(self.span_start, self.span_end))
        if self.span_start is not None:
            return Span(ts=self.span_start)
        return None

    def to_dict(self) -> dict[str, Any]:
        """Compact metadata block attached to handler `record.data['external_data']`."""
        payload: dict[str, Any] = {
            "candidate": True,
            "kind": self.kind,
            "subtype": self.subtype,
            "confidence": self.confidence,
            "identification_mode": self.identification_mode,
            "signals": list(self.signals),
        }
        if self.institution:
            payload["institution"] = self.institution
        if self.columns:
            payload["columns"] = list(self.columns)
        if self.row_count is not None:
            payload["row_count"] = self.row_count
        if self.header_row is not None:
            payload["header_row"] = self.header_row
        if self.delimiter:
            payload["delimiter"] = self.delimiter
        if self.encoding:
            payload["encoding"] = self.encoding
        if self.account_hint:
            payload["account_hint"] = self.account_hint
        if self.currency:
            payload["currency"] = self.currency
        if self.span_start is not None:
            payload["span_start"] = self.span_start.astimezone(UTC).isoformat()
        if self.span_end is not None:
            payload["span_end"] = self.span_end.astimezone(UTC).isoformat()
        return payload

    def to_fs_data(self) -> dict[str, Any]:
        """Operational payload for LD 0.4.1 `fs.files.data`."""
        payload: dict[str, Any] = {
            "is_folder": False,
            "is_external_data_candidate": True,
            "external_data_kind": self.kind,
            "subtype": self.subtype,
            "confidence": self.confidence,
            "identification_mode": self.identification_mode,
            "in_archive": self.in_archive,
            "signals": list(self.signals),
            "external_data": self.to_dict(),
        }
        if self.institution:
            payload["institution"] = self.institution
        if self.columns:
            payload["columns"] = list(self.columns)
        if self.row_count is not None:
            payload["row_count"] = self.row_count
        if self.account_hint:
            payload["account_hint"] = self.account_hint
        if self.currency:
            payload["currency"] = self.currency
        if self.delimiter:
            payload["delimiter"] = self.delimiter
        if self.encoding:
            payload["encoding"] = self.encoding
        if self.file_size is not None:
            payload["size"] = self.file_size
        return payload


@dataclass(frozen=True)
class ScannedExternalDataFile:
    """One local file flagged as potential external data during a directory walk."""

    path: Path
    rel_path: str
    parent_rel_path: str | None
    candidate: ExternalDataCandidate
    size: int = 0
    created_at: datetime | None = None
    modified_at: datetime | None = None
    span: Span | None = None
    is_offline: bool = False


def _norm_header(cell: str) -> str:
    cleaned = " ".join(cell.strip().strip('"').strip("'").split()).casefold()
    # Collapse spaces around slashes (e.g. "Symbol/  CUSIP  " -> "symbol/cusip")
    return re.sub(r"\s*/\s*", "/", cleaned)


def _clean_col_name(cell: str) -> str:
    return " ".join(cell.strip().strip('"').split())


def _mask_account(raw: str) -> str | None:
    text = raw.strip().strip("'").strip('"')
    if not text or text in ("--", "-"):
        return None
    if _AMEX_MASKED_CARD_RE.fullmatch(text):
        return text.upper()
    if m := _LMA_ACCOUNT_RE.search(text):
        return m.group(1)
    digits_only = re.sub(r"\D", "", text)
    if len(digits_only) >= 12:
        return f"****{digits_only[-4:]}"
    if m := _LAST4_RE.fullmatch(text):
        return f"****{m.group('last')}"
    if m := _TRAILING_ACCT4_RE.search(text):
        return f"****{m.group('last')}"
    return None


def _valid_tx_date(dt: datetime | None, now: datetime | None = None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    if (dt.year, dt.month, dt.day) in _PLACEHOLDER_DATES:
        return None
    if dt.year < MIN_PLAUSIBLE_YEAR:
        return None
    ref = now or datetime.now(UTC)
    if dt > ref + timedelta(days=MAX_FUTURE_DAYS):
        return None
    return dt


def _expand_year(y_raw: str) -> int:
    y = int(y_raw)
    if len(y_raw) == 2:
        return 2000 + y if y <= 79 else 1900 + y
    return y


def _parse_date_value(value: str, *, order: str = "mdy", now: datetime | None = None) -> datetime | None:
    s = value.strip().strip('"')
    if not s or len(s) < 6 or len(s) > 40:
        return None
    if m := _ISO_DATE_RE.fullmatch(s):
        try:
            hh = int(m.group("H") or 0)
            mm = int(m.group("M") or 0)
            ss = int(m.group("S") or 0)
            tz_str = m.group("tz")
            if tz_str and tz_str.upper() not in ("Z", "UTC"):
                # Parse +HHMM or +HH:MM
                tclean = tz_str if ":" in tz_str else f"{tz_str[:3]}:{tz_str[3:]}"
                iso = f"{m.group('y')}-{m.group('m')}-{m.group('d')}T{hh:02d}:{mm:02d}:{ss:02d}{tclean}"
                dt = datetime.fromisoformat(iso)
            else:
                dt = datetime(int(m.group("y")), int(m.group("m")), int(m.group("d")), hh, mm, ss, tzinfo=UTC)
            return _valid_tx_date(dt, now)
        except ValueError:
            return None

    if m := _AMEX_LEGACY_DATE_RE.match(s):
        try:
            dt = datetime(int(m.group("y")), int(m.group("m")), int(m.group("d")), tzinfo=UTC)
            return _valid_tx_date(dt, now)
        except ValueError:
            return None

    if m := _SLASH_DATE_RE.fullmatch(s):
        a, b, y = int(m.group("a")), int(m.group("b")), _expand_year(m.group("y"))
        month, day = (b, a) if order == "dmy" else (a, b)
        if month > 12 and day <= 12:
            month, day = day, month
        try:
            return _valid_tx_date(datetime(y, month, day, tzinfo=UTC), now)
        except ValueError:
            return None

    if m := _DOT_DATE_RE.fullmatch(s):
        a, b, y = int(m.group("a")), int(m.group("b")), _expand_year(m.group("y"))
        month, day = (a, b) if order == "mdy" else (b, a)
        if month > 12 and day <= 12:
            month, day = day, month
        try:
            return _valid_tx_date(datetime(y, month, day, tzinfo=UTC), now)
        except ValueError:
            return None

    if m := _DASH_SHORT_DATE_RE.fullmatch(s):
        a, b, y = int(m.group("a")), int(m.group("b")), _expand_year(m.group("y"))
        month, day = (b, a) if order == "dmy" else (a, b)
        if month > 12 and day <= 12:
            month, day = day, month
        try:
            return _valid_tx_date(datetime(y, month, day, tzinfo=UTC), now)
        except ValueError:
            return None

    return None


def _infer_date_order(values: Sequence[str], *, default: str) -> str:
    """Disambiguate MDY vs DMY across a column of date strings before parsing."""
    a_gt_12 = 0
    b_gt_12 = 0
    for raw in values[:SAMPLE_DATA_ROWS]:
        s = raw.strip().strip('"')
        m = _SLASH_DATE_RE.fullmatch(s) or _DOT_DATE_RE.fullmatch(s) or _DASH_SHORT_DATE_RE.fullmatch(s)
        if not m:
            continue
        a, b = int(m.group("a")), int(m.group("b"))
        if a > 12 and b <= 12:
            a_gt_12 += 1
        elif b > 12 and a <= 12:
            b_gt_12 += 1
    if a_gt_12 > b_gt_12:
        return "dmy"
    if b_gt_12 > a_gt_12:
        return "mdy"
    return default


def _is_amount_value(value: str) -> bool:
    s = value.strip().strip('"')
    if not s or s in ("--", "-", "N/A", "n/a"):
        return False
    return bool(_AMOUNT_RE.fullmatch(s))


def _decode_csv_bytes(raw: bytes) -> tuple[str, str] | None:
    if not raw or b"\x00" in raw[:4096]:
        return None
    try:
        return raw.decode("utf-8-sig"), "utf-8-sig"
    except UnicodeDecodeError:
        pass
    # Declared Cyrillic legacy bank export encodings (Windows-1251 and DOS CP866)
    best: tuple[int, str, str] | None = None
    for enc in ("cp1251", "cp866"):
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        head = text[:2048].casefold()
        score = sum(
            1
            for kw in ("счет", "счёт", "дата", "операц", "приход", "расход", "валют", "баланс", "сумма", "описание")
            if kw in head
        )
        if best is None or score > best[0]:
            best = (score, text, enc)
    return (best[1], best[2]) if best is not None else None


def _detect_delimiter(text: str) -> str:
    lines = [line for line in text.splitlines()[:30] if line.strip()]
    if not lines:
        return ","
    scores = {delim: 0 for delim in (",", ";", "\t")}
    for line in lines[:15]:
        # Ignore separators inside double-quoted sections
        in_quote = False
        for ch in line:
            if ch == '"':
                in_quote = not in_quote
            elif not in_quote and ch in scores:
                scores[ch] += 1
    if scores[";"] > scores[","] and scores[";"] >= 3:
        return ";"
    if scores["\t"] > max(scores[","], scores[";"]) and scores["\t"] >= 3:
        return "\t"
    return ","


def _read_csv_rows(text: str, delimiter: str) -> list[list[str]]:
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    rows: list[list[str]] = []
    for row in reader:
        rows.append(row)
    return rows


def _trim_trailing_empty(row: Sequence[str]) -> list[str]:
    out = list(row)
    while out and not out[-1].strip():
        out.pop()
    return out


def _institution_from_parts(parts: Sequence[str]) -> str | None:
    joined = " ".join(parts)
    for pattern, slug in _PATH_INSTITUTION_HINTS:
        if pattern.search(joined):
            return slug
    return None


def _has_financial_path(parts: Sequence[str]) -> bool:
    for seg in parts:
        low = seg.strip().casefold()
        if low in _FINANCIAL_PATH_SEGMENTS:
            return True
    return False


def _detect_currency(rows: Sequence[Sequence[str]], header: Sequence[str], *, encoding: str) -> str | None:
    norm_h = [_norm_header(c) for c in header]
    # 1. Explicit currency column
    for idx, col in enumerate(norm_h):
        if col in ("currency", "price currency", "валюта"):
            for row in rows[:30]:
                if idx < len(row):
                    val = row[idx].strip().upper()
                    if val in ("RUR", "Р.", "РУБ", "РУБ."):
                        return "RUB"
                    if val in ("USD", "RUB", "EUR", "GBP", "CAD", "CHF", "JPY"):
                        return val
    # 2. Header unit suffix (e.g. "Proceeds (USD)")
    for col in header:
        if m := _CURRENCY_CODE_RE.search(col):
            code = m.group(1).upper()
            return "RUB" if code == "RUR" else code
    # 3. Sample cell symbols / codes
    dollar_hits = 0
    euro_hits = 0
    rub_hits = 0
    for row in rows[:30]:
        for cell in row:
            if "$" in cell:
                dollar_hits += 1
            elif "€" in cell:
                euro_hits += 1
            elif "₽" in cell or " RUB" in cell or " RUR" in cell:
                rub_hits += 1
    if dollar_hits >= 2:
        return "USD"
    if rub_hits >= 2 or encoding in ("cp1251", "cp866"):
        return "RUB"
    if euro_hits >= 2:
        return "EUR"
    return None


def _detect_account_hint(
    rows: Sequence[Sequence[str]],
    header: Sequence[str],
    preamble_lines: Sequence[str],
) -> str | None:
    norm_h = [_norm_header(c) for c in header]
    acct_cols = [
        i
        for i, col in enumerate(norm_h)
        if col
        in (
            "account #",
            "account number",
            "номер счета",
            "card last 4",
            "last 4",
            "sender account number",
            "from",
            "account",
        )
    ]
    for idx in acct_cols:
        for row in rows[:25]:
            if idx < len(row):
                if hint := _mask_account(row[idx]):
                    return hint
    # Check preamble for "Selected account(s):LMA 7HR-14512" or similar
    for line in preamble_lines:
        if m := _LMA_ACCOUNT_RE.search(line):
            return m.group(1)
        if m := _RU_ACCOUNT_RE.search(line):
            return f"****{m.group(1)[-4:]}"
    return None


def _extract_span_and_count(
    data_rows: Sequence[Sequence[str]],
    date_indices: Sequence[int],
    amount_indices: Sequence[int],
    *,
    default_order: str,
    now: datetime | None = None,
) -> tuple[int, datetime | None, datetime | None, int, int]:
    """Compute transaction row count, date span, valid date count, and valid amount count."""
    sample_dates: list[str] = []
    for row in data_rows[:SAMPLE_DATA_ROWS]:
        for idx in date_indices:
            if idx < len(row) and row[idx].strip():
                sample_dates.append(row[idx])
                break
    order = _infer_date_order(sample_dates, default=default_order)

    tx_rows = 0
    valid_dates = 0
    valid_amounts = 0
    min_dt: datetime | None = None
    max_dt: datetime | None = None

    for row in data_rows:
        trimmed = _trim_trailing_empty(row)
        if not trimmed or not any(c.strip() for c in trimmed):
            continue
        row_dt: datetime | None = None
        for idx in date_indices:
            if idx < len(row):
                if parsed := _parse_date_value(row[idx], order=order, now=now):
                    row_dt = parsed
                    break
        row_has_amt = any(idx < len(row) and _is_amount_value(row[idx]) for idx in amount_indices)
        if row_dt is not None:
            valid_dates += 1
            if min_dt is None or row_dt < min_dt:
                min_dt = row_dt
            if max_dt is None or row_dt > max_dt:
                max_dt = row_dt
        if row_has_amt:
            valid_amounts += 1
        if row_dt is not None or row_has_amt:
            tx_rows += 1

    return tx_rows, min_dt, max_dt, valid_dates, valid_amounts


def _match_headerless_citi_ru(
    rows: Sequence[Sequence[str]],
    text: str,
    *,
    name: str,
    delimiter: str,
    encoding: str,
    in_archive: bool,
    flags: Flags,
    file_size: int | None,
    now: datetime | None,
) -> ExternalDataCandidate | None:
    """Citibank Russia headerless 4-column CSV: "DD/MM/YYYY","desc","amount","'acct_digits'"."""
    non_empty = [_trim_trailing_empty(r) for r in rows if any(c.strip() for c in r)]
    if not non_empty:
        return None
    sample = non_empty[:30]
    matched = 0
    acct_digits: str | None = None
    for row in sample:
        if len(row) != 4:
            continue
        if (
            _CITI_DATE_RE.fullmatch(row[0].strip())
            and row[1].strip()
            and _is_amount_value(row[2])
            and (m_acct := _CITI_ACCT_RE.fullmatch(row[3].strip()))
        ):
            matched += 1
            if acct_digits is None:
                acct_digits = m_acct.group("digits")
    # Citibank Russia occasionally emits unescaped quotes inside descriptions (e.g. АО "ТИНЬКОФФ БАНК");
    # fall back to anchored line parsing when standard csv.reader merges/splits those rows.
    parsed_rows: Sequence[Sequence[str]] = non_empty
    if matched == 0 or (matched / len(sample)) < 0.6:
        raw_lines = [ln for ln in text.splitlines() if ln.strip()]
        regex_rows: list[list[str]] = []
        for ln in raw_lines:
            if m_ln := _CITI_RAW_LINE_RE.match(ln):
                regex_rows.append([m_ln.group("date"), m_ln.group("desc"), m_ln.group("amt"), m_ln.group("acct")])
                if acct_digits is None:
                    acct_digits = m_ln.group("acct")
        if not regex_rows or (len(regex_rows) / len(raw_lines)) < 0.6:
            return None
        parsed_rows = regex_rows

    tx_rows, span_start, span_end, _, _ = _extract_span_and_count(
        parsed_rows, [0], [2], default_order="dmy", now=now
    )
    if tx_rows == 0:
        return None

    is_card = bool(acct_digits and len(acct_digits) == 16)
    subtype = "credit_card" if is_card else "bank_statement"
    # Russian 20-digit account codes 6-8 encode currency: 810=RUB, 840=USD, 978=EUR
    currency: str | None = None
    if acct_digits and len(acct_digits) == 20:
        cur_code = acct_digits[5:8]
        currency = {"810": "RUB", "840": "USD", "978": "EUR"}.get(cur_code)
    if currency is None:
        # Check descriptions for currency clues; RUB Citibank CC defaults to RUB
        desc_blob = " ".join(r[1] for r in parsed_rows[:15] if len(r) > 1)
        if "RUB" in desc_blob or any("\u0400" <= ch <= "\u04ff" for ch in desc_blob):
            currency = "RUB"
        elif "USD" in desc_blob:
            currency = "USD"

    return ExternalDataCandidate(
        kind="bank_statement",
        subtype=subtype,
        name=name,
        institution="citi",
        confidence="high",
        identification_mode="parsed",
        signals=("headerless:citi_ru_4col", f"dates:{default_span_tag(span_start, span_end)}"),
        columns=("date", "description", "amount", "account"),
        row_count=tx_rows,
        header_row=None,
        delimiter=delimiter,
        encoding=encoding,
        account_hint=f"****{acct_digits[-4:]}" if acct_digits else None,
        currency=currency,
        span_start=span_start,
        span_end=span_end,
        in_archive=in_archive,
        flags=flags,
        file_size=file_size,
    )


def _match_headerless_amex_legacy(
    rows: Sequence[Sequence[str]],
    *,
    name: str,
    delimiter: str,
    encoding: str,
    in_archive: bool,
    flags: Flags,
    file_size: int | None,
    now: datetime | None,
) -> ExternalDataCandidate | None:
    """Legacy AmEx headerless CSV: MM/DD/YYYY  Day,,DESC,CARDHOLDER,XXXX-XXXXXX-NNNNN,,CAT,,AMT."""
    non_empty = [_trim_trailing_empty(r) for r in rows if any(c.strip() for c in r)]
    if not non_empty:
        return None
    sample = non_empty[:25]
    matched = 0
    card_hint: str | None = None
    amt_col: int | None = None
    for row in sample:
        if len(row) < 6:
            continue
        if not _AMEX_LEGACY_DATE_RE.match(row[0].strip()):
            continue
        found_card = next((c.strip() for c in row[1:] if _AMEX_MASKED_CARD_RE.fullmatch(c.strip())), None)
        if not found_card:
            continue
        # Find numeric amount column (typically last column)
        found_amt_idx = next(
            (i for i in range(len(row) - 1, 0, -1) if _is_amount_value(row[i])),
            None,
        )
        if found_amt_idx is not None:
            matched += 1
            if card_hint is None:
                card_hint = found_card.upper()
            if amt_col is None:
                amt_col = found_amt_idx
    if matched == 0 or (matched / len(sample)) < 0.6 or amt_col is None:
        return None

    tx_rows, span_start, span_end, _, _ = _extract_span_and_count(
        non_empty, [0], [amt_col], default_order="mdy", now=now
    )
    if tx_rows == 0:
        return None

    max_cols = max(len(r) for r in sample)
    canonical_cols = (
        "date",
        "reference",
        "description",
        "cardholder",
        "account",
        "col_5",
        "category",
        "col_7",
        "amount",
    )[:max_cols]

    return ExternalDataCandidate(
        kind="bank_statement",
        subtype="credit_card",
        name=name,
        institution="amex",
        confidence="high",
        identification_mode="parsed",
        signals=("headerless:amex_legacy", f"dates:{default_span_tag(span_start, span_end)}"),
        columns=canonical_cols,
        row_count=tx_rows,
        header_row=None,
        delimiter=delimiter,
        encoding=encoding,
        account_hint=card_hint,
        currency="USD",
        span_start=span_start,
        span_end=span_end,
        in_archive=in_archive,
        flags=flags,
        file_size=file_size,
    )


def default_span_tag(start: datetime | None, end: datetime | None) -> str:
    if start is None:
        return "none"
    hi = end or start
    return f"{start.date().isoformat()}..{hi.date().isoformat()}"


def _match_known_header(
    header_norm: Sequence[str],
    header_raw: Sequence[str],
    preamble_text: str,
    rel_parts: Sequence[str],
) -> tuple[str | None, str, str, list[str], str] | None:
    """Match institution-specific or strong financial header signatures.

    Returns `(institution, subtype, confidence, signals, default_date_order)` or `None`.
    """
    hset = set(header_norm)

    # 1. AlfaBank Russia (cp1251 semicolon Cyrillic)
    if (
        {"дата операции", "описание операции"} <= hset
        and ({"приход", "расход"} & hset)
        and ({"номер счета", "тип счёта", "тип счета", "валюта"} & hset)
    ):
        return (
            "alfabank",
            "bank_statement",
            "high",
            ["header:alfabank_ru"],
            "dmy",
        )

    # 2. Bank of America Checking / Stmt (often preceded by 6-line summary preamble)
    if {"date", "description", "amount"} <= hset and (
        "running bal." in hset or "running bal" in hset or "beginning balance as of" in preamble_text.casefold()
    ):
        sigs = ["header:boa_checking"]
        if "beginning balance as of" in preamble_text.casefold():
            sigs.append("preamble:boa_summary")
        return ("bank_of_america", "bank_statement", "high", sigs, "mdy")

    # 3. Bank of America Bill Pay history
    if {"payment type", "from", "to", "amount"} <= hset and (
        "effective date" in hset or "confirmation or transaction number" in hset
    ):
        return ("bank_of_america", "bill_pay", "high", ["header:boa_bill_pay"], "mdy")

    # 4. American Express (Modern headered activity export)
    if {"date", "description", "amount"} <= hset and (
        "extended details" in hset or "appears on your statement as" in hset
    ):
        return ("amex", "credit_card", "high", ["header:amex_activity"], "mdy")

    # 5. Discover Card
    if {"trans. date", "post date", "description", "amount"} <= hset:
        return ("discover", "credit_card", "high", ["header:discover_card"], "mdy")

    # 6. Chase (Credit card or Checking)
    if {"transaction date", "post date", "description", "category", "type", "amount"} <= hset:
        return ("chase", "credit_card", "high", ["header:chase_card"], "mdy")
    if {"details", "posting date", "description", "amount", "type", "balance"} <= hset:
        return ("chase", "bank_statement", "high", ["header:chase_checking"], "mdy")

    # 7. Merrill Lynch (LMA modern & legacy, plus Investment Transactions)
    if {"trade date", "settlement date"} <= hset and (
        "symbol/cusip #" in hset or "symbol/cusip" in hset or "pending/settled" in hset or "account #" in hset
    ):
        sigs = ["header:merrill_lma"]
        if "selected account" in preamble_text.casefold():
            sigs.append("preamble:merrill_account")
        return ("merrill_lynch", "brokerage", "high", sigs, "mdy")
    if {"date", "investment", "activity", "quantity", "price"} <= hset and ("total" in hset or "commission" in hset):
        return ("merrill_lynch", "brokerage", "high", ["header:investment_transactions"], "mdy")

    # 8. Rho Corporate Card / Business Banking
    if {"amount", "total line amount"} <= hset and (
        {"card last 4", "last 4", "statement descriptor", "merchant name"} & hset
    ):
        return ("rho", "credit_card", "high", ["header:rho_transactions"], "mdy")
    if {"id", "date", "description", "amount", "settlement date", "balance"} <= hset and (
        {"sender account name", "sender account number", "creation date"} & hset
    ):
        return ("rho", "bank_statement", "high", ["header:rho_checking"], "mdy")

    # 9. Coinbase Transaction & Tax Reports (classic, modern, and cost-basis tax reports)
    if "timestamp" in hset and (
        {"transaction type", "asset", "quantity transacted"} <= hset
        or ({"balance", "amount", "currency"} <= hset and "transactions" in preamble_text.casefold())
    ):
        return ("coinbase", "crypto", "high", ["header:coinbase_transactions"], "mdy")
    if {"received transaction id", "received date", "cost basis (usd)"} <= hset or (
        {"sent transaction id", "sent date"} <= hset and "cost basis" in preamble_text.casefold()
    ):
        return ("coinbase", "crypto", "high", ["header:coinbase_tax_report"], "mdy")

    # 10. PayPal (Tax transaction statement, Gains & losses, or standard PayPal Activity)
    if {"datetime", "transaction type"} <= hset and any("asset in" in h or "asset out" in h for h in header_norm):
        return ("paypal", "payment_processor", "high", ["header:paypal_tax_statement"], "mdy")
    if {"property quantity", "property symbol", "date acquired", "date sold or disposed"} <= hset:
        return ("paypal", "payment_processor", "high", ["header:paypal_gains_losses"], "mdy")
    if {"date", "time", "name", "type", "status", "currency", "gross", "net"} <= hset:
        return ("paypal", "payment_processor", "high", ["header:paypal_activity"], "mdy")

    # 11. Derived / Parsed Bank Statement Ledgers (e.g. extracted from PDF statements)
    if ({"statement_file", "statement_period_start"} & hset) and ({"txn_date", "date"} & hset) and (
        {"amount", "debit", "credit", "running_balance", "balance"} & hset
    ):
        inst = _institution_from_parts(rel_parts)
        return (inst, "derived_ledger", "high", ["header:derived_statement_ledger"], "mdy")

    return None


def _find_header_candidate(
    rows: Sequence[Sequence[str]],
    rel_parts: Sequence[str],
) -> tuple[int, list[str], list[str], tuple[str | None, str, str, list[str], str] | None] | None:
    """Scan the first MAX_HEADER_SCAN_ROWS rows to locate the true tabular header row.

    First searches for known institution header fingerprints (surviving multi-line preambles
    like BoA summary blocks, Merrill Lynch headers, Coinbase/PayPal preambles), then falls
    back to generic bank-statement header matching (`date` + `amount` + `description`).
    """
    scan_limit = min(len(rows), MAX_HEADER_SCAN_ROWS)

    # Pass 1: Known institution header signatures (highest precision, skips any preamble)
    for idx in range(scan_limit):
        raw_row = _trim_trailing_empty(rows[idx])
        if len(raw_row) < 3:
            continue
        norm = [_norm_header(c) for c in raw_row]
        preamble_text = "\n".join(",".join(r) for r in rows[:idx])
        known = _match_known_header(norm, raw_row, preamble_text, rel_parts)
        if known is not None:
            return idx, [_clean_col_name(c) for c in raw_row], norm, known

    # Pass 2: Generic bank statement header (Date + Amount/Balance + Description/Payee)
    for idx in range(scan_limit):
        raw_row = _trim_trailing_empty(rows[idx])
        if len(raw_row) < 3:
            continue
        norm = [_norm_header(c) for c in raw_row]
        hset = set(norm)
        # Reject telemetry/utility/task tables
        if hset & NEGATIVE_GUARD_HEADERS:
            continue
        has_date = bool(hset & DATE_HEADER_EXACT)
        has_amount = bool(hset & AMOUNT_HEADER_EXACT)
        has_desc = bool(hset & DESCRIPTION_HEADER_EXACT)
        if has_date and has_amount and has_desc:
            return idx, [_clean_col_name(c) for c in raw_row], norm, None

    return None


def identify_csv_external_data(
    path: str | Path,
    *,
    rel_parts: Sequence[str] = (),
    now: datetime | None = None,
) -> ExternalDataCandidate | None:
    """Inspect a local CSV file's contents and flag it if it looks like external financial data.

    Returns an `ExternalDataCandidate` with institution, subtype, columns, row count,
    account hint, currency, signals, and transaction date span, or `None` for non-matching CSVs.
    """
    fp = Path(path)
    if fp.suffix.casefold() != ".csv":
        return None
    try:
        st = fp.stat(follow_symlinks=False)
    except OSError:
        return None
    if st.st_size <= 0 or st.st_size > MAX_INSPECT_BYTES:
        return None

    try:
        raw_bytes = fp.read_bytes()
    except OSError:
        return None

    decoded = _decode_csv_bytes(raw_bytes)
    if decoded is None:
        return None
    text, encoding = decoded
    delimiter = _detect_delimiter(text)
    rows = _read_csv_rows(text, delimiter)
    if not rows:
        return None

    parts = tuple(rel_parts) if rel_parts else fp.absolute().parts
    in_archive = any(p.casefold() in ARCHIVE_DIR_NAMES for p in parts[:-1])
    flags = Flags.RO if in_archive else Flags.NONE
    file_size = int(st.st_size)

    # 1. Check headerless bank export formats first (Citi Russia, Legacy AmEx)
    if citi := _match_headerless_citi_ru(
        rows,
        text,
        name=fp.name,
        delimiter=delimiter,
        encoding=encoding,
        in_archive=in_archive,
        flags=flags,
        file_size=file_size,
        now=now,
    ):
        return citi
    if amex_legacy := _match_headerless_amex_legacy(
        rows,
        name=fp.name,
        delimiter=delimiter,
        encoding=encoding,
        in_archive=in_archive,
        flags=flags,
        file_size=file_size,
        now=now,
    ):
        return amex_legacy

    # 2. Locate true tabular header (skipping bank summary / disclaimer preambles)
    found = _find_header_candidate(rows, parts)
    if found is None:
        return None
    header_idx, clean_cols, norm_cols, known = found
    data_rows = rows[header_idx + 1 :]
    preamble_lines = [",".join(r) for r in rows[:header_idx] if any(c.strip() for c in r)]

    # Identify date and amount column indices (note: Merrill LMA sometimes leaves "Amount" header blank
    # or shifted after trailing columns, so include last column when known is merrill_lynch)
    date_indices = [i for i, c in enumerate(norm_cols) if c in DATE_HEADER_EXACT or c in ("date acquired", "date sold or disposed")]
    amount_indices = [
        i
        for i, c in enumerate(norm_cols)
        if c in AMOUNT_HEADER_EXACT or "amount" in c or "proceeds" in c or "total" in c or "quantity" in c
    ]
    if not date_indices:
        return None

    if known is not None:
        institution, subtype, confidence, signals, default_order = known
        # Merrill Lynch LMA exports have 13 columns with Amount in col 12 even when truncated in preview
        if institution == "merrill_lynch" and not amount_indices and data_rows:
            amount_indices = [max(len(clean_cols) - 1, 0)]
        # Notice AlfaBank .eng.csv uses MM-DD-YY while standard AlfaBank uses DD.MM.YY;
        # _infer_date_order disambiguates automatically, and hyphenated short dates default to MDY.
        if institution == "alfabank" and any(
            _DASH_SHORT_DATE_RE.fullmatch(row[date_indices[0]].strip())
            for row in data_rows[:20]
            if date_indices[0] < len(row)
        ):
            default_order = "mdy"
        tx_rows, span_start, span_end, valid_dates, valid_amounts = _extract_span_and_count(
            data_rows,
            date_indices,
            amount_indices,
            default_order=default_order,
            now=now,
        )
        # If an institution header has zero data rows (empty monthly statement), still flag with medium confidence
        if tx_rows == 0:
            confidence = "medium"
            signals.append("rows:empty_statement")
        else:
            signals.append(f"dates:{default_span_tag(span_start, span_end)}")
        if delimiter != ",":
            signals.append(f"delimiter:{delimiter}")
        if encoding != "utf-8-sig":
            signals.append(f"encoding:{encoding}")
        if header_idx > 0:
            signals.append(f"header_row:{header_idx}")

        return ExternalDataCandidate(
            kind="bank_statement",
            subtype=subtype,
            name=fp.name,
            institution=institution,
            confidence=confidence,
            identification_mode="parsed",
            signals=tuple(dict.fromkeys(signals)),
            columns=tuple(c for c in clean_cols if c),
            row_count=tx_rows,
            header_row=header_idx,
            delimiter=delimiter,
            encoding=encoding,
            account_hint=_detect_account_hint(data_rows, clean_cols, preamble_lines),
            currency=_detect_currency(data_rows, clean_cols, encoding=encoding),
            span_start=span_start,
            span_end=span_end,
            in_archive=in_archive,
            flags=flags,
            file_size=file_size,
        )

    # 3. Generic bank statement CSV: require verified dates AND verified monetary amounts in rows
    if not amount_indices:
        return None
    default_order = "dmy" if (delimiter == ";" or encoding in ("cp1251", "cp866")) else "mdy"
    tx_rows, span_start, span_end, valid_dates, valid_amounts = _extract_span_and_count(
        data_rows,
        date_indices,
        amount_indices,
        default_order=default_order,
        now=now,
    )
    if valid_dates == 0 or valid_amounts == 0:
        return None

    hset = set(norm_cols)
    extra_hits = sorted(hset & STRONG_FINANCIAL_EXTRA_HEADERS)
    currency = _detect_currency(data_rows, clean_cols, encoding=encoding)
    account_hint = _detect_account_hint(data_rows, clean_cols, preamble_lines)
    inst = _institution_from_parts(parts)
    in_fin_path = _has_financial_path(parts)

    signals = ["header:generic_financial_csv"]
    if extra_hits:
        signals.append("columns:" + ",".join(extra_hits[:4]))
    if in_fin_path:
        signals.append("path:financial_folder")
    if currency:
        signals.append(f"currency:{currency}")
    signals.append(f"dates:{default_span_tag(span_start, span_end)}")

    strong_score = int(bool(extra_hits)) + int(bool(currency)) + int(bool(account_hint)) + int(in_fin_path) + int(bool(inst))
    confidence = "high" if strong_score >= 2 else "medium"
    subtype = "derived_ledger" if ("txn_date" in hset or "statement_file" in hset) else "bank_statement"

    return ExternalDataCandidate(
        kind="bank_statement",
        subtype=subtype,
        name=fp.name,
        institution=inst,
        confidence=confidence,
        identification_mode="parsed",
        signals=tuple(dict.fromkeys(signals)),
        columns=tuple(c for c in clean_cols if c),
        row_count=tx_rows,
        header_row=header_idx,
        delimiter=delimiter,
        encoding=encoding,
        account_hint=account_hint,
        currency=currency,
        span_start=span_start,
        span_end=span_end,
        in_archive=in_archive,
        flags=flags,
        file_size=file_size,
    )


def identify_external_data_path(
    parts: Sequence[str],
    name: str | None = None,
    *,
    is_offline: bool = False,
) -> ExternalDataCandidate | None:
    """Zero-I/O path-only flagging for offline OneDrive placeholders and remote M365 listings.

    Conservative by design: only flags `.csv` files with unambiguous bank-statement filename
    patterns or `.csv` files inside an explicit bank `Statements` folder under `Finance`.
    """
    cleaned = [str(p).strip("/\\") for p in parts if str(p).strip("/\\") and str(p) != "."]
    if name is not None:
        fname = name.strip()
        dir_parts = cleaned[:-1] if (cleaned and cleaned[-1] == fname) else cleaned
    elif cleaned:
        fname = cleaned[-1]
        dir_parts = cleaned[:-1]
    else:
        return None

    if not fname.casefold().endswith(".csv"):
        return None
    if any(p.casefold() in CSV_SKIP_DIRS for p in dir_parts):
        return None

    in_archive = any(p.casefold() in ARCHIVE_DIR_NAMES for p in dir_parts)
    flags = Flags.RO if in_archive else Flags.NONE
    dir_lower = [p.casefold() for p in dir_parts]

    for pattern, inst, subtype in _PATH_BANK_PATTERNS:
        if pattern.search(fname):
            resolved_inst = inst or _institution_from_parts(dir_parts)
            signals = [f"path:filename:{resolved_inst or 'bank_statement'}"]
            if is_offline:
                signals.append("offline_placeholder")
            return ExternalDataCandidate(
                kind="bank_statement",
                subtype=subtype,
                name=fname,
                institution=resolved_inst,
                confidence="medium",
                identification_mode="path_only",
                signals=tuple(signals),
                in_archive=in_archive,
                flags=flags,
            )

    # Secondary path rule: `.csv` directly under `<Finance>/<Institution>/Statements/...`
    if "statements" in dir_lower and _has_financial_path(dir_parts):
        resolved_inst = _institution_from_parts(dir_parts)
        if resolved_inst:
            signals = [f"path:statements_folder:{resolved_inst}"]
            if is_offline:
                signals.append("offline_placeholder")
            return ExternalDataCandidate(
                kind="bank_statement",
                subtype="bank_statement",
                name=fname,
                institution=resolved_inst,
                confidence="medium",
                identification_mode="path_only",
                signals=tuple(signals),
                in_archive=in_archive,
                flags=flags,
            )

    return None


def _is_offline_stat(st: os.stat_result) -> bool:
    return bool(getattr(st, "st_file_attributes", 0) & WINDOWS_OFFLINE_ATTRS)


def _valid_utc_ts(epoch_seconds: float | None) -> datetime | None:
    if epoch_seconds is None:
        return None
    try:
        dt = datetime.fromtimestamp(float(epoch_seconds), tz=UTC)
    except (OSError, OverflowError, ValueError):
        return None
    if (dt.year, dt.month, dt.day) in _PLACEHOLDER_DATES or dt.year <= 1980:
        return None
    return dt


def identify_local_external_data_file(
    path: str | Path,
    *,
    allow_parse: bool = True,
) -> ExternalDataCandidate | None:
    """Identify a local file as potential external data without hydrating offline cloud placeholders."""
    fp = Path(path)
    if fp.suffix.casefold() != ".csv":
        return None
    try:
        if fp.is_symlink():
            return None
        st = fp.stat(follow_symlinks=False)
    except OSError:
        return None
    if st.st_size <= 0:
        return None

    abs_fp = fp.absolute()
    if any(p.casefold() in CSV_SKIP_DIRS for p in abs_fp.parts[:-1]):
        return None

    if _is_offline_stat(st) or not allow_parse:
        cand = identify_external_data_path(abs_fp.parts, abs_fp.name, is_offline=_is_offline_stat(st))
        if cand is None:
            return None
        return ExternalDataCandidate(
            kind=cand.kind,
            subtype=cand.subtype,
            name=cand.name,
            institution=cand.institution,
            confidence=cand.confidence,
            identification_mode=cand.identification_mode,
            signals=cand.signals,
            in_archive=cand.in_archive,
            flags=cand.flags,
            file_size=int(st.st_size),
        )

    return identify_csv_external_data(abs_fp, rel_parts=abs_fp.parts)


def scan_external_data_files(
    root: str | Path,
    *,
    max_depth: int = 8,
    include_archive: bool = True,
    max_files: int = 0,
) -> list[ScannedExternalDataFile]:
    """Walk a local directory tree and return files flagged as potential external data.

    Never follows symlinks/junctions, skips ignored directories, and never opens offline
    OneDrive/cloud placeholders.
    """
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise NotADirectoryError(f"scan_external_data_files root is not a directory: {root_path}")

    results: list[ScannedExternalDataFile] = []

    def _walk(current: Path, rel_dir: str, depth: int) -> None:
        if max_files > 0 and len(results) >= max_files:
            return
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda e: e.name.casefold())
        except OSError:
            return

        subdirs: list[os.DirEntry[str]] = []
        for entry in entries:
            if max_files > 0 and len(results) >= max_files:
                return
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    low = entry.name.casefold()
                    if low in WALK_SKIP_DIRS:
                        continue
                    if not include_archive and low in ARCHIVE_DIR_NAMES:
                        continue
                    if entry.is_junction() if hasattr(entry, "is_junction") else Path(entry.path).is_junction():
                        continue
                    if depth < max_depth:
                        subdirs.append(entry)
                elif entry.is_file(follow_symlinks=False):
                    if not entry.name.casefold().endswith(".csv"):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if st.st_size <= 0:
                        continue
                    fp = Path(entry.path)
                    candidate = identify_local_external_data_file(fp)
                    if candidate is None:
                        continue
                    if candidate.in_archive and not include_archive:
                        continue
                    created_at = _valid_utc_ts(getattr(st, "st_birthtime", None))
                    modified_at = _valid_utc_ts(st.st_mtime)
                    span = candidate.span or (Span(ts=modified_at) if modified_at else None)
                    rel_path = f"{rel_dir}/{entry.name}".lstrip("/")
                    results.append(
                        ScannedExternalDataFile(
                            path=fp,
                            rel_path=rel_path,
                            parent_rel_path=rel_dir or None,
                            candidate=candidate,
                            size=int(st.st_size),
                            created_at=created_at,
                            modified_at=modified_at,
                            span=span,
                            is_offline=_is_offline_stat(st),
                        )
                    )
            except OSError:
                continue

        for entry in subdirs:
            if max_files > 0 and len(results) >= max_files:
                return
            next_rel = f"{rel_dir}/{entry.name}".lstrip("/")
            _walk(Path(entry.path), next_rel, depth + 1)

    _walk(root_path, "", 0)
    return results
