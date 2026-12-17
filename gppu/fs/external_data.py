"""Content-based detection of external data & financial files (CSV, Excel, OFX/QFX/QIF, PDF statements, confirmations, and sidecar receipts).

Single source of truth shared by `gppu.fs.handlers.CSVHandler`, `gppu.fs.gppufs`,
`FileIndexer`, `Dagster26/fs` (`d26.fs`), `Dagster26/fs/financial_records.py`, and
`RAN/Systems/ld/external_catalog.py`.

Detection is content-first for tabular exports (CSV, Excel `.xlsx`/`.xls`/`.xlsm`,
OFX/QFX/QBO/QIF): headers, bank summary preambles, delimiter/encoding (including
Cyrillic cp1251 `;`-delimited exports and Citibank `.xls`-named UTF-8 CSVs), headerless
bank row shapes, date values, and monetary amount columns drive classification rather
than filenames alone. Zero-I/O path-only matchers are provided separately for offline
cloud placeholders and remote M365 Graph / `d26.fs.files` metadata listings.
"""

from __future__ import annotations

import csv
from html.parser import HTMLParser
import io
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from ..core import Flags, Span
from .identify import ARCHIVE_DIR_NAMES, IGNORED_DIR_NAMES_FOLD, WINDOWS_OFFLINE_ATTRS

MAX_INSPECT_BYTES: int = 16 * 1024 * 1024  # 16 MiB cap for CSV/Excel parsing in file indexing
MAX_PDF_INSPECT_BYTES: int = 25 * 1024 * 1024  # 25 MiB cap for optional page-1 PDF text inspection
MAX_HEADER_SCAN_ROWS: int = 25
SAMPLE_DATA_ROWS: int = 200
MIN_PLAUSIBLE_YEAR: int = 1990
MAX_FUTURE_DAYS: int = 35
CSV_SKIP_DIRS: frozenset[str] = frozenset(
    {
        *(IGNORED_DIR_NAMES_FOLD - {"cache", ".cache"}),
        "claude.not",
        ".claude",
        ".venv",
        "venv",
        "site-packages",
        "chunks",
        "sessions-samples",
    }
)
WALK_SKIP_DIRS: frozenset[str] = frozenset(
    {
        *IGNORED_DIR_NAMES_FOLD,
        "claude.not",
        ".claude",
        ".venv",
        "venv",
        "site-packages",
        "chunks",
        "sessions-samples",
    }
)
EXCEL_EXTENSIONS: frozenset[str] = frozenset({".xlsx", ".xls", ".xlsm"})
OFX_EXTENSIONS: frozenset[str] = frozenset({".ofx", ".qfx", ".qbo", ".qif"})
FINANCIAL_SCAN_EXTENSIONS: frozenset[str] = frozenset(
    {".csv", ".xlsx", ".xls", ".xlsm", ".ofx", ".qfx", ".qbo", ".qif", ".pdf", ".msg", ".eml"}
)
NON_FINANCIAL_CODE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py", ".pyc", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".css", ".scss", ".less",
        ".html", ".htm", ".xml", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg",
        ".sh", ".bash", ".ps1", ".bat", ".cmd", ".c", ".h", ".cpp", ".hpp", ".rs", ".go",
        ".java", ".class", ".so", ".dll", ".exe", ".o", ".a", ".lib", ".whl", ".egg",
        ".sql", ".log", ".lock", ".map", ".svg", ".ico", ".woff", ".woff2", ".ttf", ".eot",
        ".mp3", ".wav", ".flac", ".m4a", ".ogg", ".mp4", ".mov", ".mkv", ".avi", ".webm",
        ".rw2", ".cr2", ".nef", ".arw", ".dng", ".psd", ".ai", ".sqlite", ".db", ".typed",
        ".crdownload", ".download", ".part", ".tmp", ".bak",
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
        "finance - taxes",
        "finops",
        "финансовые отчеты",
        "bank",
        "banks",
        "banking",
        "statement",
        "statements",
        "account statements",
        "statements.csv",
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
        "ramp",
        "suntrust",
        "truist",
        "raiffeisenbank",
        "raiffeisen",
        "td ameritrade (mb 2020)",
        "coinbase",
        "kraken",
        "paypal",
        "stripe",
        "tulaco accounts",
        "_ип",
        "`retirement",
        "retirement",
        "bill pay export",
        "transfers",
        "_wires for household payments made by wire",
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
    (re.compile(r"\bramp\b.*(?:transaction|statement)", re.I), "ramp", "credit_card"),
    (re.compile(r"alfabank|alfa.?bank|выписка|movementlist", re.I), "alfabank", "bank_statement"),
    (re.compile(r"coinbase.*transaction", re.I), "coinbase", "crypto"),
    (re.compile(r"kraken.*(?:ledger|trade|transaction|statement)", re.I), "kraken", "crypto"),
    (re.compile(r"paypal.*(?:transaction|gains|statement|activity)", re.I), "paypal", "payment_processor"),
    (re.compile(r"(?:bank|credit.?card|checking|savings).*(?:stmt|statement|transactions|activity)", re.I), "", "bank_statement"),
)
_PATH_INSTITUTION_HINTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:boa|bank\s*of\s*america|b\s+of\s+a)\b", re.I), "bank_of_america"),
    (re.compile(r"\b(?:amex|american\s*express|amexpress)\b", re.I), "amex"),
    (re.compile(r"\b(?:citi|citibank)\b", re.I), "citi"),
    (re.compile(r"\b(?:alfabank|alfa[\s-]*bank|альфа[\s-]*клик|альфа[\s-]*банк)\b", re.I), "alfabank"),
    (re.compile(r"\bdiscover\b|dfs-search", re.I), "discover"),
    (re.compile(r"\b(?:merrill|merrill\s*lynch|ml)\b|7hr-14512", re.I), "merrill_lynch"),
    (re.compile(r"\bchase\b", re.I), "chase"),
    (re.compile(r"\b(?:jpmorgan|jp\s*morgan)\b", re.I), "jpmorgan"),
    (re.compile(r"\brho\b", re.I), "rho"),
    (re.compile(r"\bramp\b", re.I), "ramp"),
    (re.compile(r"\b(?:suntrust|truist)\b", re.I), "suntrust"),
    (re.compile(r"\btd\s*auto\s*finance\b|td\s*ameritrade\s*\(mb\b", re.I), "td_auto_finance"),
    (re.compile(r"\btd\s*ameritrade\b", re.I), "td_ameritrade"),
    (re.compile(r"\b(?:raiffeisenbank|raiffeisen|райффайзен)\b", re.I), "raiffeisenbank"),
    (re.compile(r"\bpaypal\b", re.I), "paypal"),
    (re.compile(r"\bcoinbase\b", re.I), "coinbase"),
    (re.compile(r"\bkraken\b", re.I), "kraken"),
    (re.compile(r"\bstripe\b", re.I), "stripe"),
    (re.compile(r"\bgusto\b", re.I), "gusto"),
    (re.compile(r"\b(?:sberbank|сбербанк)\b", re.I), "sberbank"),
    (re.compile(r"\b(?:tinkoff|тинькофф|т-банк)\b", re.I), "tinkoff"),
    (re.compile(r"\b(?:vtb|втб)\b", re.I), "vtb"),
    (re.compile(r"\bwells\s*fargo\b", re.I), "wells_fargo"),
    (re.compile(r"\bcapital\s*one\b", re.I), "capital_one"),
    (re.compile(r"\b(?:charles\s*schwab|schwab)\b", re.I), "schwab"),
    (re.compile(r"\bfidelity\b", re.I), "fidelity"),
    (re.compile(r"\bvanguard\b", re.I), "vanguard"),
    (re.compile(r"\bsynchrony\b", re.I), "synchrony"),
    (re.compile(r"\bsocial\s*security\b", re.I), "social_security"),
    (re.compile(r"\b(?:equifax|experian|transunion)\b", re.I), "credit_bureau"),
)
_PLACEHOLDER_DATES: frozenset[tuple[int, int, int]] = frozenset({(1970, 1, 1), (1980, 1, 1)})

# Additional financial document classification patterns (PDF statements, confirmations, tax/exports, receipts)
_PDF_STATEMENT_RE = re.compile(
    r"(?:\bestmt\b|\bstatement(?:s)?\b|\bstmt\b|\baccountactivity\b|\bвыписк|\bальфа-клик|\bplatinum\s+plus\s+visa|\bblue\s+cash|\bplatinum\s+card|\bbilling\s+statement|\bmonthly\s+statement|\bannual\s+statement|\baccount\s+statement|\b20\d{2}-\d{2}_statement\b|\b20\d{6}-statements-\d{4}\b|\bstatement\s*-\s*(?:\d{4}|cc)\b|\bsocial\s+security-statement\b)",
    re.I,
)
_CONFIRMATION_RE = re.compile(
    r"(?:\bcheck\s+(?:cleared|mailed)\b|\belectronic\s+(?:payment\s+)?(?:cleared|paid|processed|scheduled|confirmed|submitted)\b|\bpayment\s+(?:sent|scheduled|processed|cleared|confirmation|setup|submitted)\b|\bwire\b|\btransfer(?:s)?\b|\bach\b|\bzelle\b|\btrade\s+confirmation\b|\bconfirmation\b|\bscheduled\s+for\s+delivery\b|\bsent\s+your\s+payment\b|\bsent\s+as\s+a\s+check\b|\bpaid\.pdf$|\bcancelled\.pdf$|\bbounced\s+check\b|\bpayoff\b|\breinstatement\b|\bremittance\b|\bплат[её]жн\w*\s+поручен|\bперевод\b)",
    re.I,
)
_TAX_OR_EXPORT_RE = re.compile(
    r"(?:\b1099(?:-[a-z]+)?\b|\b1098(?:-[a-z]+)?\b|\b1040\b|\bw-?2\b|\bw-?8ben\b|\bw-?9\b|\bk-?1\b|\b5498\b|\bfbar\b|\bfatca\b|\btax\s*(?:return|form|statement|document|transcript|report|filing|year)\b|\bналог|\bдекларац|\b2-ндфл\b|\b3-ндфл\b|\baccount_details__\d+\b|\baccount\s+info\b|\baccount\s+balance\b|\bpayments?\s+tracker\b|\bcredit\s+report\b|\bequifax\b|\bexperian\b|\btransunion\b|\bdividend|\bдивиденд|\bp&l\b|\bbalance\s+sheet\b|\bprofit\s+and\s+loss\b|\bgeneral\s+ledger\b|\basset\s+transfer)",
    re.I,
)
_RECEIPT_RE = re.compile(
    r"(?:\breceipt(?:s)?\b|\binvoice(?:s)?\b|\bbill(?:s|ing)?\b|\border\s+(?:confirmation|summary|details)\b|\bpurchase(?:s)?\b|\bчек\b|\bчеки\b|\bквитанц|\bсч[её]т-фактур|\bакт\s+выполн|\blabcorp\b|\bsocal\s*gas\b|\bladwp\b|\bspectrum\b|\bgoogle\s+fi\b|\bverizon\b|\buber\b|\bamazon\b|\bapple\b|\bairbnb\b|\bhotel\b|\bflight\b|\bitinerary\b|\bfarmers\b|\binsurance\b|\bmedical\s+bill|\bauto\s+finance\s+bill|\baws-billing\b|\bcloud\s+billing\b|\bепд\b|\bмосэнерго\b|\bмгтс\b)",
    re.I,
)
_RECEIPT_FOLDER_RE = re.compile(
    r"(?:^|/)(?:receipts?|invoices?|bills?(?:\s+and\s+vendors)?|purchases?|_creekview_purchases|_yakimanka_purchases|_irina_purchases|_private_purchases|_personal_tech|expense\s+documents?|alex\s+expenses?|cloud\s+billing|medical\s+finance|unpaid\s+medical\s+bills|egg\s+bills|_tula_utilities|_yakimanka_utilities|_creekview_utilities|xsolla\s+invoice|чеки|квитанции)(?:/|$)",
    re.I,
)
_STATEMENT_FOLDER_RE = re.compile(
    r"(?:^|/)(?:statements?|account\s+statements?|statements\.csv|20\d{2}\s+statements?|20\d{2}-20\d{2}(?:\.(?:originals|cleaner|redacted))?|4data|bill\s+pay\s+export(?:\.cancelled)?|credit\s+cards|transactions)(?:/|$)",
    re.I,
)
_CONFIRMATION_FOLDER_RE = re.compile(
    r"(?:^|/)(?:all\s+payments\s+to\s+suntrust(?:\s+\d{4})?|\[select\]\s+payments\s+to\s+suntrust[^/]*|check\s+cleared|check\s+mailed[^/]*|check\s+payment\s+sent[^/]*|checks\s+and\s+wires|electronic\s+payment[^/]*|_payment\s+setup\s+confirmations|transfers|_wires\s+for\s+household[^/]*|bill\s+pay\s+export(?:\.cancelled)?|trade\s+confirmation)(?:/|$)",
    re.I,
)
_EXCLUDE_NOISE_PATH_RE = re.compile(
    r"(?:^|/)(?:node_modules|\.venv|venv|site-packages|__pycache__|\.git|\.claude|claude\.not|sessions-samples|game\s+studio|suno|creekview\s+walkers|crosstown\s+heat|lattice\s+run|office\s+fortress|saboteur|tidebreak|preservationholdlibrary|client\s+side\s+assets|translation\s+packages|publishingimages|appcatalog|brand\s+assets)(?:/|$)",
    re.I,
)
_PLAUSIBLE_YEAR_RANGE = range(1995, 2029)
_ISO_PREFIX_DATE_RE = re.compile(r"(?<!\d)(?P<y>(?:199|20[0-2])\d)[-_.](?P<m>0[1-9]|1[0-2])(?:[-_.](?P<d>0[1-9]|[12]\d|3[01]))?(?!\d)")
_COMPACT_YYYYMMDD_RE = re.compile(r"(?<!\d)(?P<y>20[0-2]\d)(?P<m>0[1-9]|1[0-2])(?P<d>0[1-9]|[12]\d|3[01])(?!\d)")
_DMY_MDY_4Y_RE = re.compile(r"(?<!\d)(?P<a>0?[1-9]|[12]\d|3[01])[-_.](?P<b>0?[1-9]|[12]\d|3[01])[-_.](?P<y>(?:199|20[0-2])\d)(?!\d)")
_MM_YYYY_RE = re.compile(r"(?<!\d)(?P<m>0[1-9]|1[0-2])-(?P<y>20[0-2]\d)(?!\d)")
_YYMMDD_PREFIX_RE = re.compile(r"^(?P<yy>0[5-9]|1\d|2[0-6])(?P<m>0[1-9]|1[0-2])(?P<d>0[1-9]|[12]\d|3[01])(?:\b|[.\s_-])")
_YEAR_RANGE_RE = re.compile(r"(?<!\d)(?P<y1>(?:199|20[0-2])\d)\s*[-–]\s*(?P<y2>(?:199|20[0-2])\d)(?!\d)")
_STANDALONE_YEAR_RE = re.compile(r"(?<!\d)(?P<y>(?:199\d|20[0-2]\d))(?!\d)")
_ACCT_HASH_RE = re.compile(r"(?:#|account_details__|statements?[-_\s]+|acct[-_\s]+)(\d{3,5})\b", re.I)
_ACCT_WORD_4_RE = re.compile(r"\b(\d{4})\s+(?:account|card)\b", re.I)
_ACCT_UNDERSCORE_4_RE = re.compile(r"[_-](?P<d>\d{4})(?:\.[a-z0-9]+)?$", re.I)
_ACCT_ENDING_RE = re.compile(r"(?:ending\s+in|account\s*(?:number|#|no\.?)|card\s*(?:ending|#|no\.?)|last\s*4|x{2,}|[*]{2,})[\s:#-]*(\d{4,5})\b", re.I)
_OFX_TAG_RE = re.compile(r"<([A-Z0-9_.]+)>([^<\r\n]+)", re.I)
_OFX_DATE_RE = re.compile(r"^(?P<y>(?:19|20)\d{2})(?P<m>\d{2})(?P<d>\d{2})")
_QIF_DATE_RE = re.compile(r"^(?P<a>\d{1,2})[/-](?P<b>\d{1,2})[/'-](?P<y>\d{2,4})$")


@dataclass(frozen=True)
class ExternalDataCandidate:
    """Structured classification of a file flagged as potential external data or financial record."""

    kind: str  # 'bank_statement' | 'bank_statement_csv' | 'bank_statement_excel' | 'bank_statement_pdf' | 'bank_statement_ofx' | 'transaction_confirmation' | 'financial_export' | 'receipt'
    subtype: str  # 'bank_statement' | 'credit_card' | 'bill_pay' | 'brokerage' | 'crypto' | 'payment_processor' | 'derived_ledger' | 'wire_transfer' | 'tax_form' | 'receipt' | ...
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
    format: str | None = None
    owner: str | None = None
    source_kind: str | None = None
    years: tuple[int, ...] = ()
    sheet_name: str | None = None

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
        if self.format:
            payload["format"] = self.format
        if self.owner:
            payload["owner"] = self.owner
        if self.source_kind:
            payload["source_kind"] = self.source_kind
        if self.years:
            payload["years"] = list(self.years)
        if self.sheet_name:
            payload["sheet_name"] = self.sheet_name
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
        if self.format:
            payload["format"] = self.format
        if self.owner:
            payload["owner"] = self.owner
        if self.source_kind:
            payload["source_kind"] = self.source_kind
        if self.years:
            payload["years"] = list(self.years)
        if self.sheet_name:
            payload["sheet_name"] = self.sheet_name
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
    # 1. Explicit statement-level Account Number in preamble (e.g. AmEx XXXX-XXXXXX-04002, Merrill LMA 7HR-14512)
    for line in preamble_lines:
        for tok in re.split(r"[,\t;|]+", line):
            t = tok.strip()
            if _AMEX_MASKED_CARD_RE.fullmatch(t):
                return t.upper()
        if m := _LMA_ACCOUNT_RE.search(line):
            return m.group(1)
        if m := _RU_ACCOUNT_RE.search(line):
            return f"****{m.group(1)[-4:]}"
    # 2. Tabular account column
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

    # 8b. Ramp Corporate Card (Excel/CSV exports)
    if {"transaction date", "amount", "merchant name"} <= hset and (
        {"ramp category", "ramp department", "ramp location"} & hset
    ):
        return ("ramp", "credit_card", "high", ["header:ramp_transactions"], "mdy")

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


# ---------------------------------------------------------------------------
# Multi-format financial record detection (Excel, OFX/QFX/QBO/QIF, PDF, path-only, sidecar receipts)
# ---------------------------------------------------------------------------

_INSTITUTION_DISPLAY: dict[str, str] = {
    "bank_of_america": "Bank of America",
    "amex": "American Express",
    "citi": "Citibank",
    "alfabank": "Alfa-Bank",
    "merrill_lynch": "Merrill Lynch",
    "chase": "Chase",
    "jpmorgan": "JPMorgan",
    "rho": "Rho",
    "ramp": "Ramp",
    "discover": "Discover",
    "suntrust": "SunTrust / Truist",
    "td_auto_finance": "TD Auto Finance",
    "td_ameritrade": "TD Ameritrade",
    "raiffeisenbank": "Raiffeisenbank",
    "coinbase": "Coinbase",
    "kraken": "Kraken",
    "paypal": "PayPal",
    "stripe": "Stripe",
    "gusto": "Gusto",
    "sberbank": "Sberbank",
    "tinkoff": "Tinkoff / T-Bank",
    "vtb": "VTB",
    "wells_fargo": "Wells Fargo",
    "capital_one": "Capital One",
    "schwab": "Charles Schwab",
    "fidelity": "Fidelity",
    "vanguard": "Vanguard",
    "synchrony": "Synchrony Bank",
    "social_security": "Social Security (SSA)",
    "credit_bureau": "Credit Bureau",
}


def canonical_institution_label(slug: str | None) -> str:
    """Human-readable display name for a normalized institution slug."""
    if not slug:
        return "Other / Unclassified"
    return _INSTITUTION_DISPLAY.get(slug, slug.replace("_", " ").title())


def _years_from_span(span_start: datetime | None, span_end: datetime | None) -> tuple[int, ...]:
    if span_start is None:
        return ()
    y1 = span_start.year
    y2 = (span_end or span_start).year
    if y1 not in _PLAUSIBLE_YEAR_RANGE or y2 not in _PLAUSIBLE_YEAR_RANGE:
        return ()
    if y2 < y1:
        y1, y2 = y2, y1
    # Guard against absurd multi-decade noise spans unless clearly real
    if y2 - y1 > 30:
        return (y1, y2)
    return tuple(range(y1, y2 + 1))


def extract_years_from_path(
    parts: Sequence[str],
    name: str,
    *,
    span_start: datetime | None = None,
    span_end: datetime | None = None,
    modified_at: datetime | None = None,
) -> tuple[int, ...]:
    """Extract plausible financial coverage year(s) from content span first, then filename and folder hierarchy."""
    if span_years := _years_from_span(span_start, span_end):
        return span_years

    years: set[int] = set()
    stem = Path(name).stem

    # 1. Explicit dates and year ranges in filename (highest path precision)
    for m in _ISO_PREFIX_DATE_RE.finditer(stem):
        years.add(int(m.group("y")))
    for m in _COMPACT_YYYYMMDD_RE.finditer(stem):
        years.add(int(m.group("y")))
    for m in _DMY_MDY_4Y_RE.finditer(stem):
        years.add(int(m.group("y")))
    for m in _MM_YYYY_RE.finditer(stem):
        years.add(int(m.group("y")))
    if not years:
        if m := _YYMMDD_PREFIX_RE.match(stem):
            years.add(2000 + int(m.group("yy")))
    for m in _YEAR_RANGE_RE.finditer(stem):
        y1, y2 = int(m.group("y1")), int(m.group("y2"))
        if y1 in _PLAUSIBLE_YEAR_RANGE and y2 in _PLAUSIBLE_YEAR_RANGE and 0 <= y2 - y1 <= 15:
            years.update(range(y1, y2 + 1))
    if not years:
        for m in _STANDALONE_YEAR_RE.finditer(stem):
            y = int(m.group("y"))
            if y in _PLAUSIBLE_YEAR_RANGE:
                years.add(y)

    # 2. If filename had no year, inspect parent folders from nearest to farthest
    if not years:
        dir_parts = [p for p in parts if p and p != name]
        for seg in reversed(dir_parts[-4:]):
            seg_years: set[int] = set()
            for m in _YEAR_RANGE_RE.finditer(seg):
                y1, y2 = int(m.group("y1")), int(m.group("y2"))
                if y1 in _PLAUSIBLE_YEAR_RANGE and y2 in _PLAUSIBLE_YEAR_RANGE and 0 <= y2 - y1 <= 10:
                    seg_years.update(range(y1, y2 + 1))
            if not seg_years:
                for m in _STANDALONE_YEAR_RE.finditer(seg):
                    y = int(m.group("y"))
                    if y in _PLAUSIBLE_YEAR_RANGE:
                        seg_years.add(y)
            if seg_years:
                years.update(seg_years)
                break

    # 3. Last resort: file modification timestamp
    if not years and modified_at is not None and modified_at.year in _PLAUSIBLE_YEAR_RANGE:
        years.add(modified_at.year)

    return tuple(sorted(y for y in years if y in _PLAUSIBLE_YEAR_RANGE))


def _is_plausible_year_digits(digits: str) -> bool:
    return len(digits) == 4 and digits.isdigit() and 1995 <= int(digits) <= 2035


def extract_account_hint_from_path(
    parts: Sequence[str],
    name: str,
    *,
    institution: str | None = None,
) -> str | None:
    """Extract a normalized account mask or product identifier from path segments and filename."""
    joined = " / ".join([*parts, name])
    stem = Path(name).stem

    if m := _AMEX_MASKED_CARD_RE.search(joined):
        return m.group(0).upper()
    if m := _LMA_ACCOUNT_RE.search(joined):
        return m.group(1).upper()
    if m := _RU_ACCOUNT_RE.search(joined):
        return f"****{m.group(1)[-4:]}"

    # Citibank Russia 3-digit account prefixes in filenames: ACCT_003_..., ACCT_181_..., ACCT_603_..., ACCT_844_..., ACCT_858_...
    if m := re.search(r"\bACCT_(\d{3})_", stem, re.I):
        return f"ACCT_{m.group(1)}"

    # Explicit Chase/Rho/Citi/Alfa/BoA/Raiffeisen numeric account markers in filename or parent folder
    is_check_or_payment_doc = bool(
        re.search(r"\b(?:check|payments?\s+to\s+suntrust|scheduled\s+for\s+delivery|payment\s+(?:processed|cleared|sent))\b", joined, re.I)
    )
    is_report_or_message_doc = bool(
        re.search(r"(?:messages/|infrastructure_|report_)", joined, re.I)
    )
    for text in (stem, " / ".join(parts[-3:])):
        if m := _ACCT_WORD_4_RE.search(text):
            d = m.group(1)
            if not _is_plausible_year_digits(d):
                return f"****{d}"
        if not is_check_or_payment_doc:
            for m in _ACCT_HASH_RE.finditer(text):
                d = m.group(1)
                if len(d) == 4 and not _is_plausible_year_digits(d):
                    return f"****{d}"
                if len(d) == 5:
                    return f"****{d}"
        if not is_report_or_message_doc and (m := _ACCT_UNDERSCORE_4_RE.search(text)):
            d = m.group("d")
            if not _is_plausible_year_digits(d):
                return f"****{d}"

    # Named card/product hints when no 4-digit mask is present
    low = joined.casefold()
    if institution == "amex":
        if "blue" in low:
            return "Blue Cash (****04002)"
        if "plat" in low:
            return "Platinum (****22002)"
    if institution == "rho":
        if re.search(r"\b(?:credit\s*cards?|statement\s*-\s*cc)\b", low):
            return "Credit Card"
        if "checking" in low:
            return "Checking"
    if institution == "bank_of_america":
        if "bill pay" in low:
            return "Bill Pay (****0300)"
        if "credit card" in low or "visa" in low:
            return "Credit Card (****9720)"
        if "estmt" in low or "checking" in low or "chkg" in low or "stmt" in low:
            return "Checking (****0300)"
    if institution == "merrill_lynch":
        if "lma" in low:
            return "LMA 7HR-14512"
        if "ira" in low:
            return "IRA"
        if "401k" in low:
            return "401K"
    if institution == "alfabank":
        if "кредит" in low:
            return "Credit Card (****4939)"
        if "сейф" in low:
            return "Мой Сейф (****3745)"
        if "текущ" in low:
            return "Текущий (****2886)"
        if "экспресс" in low:
            return "Экспресс-счет"
    if institution == "citi":
        if "rub cc" in low:
            return "RUB Credit Card"
    if institution == "ramp":
        return "Corporate Card"
    if institution == "discover":
        return "Credit Card"
    if institution == "suntrust":
        return "Mortgage"
    if institution == "td_auto_finance":
        return "Auto Loan (MB 2020)"
    return None


def infer_financial_owner(
    parts: Sequence[str],
    name: str,
    *,
    institution: str | None = None,
    account_hint: str | None = None,
) -> str:
    """Infer entity/owner bucket (`TulaCo`, `Alex (ИП)`, `Bushmakin`, `AKIBA / Family`, `Irina`, `Alex / Personal`)."""
    joined = (" / ".join([*parts, name])).casefold()
    acct_low = (account_hint or "").casefold()

    if (
        "tulaco" in joined
        or "tula_co" in joined
        or "tula.co" in joined
        or institution in ("rho", "ramp", "gusto")
        or any(tok in acct_low for tok in ("7311", "7329", "7337", "7997", "1714", "9183", "5048", "6806", "2288", "2011"))
    ):
        return "TulaCo"
    if "_ип" in joined or "ип карелин" in joined:
        return "Alex (ИП)"
    if "bushmakin" in joined or "бушмакин" in joined or "doclib1" in joined:
        return "Bushmakin"
    if "irina" in joined or "-03053" in acct_low:
        return "Irina"
    if any(tok in joined for tok in ("akiba", "creekview", "yakimanka", "family")):
        return "AKIBA / Family"
    return "Alex / Personal"


def _cell_to_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, datetime):
        return val.date().isoformat()
    if isinstance(val, date):
        return val.isoformat()
    if isinstance(val, bool):
        return str(val)
    if isinstance(val, (int, float)):
        return f"{val:g}" if isinstance(val, float) else str(val)
    return str(val)


def _classify_tabular_rows(
    rows: Sequence[Sequence[str]],
    *,
    name: str,
    parts: Sequence[str],
    kind: str,
    format_name: str,
    source_kind: str,
    delimiter: str | None,
    encoding: str | None,
    in_archive: bool,
    flags: Flags,
    file_size: int | None,
    sheet_name: str | None = None,
    raw_text: str = "",
    now: datetime | None = None,
) -> ExternalDataCandidate | None:
    """Shared content-first bank/financial table classifier used by Excel and CSV-in-.xls files."""
    if not rows:
        return None

    # 1. Headerless Citi Russia / legacy AmEx (for `.xls` files that are actually CSVs)
    if raw_text:
        if citi := _match_headerless_citi_ru(
            rows,
            raw_text,
            name=name,
            delimiter=delimiter or ",",
            encoding=encoding or "utf-8-sig",
            in_archive=in_archive,
            flags=flags,
            file_size=file_size,
            now=now,
        ):
            yrs = extract_years_from_path(parts, name, span_start=citi.span_start, span_end=citi.span_end)
            owner = infer_financial_owner(parts, name, institution=citi.institution, account_hint=citi.account_hint)
            return ExternalDataCandidate(
                kind=kind,
                subtype=citi.subtype,
                name=citi.name,
                institution=citi.institution,
                confidence=citi.confidence,
                identification_mode="parsed",
                signals=citi.signals + (f"format:{format_name}",),
                columns=citi.columns,
                row_count=citi.row_count,
                header_row=citi.header_row,
                delimiter=citi.delimiter,
                encoding=citi.encoding,
                account_hint=citi.account_hint,
                currency=citi.currency,
                span_start=citi.span_start,
                span_end=citi.span_end,
                in_archive=in_archive,
                flags=flags,
                file_size=file_size,
                format=format_name,
                owner=owner,
                source_kind=source_kind,
                years=yrs,
                sheet_name=sheet_name,
            )
        if amex_legacy := _match_headerless_amex_legacy(
            rows,
            name=name,
            delimiter=delimiter or ",",
            encoding=encoding or "utf-8-sig",
            in_archive=in_archive,
            flags=flags,
            file_size=file_size,
            now=now,
        ):
            yrs = extract_years_from_path(parts, name, span_start=amex_legacy.span_start, span_end=amex_legacy.span_end)
            owner = infer_financial_owner(parts, name, institution=amex_legacy.institution, account_hint=amex_legacy.account_hint)
            return ExternalDataCandidate(
                kind=kind,
                subtype=amex_legacy.subtype,
                name=amex_legacy.name,
                institution=amex_legacy.institution,
                confidence=amex_legacy.confidence,
                identification_mode="parsed",
                signals=amex_legacy.signals + (f"format:{format_name}",),
                columns=amex_legacy.columns,
                row_count=amex_legacy.row_count,
                header_row=amex_legacy.header_row,
                delimiter=amex_legacy.delimiter,
                encoding=amex_legacy.encoding,
                account_hint=amex_legacy.account_hint,
                currency=amex_legacy.currency,
                span_start=amex_legacy.span_start,
                span_end=amex_legacy.span_end,
                in_archive=in_archive,
                flags=flags,
                file_size=file_size,
                format=format_name,
                owner=owner,
                source_kind=source_kind,
                years=yrs,
                sheet_name=sheet_name,
            )

    found = _find_header_candidate(rows, parts)
    if found is None:
        return None
    header_idx, clean_cols, norm_cols, known = found
    data_rows = rows[header_idx + 1 :]
    preamble_lines = [",".join(r) for r in rows[:header_idx] if any(c.strip() for c in r)]

    date_indices = [i for i, c in enumerate(norm_cols) if c in DATE_HEADER_EXACT or c in ("date acquired", "date sold or disposed")]
    amount_indices = [
        i
        for i, c in enumerate(norm_cols)
        if c in AMOUNT_HEADER_EXACT or "amount" in c or "proceeds" in c or "total" in c or "quantity" in c
    ]
    if not date_indices:
        return None

    enc_eff = encoding or "utf-8"
    if known is not None:
        institution, subtype, confidence, signals, default_order = known
        if institution == "merrill_lynch" and not amount_indices and data_rows:
            amount_indices = [max(len(clean_cols) - 1, 0)]
        tx_rows, span_start, span_end, _, _ = _extract_span_and_count(
            data_rows,
            date_indices,
            amount_indices,
            default_order=default_order,
            now=now,
        )
        if tx_rows == 0:
            confidence = "medium"
            signals.append("rows:empty_statement")
        else:
            signals.append(f"dates:{default_span_tag(span_start, span_end)}")
        signals.append(f"format:{format_name}")
        if sheet_name:
            signals.append(f"sheet:{sheet_name}")
        acct = _detect_account_hint(data_rows, clean_cols, preamble_lines) or extract_account_hint_from_path(
            parts, name, institution=institution
        )
        yrs = extract_years_from_path(parts, name, span_start=span_start, span_end=span_end)
        owner = infer_financial_owner(parts, name, institution=institution, account_hint=acct)
        return ExternalDataCandidate(
            kind=kind,
            subtype=subtype,
            name=name,
            institution=institution,
            confidence=confidence,
            identification_mode="parsed",
            signals=tuple(dict.fromkeys(signals)),
            columns=tuple(c for c in clean_cols if c),
            row_count=tx_rows,
            header_row=header_idx,
            delimiter=delimiter,
            encoding=encoding,
            account_hint=acct,
            currency=_detect_currency(data_rows, clean_cols, encoding=enc_eff),
            span_start=span_start,
            span_end=span_end,
            in_archive=in_archive,
            flags=flags,
            file_size=file_size,
            format=format_name,
            owner=owner,
            source_kind=source_kind,
            years=yrs,
            sheet_name=sheet_name,
        )

    if not amount_indices:
        return None
    default_order = "dmy" if (delimiter == ";" or enc_eff in ("cp1251", "cp866")) else "mdy"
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
    currency = _detect_currency(data_rows, clean_cols, encoding=enc_eff)
    inst = _institution_from_parts((*parts, name, sheet_name or ""))
    acct = _detect_account_hint(data_rows, clean_cols, preamble_lines) or extract_account_hint_from_path(
        parts, name, institution=inst
    )
    in_fin_path = _has_financial_path(parts)
    signals = [f"header:generic_financial_{format_name}", f"format:{format_name}"]
    if sheet_name:
        signals.append(f"sheet:{sheet_name}")
    if extra_hits:
        signals.append("columns:" + ",".join(extra_hits[:4]))
    if in_fin_path:
        signals.append("path:financial_folder")
    if currency:
        signals.append(f"currency:{currency}")
    signals.append(f"dates:{default_span_tag(span_start, span_end)}")

    strong_score = int(bool(extra_hits)) + int(bool(currency)) + int(bool(acct)) + int(in_fin_path) + int(bool(inst))
    confidence = "high" if strong_score >= 2 else "medium"
    subtype = "derived_ledger" if ("txn_date" in hset or "statement_file" in hset) else "bank_statement"
    yrs = extract_years_from_path(parts, name, span_start=span_start, span_end=span_end)
    owner = infer_financial_owner(parts, name, institution=inst, account_hint=acct)
    return ExternalDataCandidate(
        kind=kind,
        subtype=subtype,
        name=name,
        institution=inst,
        confidence=confidence,
        identification_mode="parsed",
        signals=tuple(dict.fromkeys(signals)),
        columns=tuple(c for c in clean_cols if c),
        row_count=tx_rows,
        header_row=header_idx,
        delimiter=delimiter,
        encoding=encoding,
        account_hint=acct,
        currency=currency,
        span_start=span_start,
        span_end=span_end,
        in_archive=in_archive,
        flags=flags,
        file_size=file_size,
        format=format_name,
        owner=owner,
        source_kind=source_kind,
        years=yrs,
        sheet_name=sheet_name,
    )


class _HTMLTableRowParser(HTMLParser):
    """Lightweight stdlib HTML table extractor for bank exports saved as HTML `.xls`."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self._in_cell = False
        self._cur_row: list[str] = []
        self._cur_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "tr":
            self._cur_row = []
        elif t in ("td", "th"):
            self._in_cell = True
            self._cur_buf = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            self._cur_row.append("".join(self._cur_buf).strip())
            self._in_cell = False
        elif t == "tr" and self._cur_row:
            self.rows.append(self._cur_row)
            self._cur_row = []

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cur_buf.append(data)


def identify_excel_external_data(
    path: str | Path,
    *,
    rel_parts: Sequence[str] = (),
    now: datetime | None = None,
) -> ExternalDataCandidate | None:
    """Inspect a local Excel file (`.xlsx`, `.xlsm`, `.xls`) for bank statements or financial tables.

    Handles real OOXML `.xlsx`/`.xlsm` via `openpyxl`, UTF-8/cp1251 CSVs disguised with `.xls`
    extension (e.g. Citibank Russia `ACCT_*.xls`), HTML tables saved as `.xls`, and legacy OLE2 `.xls`.
    """
    fp = Path(path)
    ext = fp.suffix.casefold()
    if ext not in EXCEL_EXTENSIONS:
        return None
    try:
        st = fp.stat(follow_symlinks=False)
    except OSError:
        return None
    if st.st_size <= 0 or st.st_size > MAX_INSPECT_BYTES:
        return None

    parts = tuple(rel_parts) if rel_parts else fp.absolute().parts
    in_archive = any(p.casefold() in ARCHIVE_DIR_NAMES for p in parts[:-1])
    flags = Flags.RO if in_archive else Flags.NONE
    file_size = int(st.st_size)

    try:
        with fp.open("rb") as fh:
            head = fh.read(512)
    except OSError:
        return None
    if not head:
        return None

    # Case A: OOXML ZIP container (.xlsx / .xlsm)
    if head.startswith(b"PK\x03\x04"):
        import openpyxl

        try:
            wb = openpyxl.load_workbook(fp, read_only=True, data_only=True)
        except Exception:
            return None
        try:
            # Prefer transaction/statement detail sheets over summary/dashboard sheets
            preferred = sorted(
                wb.sheetnames,
                key=lambda s: (
                    0
                    if any(k in s.casefold() for k in ("transaction detail", "transactions", "categorized", "activity", "statement", "ledger"))
                    else (2 if any(k in s.casefold() for k in ("summary", "dashboard", "rules", "glance")) else 1)
                ),
            )
            best_cand: ExternalDataCandidate | None = None
            for sheet_name in preferred:
                ws = wb[sheet_name]
                rows: list[list[str]] = []
                for idx, raw_row in enumerate(ws.iter_rows(values_only=True)):
                    if idx >= 50000:
                        break
                    cells = [_cell_to_text(c) for c in raw_row]
                    if any(c.strip() for c in cells) or idx < MAX_HEADER_SCAN_ROWS:
                        rows.append(cells)
                cand = _classify_tabular_rows(
                    rows,
                    name=fp.name,
                    parts=parts,
                    kind="bank_statement_excel",
                    format_name=ext.lstrip("."),
                    source_kind="excel_export",
                    delimiter=None,
                    encoding=None,
                    in_archive=in_archive,
                    flags=flags,
                    file_size=file_size,
                    sheet_name=sheet_name,
                    now=now,
                )
                if cand is not None:
                    if cand.confidence == "high":
                        return cand
                    if best_cand is None:
                        best_cand = cand
            if best_cand is not None:
                return best_cand
            # Financial tracker / balance workbook inside Finance (e.g. Payments Tracker.xlsx, Account Balance at a glance.xlsx)
            if _has_financial_path(parts) and _TAX_OR_EXPORT_RE.search(fp.name):
                inst = _institution_from_parts((*parts, fp.name))
                acct = extract_account_hint_from_path(parts, fp.name, institution=inst)
                yrs = extract_years_from_path(parts, fp.name, modified_at=_valid_utc_ts(st.st_mtime))
                return ExternalDataCandidate(
                    kind="financial_export",
                    subtype="financial_workbook",
                    name=fp.name,
                    institution=inst,
                    confidence="medium",
                    identification_mode="parsed",
                    signals=("excel:financial_workbook", f"sheets:{','.join(wb.sheetnames[:4])}"),
                    account_hint=acct,
                    in_archive=in_archive,
                    flags=flags,
                    file_size=file_size,
                    format=ext.lstrip("."),
                    owner=infer_financial_owner(parts, fp.name, institution=inst, account_hint=acct),
                    source_kind="excel_export",
                    years=yrs,
                    sheet_name=wb.sheetnames[0] if wb.sheetnames else None,
                )
            return None
        finally:
            wb.close()

    # Case B: Legacy OLE2 BIFF .xls container
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        cand = identify_financial_path(parts, fp.name, is_offline=False, modified_at=_valid_utc_ts(st.st_mtime))
        if cand is None:
            return None
        return ExternalDataCandidate(
            kind="bank_statement_excel" if cand.kind.startswith("bank_statement") else cand.kind,
            subtype=cand.subtype,
            name=fp.name,
            institution=cand.institution,
            confidence=cand.confidence,
            identification_mode="path_only",
            signals=tuple(dict.fromkeys((*cand.signals, "format:xls_biff"))),
            account_hint=cand.account_hint,
            in_archive=in_archive,
            flags=flags,
            file_size=file_size,
            format="xls",
            owner=cand.owner,
            source_kind="excel_export",
            years=cand.years,
        )

    # Case C: HTML table or CSV/TSV text disguised with `.xls` extension (e.g. Citibank Russia ACCT_*.xls)
    try:
        raw_bytes = fp.read_bytes()
    except OSError:
        return None
    decoded = _decode_csv_bytes(raw_bytes)
    if decoded is None:
        return None
    text, encoding = decoded
    head_l = text[:512].lstrip().casefold()
    if "<table" in head_l or "<html" in head_l or "<!doctype html" in head_l:
        parser = _HTMLTableRowParser()
        parser.feed(text)
        return _classify_tabular_rows(
            parser.rows,
            name=fp.name,
            parts=parts,
            kind="bank_statement_excel",
            format_name="xls_html",
            source_kind="excel_export",
            delimiter=None,
            encoding=encoding,
            in_archive=in_archive,
            flags=flags,
            file_size=file_size,
            now=now,
        )

    delimiter = _detect_delimiter(text)
    rows = _read_csv_rows(text, delimiter)
    return _classify_tabular_rows(
        rows,
        name=fp.name,
        parts=parts,
        kind="bank_statement_excel",
        format_name="xls_csv",
        source_kind="excel_export",
        delimiter=delimiter,
        encoding=encoding,
        in_archive=in_archive,
        flags=flags,
        file_size=file_size,
        raw_text=text,
        now=now,
    )


def _parse_ofx_date(raw: str, now: datetime | None = None) -> datetime | None:
    m = _OFX_DATE_RE.match(raw.strip())
    if not m:
        return None
    try:
        dt = datetime(int(m.group("y")), int(m.group("m")), int(m.group("d")), tzinfo=UTC)
    except ValueError:
        return None
    return _valid_tx_date(dt, now)


def _parse_qif_date(raw: str, *, order: str = "mdy", now: datetime | None = None) -> datetime | None:
    s = raw.strip().replace(" ", "")
    m = _QIF_DATE_RE.fullmatch(s)
    if not m:
        return _parse_date_value(s, order=order, now=now)
    a, b, y = int(m.group("a")), int(m.group("b")), _expand_year(m.group("y"))
    month, day = (b, a) if order == "dmy" else (a, b)
    if month > 12 and day <= 12:
        month, day = day, month
    try:
        return _valid_tx_date(datetime(y, month, day, tzinfo=UTC), now)
    except ValueError:
        return None


def identify_ofx_qif_external_data(
    path: str | Path,
    *,
    rel_parts: Sequence[str] = (),
    now: datetime | None = None,
) -> ExternalDataCandidate | None:
    """Inspect a local OFX/QFX/QBO/QIF bank export file and extract institution, account, currency, and span."""
    fp = Path(path)
    ext = fp.suffix.casefold()
    if ext not in OFX_EXTENSIONS:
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
    parts = tuple(rel_parts) if rel_parts else fp.absolute().parts
    in_archive = any(p.casefold() in ARCHIVE_DIR_NAMES for p in parts[:-1])
    flags = Flags.RO if in_archive else Flags.NONE
    file_size = int(st.st_size)

    if ext == ".qif":
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if not lines or not lines[0].lower().startswith("!type:"):
            return None
        qtype = lines[0].split(":", 1)[1].strip().casefold()
        subtype = "credit_card" if "ccard" in qtype else ("brokerage" if "invst" in qtype else "bank_statement")
        raw_dates = [ln[1:].strip() for ln in lines if ln.startswith("D") and len(ln) > 4]
        inst = _institution_from_parts((*parts, fp.name))
        default_order = "dmy" if inst in ("citi", "alfabank") and "acct_" in fp.name.casefold() else "mdy"
        order = _infer_date_order([d.replace("'", "/") for d in raw_dates], default=default_order)
        dts = [dt for d in raw_dates if (dt := _parse_qif_date(d, order=order, now=now)) is not None]
        tx_count = sum(1 for ln in lines if ln == "^")
        span_start = min(dts) if dts else None
        span_end = max(dts) if dts else None
        acct = extract_account_hint_from_path(parts, fp.name, institution=inst)
        yrs = extract_years_from_path(parts, fp.name, span_start=span_start, span_end=span_end, modified_at=_valid_utc_ts(st.st_mtime))
        owner = infer_financial_owner(parts, fp.name, institution=inst, account_hint=acct)
        return ExternalDataCandidate(
            kind="bank_statement_ofx",
            subtype=subtype,
            name=fp.name,
            institution=inst,
            confidence="high",
            identification_mode="parsed",
            signals=("format:qif", f"qif_type:{qtype}", f"dates:{default_span_tag(span_start, span_end)}"),
            row_count=tx_count,
            encoding=encoding,
            account_hint=acct,
            currency="USD" if inst in ("bank_of_america", "amex", "discover", "chase", "merrill_lynch") else None,
            span_start=span_start,
            span_end=span_end,
            in_archive=in_archive,
            flags=flags,
            file_size=file_size,
            format="qif",
            owner=owner,
            source_kind="ofx_export",
            years=yrs,
        )

    # OFX / QFX / QBO SGML or XML
    if "<OFX>" not in text.upper() and "OFXHEADER:" not in text.upper():
        return None
    org: str | None = None
    acct_raw: str | None = None
    currency: str | None = None
    dts: list[datetime] = []
    tx_count = 0
    upper_text = text.upper()
    for tag, val in _OFX_TAG_RE.findall(text):
        tu = tag.upper()
        v = val.strip()
        if tu == "ORG" and not org:
            org = v
        elif tu == "ACCTID" and not acct_raw:
            acct_raw = v
        elif tu == "CURDEF" and not currency:
            currency = v.upper()
        elif tu in ("DTPOSTED", "DTSTART", "DTEND"):
            if dt := _parse_ofx_date(v, now=now):
                dts.append(dt)
        elif tu == "TRNAMT":
            tx_count += 1
    if tx_count == 0:
        tx_count = upper_text.count("<STMTTRN>")

    subtype = (
        "credit_card"
        if "<CCSTMTTRNR" in upper_text or "<CCACCTFROM" in upper_text
        else ("brokerage" if "<INVSTMTMSGSRSV1" in upper_text else "bank_statement")
    )
    inst = _institution_from_parts((org or "", *parts, fp.name))
    acct = _mask_account(acct_raw) if acct_raw else extract_account_hint_from_path(parts, fp.name, institution=inst)
    span_start = min(dts) if dts else None
    span_end = max(dts) if dts else None
    yrs = extract_years_from_path(parts, fp.name, span_start=span_start, span_end=span_end, modified_at=_valid_utc_ts(st.st_mtime))
    owner = infer_financial_owner(parts, fp.name, institution=inst, account_hint=acct)
    signals = [f"format:{ext.lstrip('.')}", f"dates:{default_span_tag(span_start, span_end)}"]
    if org:
        signals.append(f"ofx_org:{org[:40]}")
    return ExternalDataCandidate(
        kind="bank_statement_ofx",
        subtype=subtype,
        name=fp.name,
        institution=inst,
        confidence="high",
        identification_mode="parsed",
        signals=tuple(signals),
        row_count=tx_count,
        encoding=encoding,
        account_hint=acct,
        currency=currency,
        span_start=span_start,
        span_end=span_end,
        in_archive=in_archive,
        flags=flags,
        file_size=file_size,
        format=ext.lstrip("."),
        owner=owner,
        source_kind="ofx_export",
        years=yrs,
    )


def _extract_pdf_page1_text(fp: Path) -> str | None:
    try:
        import pymupdf

        pymupdf.TOOLS.mupdf_display_errors(False)
        with pymupdf.open(fp) as doc:
            if doc.is_encrypted or len(doc) == 0:
                return None
            text = doc[0].get_text("text") or ""
            if len(text.strip()) < 80 and len(doc) > 1:
                text = text + "\n" + (doc[1].get_text("text") or "")
            return text[:8000]
    except Exception:
        return None


def _extract_pdf_account_hint(text: str) -> str | None:
    if m := _AMEX_MASKED_CARD_RE.search(text):
        return m.group(0).upper()
    if m := _LMA_ACCOUNT_RE.search(text):
        return m.group(1).upper()
    if m := _RU_ACCOUNT_RE.search(text):
        return f"****{m.group(1)[-4:]}"
    for m in _ACCT_ENDING_RE.finditer(text):
        d = m.group(1)
        if not _is_plausible_year_digits(d):
            return f"****{d}"
    return None


def identify_pdf_financial_document(
    path: str | Path,
    *,
    rel_parts: Sequence[str] = (),
    parse_text: bool = True,
    now: datetime | None = None,
) -> ExternalDataCandidate | None:
    """Classify a local PDF into bank statement, transaction confirmation, financial export/tax, or sidecar receipt."""
    fp = Path(path)
    if fp.suffix.casefold() != ".pdf":
        return None
    try:
        st = fp.stat(follow_symlinks=False)
    except OSError:
        return None
    if st.st_size <= 0:
        return None

    parts = tuple(rel_parts) if rel_parts else fp.absolute().parts
    mtime = _valid_utc_ts(st.st_mtime)
    is_offline = _is_offline_stat(st)
    path_cand = identify_financial_path(parts, fp.name, is_offline=is_offline, modified_at=mtime)

    if is_offline or not parse_text or st.st_size > MAX_PDF_INSPECT_BYTES:
        if path_cand is None:
            return None
        return ExternalDataCandidate(
            kind=path_cand.kind,
            subtype=path_cand.subtype,
            name=path_cand.name,
            institution=path_cand.institution,
            confidence=path_cand.confidence,
            identification_mode=path_cand.identification_mode,
            signals=path_cand.signals,
            account_hint=path_cand.account_hint,
            currency=path_cand.currency,
            in_archive=path_cand.in_archive,
            flags=path_cand.flags,
            file_size=int(st.st_size),
            format="pdf",
            owner=path_cand.owner,
            source_kind=path_cand.source_kind,
            years=path_cand.years,
        )

    text = _extract_pdf_page1_text(fp)
    if not text:
        if path_cand is None:
            return None
        return ExternalDataCandidate(
            kind=path_cand.kind,
            subtype=path_cand.subtype,
            name=path_cand.name,
            institution=path_cand.institution,
            confidence=path_cand.confidence,
            identification_mode="path_only",
            signals=tuple(dict.fromkeys((*path_cand.signals, "pdf:no_text_or_encrypted"))),
            account_hint=path_cand.account_hint,
            currency=path_cand.currency,
            in_archive=path_cand.in_archive,
            flags=path_cand.flags,
            file_size=int(st.st_size),
            format="pdf",
            owner=path_cand.owner,
            source_kind=path_cand.source_kind,
            years=path_cand.years,
        )

    in_archive = any(p.casefold() in ARCHIVE_DIR_NAMES for p in parts[:-1])
    flags = Flags.RO if in_archive else Flags.NONE
    inst = (path_cand.institution if path_cand else None) or _institution_from_parts((text[:2000], *parts, fp.name))
    acct = (path_cand.account_hint if path_cand and path_cand.account_hint and "****" in path_cand.account_hint else None) or _extract_pdf_account_hint(text) or (path_cand.account_hint if path_cand else None)

    low_text = text.casefold()
    is_stmt_text = bool(
        re.search(
            r"(?:statement\s+(?:period|date|ending|summary)|account\s+statement|billing\s+statement|monthly\s+statement|beginning\s+balance|ending\s+balance|previous\s+balance|new\s+balance|minimum\s+payment\s+due|выписка\s+по\s+сч[её]ту)",
            low_text,
        )
    )
    is_conf_text = bool(
        re.search(
            r"(?:wire\s+transfer\s+confirmation|payment\s+confirmation|confirmation\s+number|trade\s+confirmation|transfer\s+confirmation|ach\s+transfer|zelle|we've\s+sent\s+your\s+payment|check\s+cleared|плат[её]жное\s+поручение)",
            low_text,
        )
    )
    is_tax_text = bool(
        re.search(
            r"(?:form\s+1099|form\s+1098|form\s+w-?2|form\s+1040|schedule\s+k-?1|w-?8ben|fbar|tax\s+year|internal\s+revenue\s+service)",
            low_text,
        )
    )
    is_receipt_text = bool(
        re.search(
            r"(?:receipt\s*(?:#|number|from)|order\s+(?:summary|confirmation|#)|invoice\s*(?:#|number)|subtotal.*total|amount\s+paid|кассовый\s+чек|квитанция)",
            low_text,
        )
    )

    if path_cand is not None:
        kind = path_cand.kind
        subtype = path_cand.subtype
        source_kind = path_cand.source_kind
        signals = list(path_cand.signals)
        # Upgrade generic path classification when PDF text gives stronger statement/confirmation proof
        if is_stmt_text and kind == "financial_export":
            kind, subtype, source_kind = "bank_statement_pdf", "bank_statement", "statement_pdf"
            signals.append("pdf_text:statement")
        elif is_conf_text and kind == "financial_export":
            kind, subtype, source_kind = "transaction_confirmation", "payment_confirmation", "transaction_confirmation"
            signals.append("pdf_text:confirmation")
        else:
            signals.append("pdf_text:verified")
        confidence = "high"
    elif is_stmt_text and inst:
        kind, subtype, source_kind = "bank_statement_pdf", "bank_statement", "statement_pdf"
        signals = ["pdf_text:statement", f"institution:{inst}"]
        confidence = "high"
    elif is_conf_text and inst:
        kind, subtype, source_kind = "transaction_confirmation", "payment_confirmation", "transaction_confirmation"
        signals = ["pdf_text:confirmation", f"institution:{inst}"]
        confidence = "high"
    elif is_tax_text:
        kind, subtype, source_kind = "financial_export", "tax_form", "financial_export"
        signals = ["pdf_text:tax_form"]
        confidence = "high"
    elif is_receipt_text and _has_financial_path(parts):
        kind, subtype, source_kind = "receipt", "receipt", "receipt"
        signals = ["pdf_text:receipt"]
        confidence = "medium"
    else:
        return None

    yrs = extract_years_from_path(parts, fp.name, modified_at=mtime)
    if not yrs:
        text_years = sorted(
            {
                int(m.group("y"))
                for m in _STANDALONE_YEAR_RE.finditer(text[:1500])
                if int(m.group("y")) in _PLAUSIBLE_YEAR_RANGE
            }
        )
        if text_years:
            yrs = tuple(text_years[-2:])
    owner = infer_financial_owner(parts, fp.name, institution=inst, account_hint=acct)
    currency = "RUB" if ("₽" in text or "RUB" in text or "RUR" in text or "руб" in low_text) else ("USD" if "$" in text or "USD" in text else None)
    return ExternalDataCandidate(
        kind=kind,
        subtype=subtype,
        name=fp.name,
        institution=inst,
        confidence=confidence,
        identification_mode="parsed",
        signals=tuple(dict.fromkeys(signals)),
        account_hint=acct,
        currency=currency,
        in_archive=in_archive,
        flags=flags,
        file_size=int(st.st_size),
        format="pdf",
        owner=owner,
        source_kind=source_kind,
        years=yrs,
    )


def identify_financial_path(
    parts: Sequence[str],
    name: str | None = None,
    *,
    is_offline: bool = False,
    content_type: str | None = None,
    fields: dict[str, Any] | None = None,
    modified_at: datetime | None = None,
    include_receipts: bool = True,
) -> ExternalDataCandidate | None:
    """Zero-I/O financial file classifier across all formats for `d26.fs.files`, M365, and offline files.

    Separates core financial records (`bank_statement_csv`, `bank_statement_excel`,
    `bank_statement_pdf`, `bank_statement_ofx`, `transaction_confirmation`, `financial_export`)
    from the adjacent sidecar `receipt` stream (`kind='receipt'`).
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
    if not fname:
        return None

    ext = Path(fname).suffix.casefold()
    if ext in NON_FINANCIAL_CODE_EXTENSIONS:
        return None
    dir_joined = "/".join(dir_parts)
    if _EXCLUDE_NOISE_PATH_RE.search(dir_joined) or any(p.casefold() in CSV_SKIP_DIRS for p in dir_parts):
        return None
    # Guard against telemetry / utility interval exports (e.g. SoCalGas_Gas_60_Minute, gyroscope)
    low_name = fname.casefold()
    if any(tok in low_name for tok in ("60_minute", "gyroscope", "clockify", "heartbeat", "excluded_by_blocklist", "inferred check numbers")):
        return None

    in_archive = any(p.casefold() in ARCHIVE_DIR_NAMES for p in dir_parts)
    flags = Flags.RO if in_archive else Flags.NONE
    inst = _institution_from_parts((*dir_parts, fname))
    in_fin_path = _has_financial_path(dir_parts)
    in_stmt_folder = bool(_STATEMENT_FOLDER_RE.search(dir_joined))
    in_conf_folder = bool(_CONFIRMATION_FOLDER_RE.search(dir_joined))
    in_receipt_folder = bool(_RECEIPT_FOLDER_RE.search(dir_joined))

    # Extract SharePoint custom Statement / TaxForm dates if present
    sp_start: datetime | None = None
    sp_end: datetime | None = None
    sp_years: tuple[int, ...] = ()
    ct_low = (content_type or "").strip().casefold()
    if isinstance(fields, dict):
        for k in ("StartDate", "Start_x0020_Date", "Start Date"):
            if fields.get(k):
                sp_start = _parse_date_value(str(fields[k])[:10])
                break
        for k in ("EndDate", "End_x0020_Date", "End Date"):
            if fields.get(k):
                sp_end = _parse_date_value(str(fields[k])[:10])
                break
        for k in ("TaxYear", "Tax_x0020_Year", "Tax Year"):
            if fields.get(k) and str(fields[k]).isdigit():
                y = int(str(fields[k]))
                if y in _PLAUSIBLE_YEAR_RANGE:
                    sp_years = (y,)
                break

    kind: str | None = None
    subtype: str | None = None
    source_kind: str | None = None
    confidence = "medium"
    signals: list[str] = []

    # 1. SharePoint custom content types (`Statement` / `TaxForm`)
    if ct_low == "statement":
        kind = (
            "bank_statement_csv"
            if ext == ".csv"
            else ("bank_statement_excel" if ext in EXCEL_EXTENSIONS else ("bank_statement_ofx" if ext in OFX_EXTENSIONS else "bank_statement_pdf"))
        )
        subtype = "bank_statement"
        source_kind = "csv_export" if ext == ".csv" else ("excel_export" if ext in EXCEL_EXTENSIONS else ("ofx_export" if ext in OFX_EXTENSIONS else "statement_pdf"))
        confidence = "high"
        signals.append("sharepoint:content_type=Statement")
    elif ct_low == "taxform":
        kind, subtype, source_kind, confidence = "financial_export", "tax_form", "financial_export", "high"
        signals.append("sharepoint:content_type=TaxForm")

    # 2. OFX / QFX / QBO / QIF bank exports (unambiguous financial export format)
    elif ext in OFX_EXTENSIONS:
        kind, subtype, source_kind, confidence = "bank_statement_ofx", "bank_statement", "ofx_export", "high"
        signals.append(f"path:ext:{ext.lstrip('.')}")

    # 3. CSV and Excel tabular bank/financial exports
    elif ext == ".csv" or ext in EXCEL_EXTENSIONS:
        is_excel = ext in EXCEL_EXTENSIONS
        base_kind = "bank_statement_excel" if is_excel else "bank_statement_csv"
        base_src = "excel_export" if is_excel else "csv_export"
        matched_bank = False
        for pattern, p_inst, p_sub in _PATH_BANK_PATTERNS:
            if pattern.search(fname):
                inst = inst or p_inst or None
                kind, subtype, source_kind = base_kind, p_sub, base_src
                confidence = "high" if inst else "medium"
                signals.append(f"path:bank_export:{inst or 'generic'}")
                matched_bank = True
                break
        if not matched_bank and in_fin_path and (in_stmt_folder or inst):
            if _TAX_OR_EXPORT_RE.search(fname) and not re.search(r"amex|ramp|rho|boa|citi|alfa|chase|discover|statement|transaction|activity", fname, re.I):
                kind, subtype, source_kind = "financial_export", "financial_workbook", base_src
                signals.append("path:financial_workbook")
            elif in_receipt_folder or "aws-billing" in low_name or "cloud billing" in dir_joined.casefold():
                kind, subtype, source_kind = "receipt", "billing_export", "receipt"
                signals.append("path:billing_receipt_export")
            else:
                kind, subtype, source_kind = base_kind, "bank_statement", base_src
                signals.append(f"path:fin_tabular:{inst or 'finance'}")
        elif not matched_bank and (in_receipt_folder or "aws-billing" in low_name):
            kind, subtype, source_kind = "receipt", "billing_export", "receipt"
            signals.append("path:receipt_tabular")

    # 4. PDF documents — statement vs confirmation vs tax/export vs sidecar receipt
    elif ext == ".pdf":
        if in_conf_folder or _CONFIRMATION_RE.search(fname):
            if in_fin_path or inst or in_conf_folder:
                kind, subtype, source_kind = "transaction_confirmation", "payment_confirmation", "transaction_confirmation"
                confidence = "high" if (inst or in_conf_folder) else "medium"
                signals.append("path:pdf_confirmation")
        elif _PDF_STATEMENT_RE.search(fname) and (in_fin_path or inst or in_stmt_folder):
            if inst in ("amex", "discover") or "credit card" in dir_joined.casefold() or "visa" in low_name or "card" in dir_joined.casefold():
                subtype = "credit_card"
            elif inst in ("merrill_lynch", "td_ameritrade", "fidelity", "vanguard", "schwab"):
                subtype = "brokerage"
            elif inst in ("coinbase", "kraken"):
                subtype = "crypto"
            else:
                subtype = "bank_statement"
            kind, source_kind = "bank_statement_pdf", "statement_pdf"
            confidence = "high" if (inst or in_stmt_folder) else "medium"
            signals.append(f"path:pdf_statement:{inst or 'generic'}")
        elif in_stmt_folder and (in_fin_path or inst):
            # Monthly/account statement PDFs under `<Bank>/Statements/...` even if named by date only
            kind, subtype, source_kind = "bank_statement_pdf", "bank_statement", "statement_pdf"
            confidence = "high" if inst else "medium"
            signals.append(f"path:statements_folder:{inst or 'finance'}")
        elif _TAX_OR_EXPORT_RE.search(fname) and (in_fin_path or inst or re.search(r"\b(?:1099|1098|1040|w-?2|w-?8ben|fbar|fatca|tax|equifax|experian|transunion)\b", low_name)):
            kind, subtype, source_kind = "financial_export", "tax_or_report", "financial_export"
            confidence = "high" if re.search(r"\b(?:1099|1098|1040|w-?2|w-?8ben|fbar|fatca)\b", low_name) else "medium"
            signals.append("path:pdf_tax_or_export")
        elif in_receipt_folder or (_RECEIPT_RE.search(fname) and not inst):
            kind, subtype, source_kind = "receipt", "receipt", "receipt"
            confidence = "high" if in_receipt_folder else "medium"
            signals.append("path:pdf_receipt")
        elif inst and in_fin_path:
            # Other bank PDFs inside explicit Finance/<Bank> folder (e.g. account letters, notices, loan bills)
            if inst == "td_auto_finance" and "bill" in low_name:
                kind, subtype, source_kind = "bank_statement_pdf", "auto_loan", "statement_pdf"
                signals.append("path:auto_loan_statement")
            elif _RECEIPT_RE.search(fname):
                kind, subtype, source_kind = "receipt", "bill", "receipt"
                signals.append("path:pdf_bill")
            else:
                kind, subtype, source_kind = "financial_export", "bank_document", "financial_export"
                signals.append(f"path:finance_bank_pdf:{inst}")

    # 5. Saved email files (.msg / .eml) inside financial/receipt folders or naming a bank/confirmation
    elif ext in (".msg", ".eml"):
        if in_conf_folder or (_CONFIRMATION_RE.search(fname) and (in_fin_path or inst)):
            kind, subtype, source_kind = "transaction_confirmation", "email_confirmation", "email_confirmation"
            signals.append("path:saved_email_confirmation")
        elif _PDF_STATEMENT_RE.search(fname) and (in_fin_path or inst):
            kind, subtype, source_kind = "transaction_confirmation", "email_statement", "email_confirmation"
            signals.append("path:saved_email_statement")
        elif in_fin_path and inst:
            kind, subtype, source_kind = "transaction_confirmation", "bank_correspondence", "email_confirmation"
            signals.append(f"path:finance_saved_email:{inst}")
        elif in_receipt_folder or (_RECEIPT_RE.search(fname) and in_fin_path):
            kind, subtype, source_kind = "receipt", "email_receipt", "receipt"
            signals.append("path:saved_email_receipt")

    # 6. Receipt scans / images or documents explicitly inside receipt/invoice/purchase/finance-tax folders
    elif ext in (".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".doc", ".docx"):
        if in_receipt_folder or re.search(r"\b(?:receipt|invoice|чек|квитанц)\b", low_name):
            kind, subtype, source_kind = "receipt", "receipt_image" if ext in (".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp") else "receipt_doc", "receipt"
            signals.append("path:receipt_asset")
        elif _TAX_OR_EXPORT_RE.search(fname) and (in_fin_path or "finance" in dir_joined.casefold()):
            kind, subtype, source_kind = "financial_export", "financial_document", "financial_export"
            signals.append("path:financial_doc")

    if kind is None or subtype is None:
        return None
    if kind == "receipt" and not include_receipts:
        return None

    if is_offline:
        signals.append("offline_placeholder")
    acct = extract_account_hint_from_path(dir_parts, fname, institution=inst)
    yrs = sp_years or extract_years_from_path(
        dir_parts, fname, span_start=sp_start, span_end=sp_end, modified_at=modified_at
    )
    owner = infer_financial_owner(dir_parts, fname, institution=inst, account_hint=acct)

    return ExternalDataCandidate(
        kind=kind,
        subtype=subtype,
        name=fname,
        institution=inst,
        confidence=confidence,
        identification_mode="path_only",
        signals=tuple(dict.fromkeys(signals)),
        account_hint=acct,
        span_start=sp_start,
        span_end=sp_end,
        in_archive=in_archive,
        flags=flags,
        format=ext.lstrip(".") or None,
        owner=owner,
        source_kind=source_kind,
        years=yrs,
    )


def identify_local_financial_file(
    path: str | Path,
    *,
    allow_parse: bool = True,
    parse_pdf_text: bool = False,
    include_receipts: bool = True,
) -> ExternalDataCandidate | None:
    """Identify any local financial file (CSV, Excel, OFX/QFX/QBO/QIF, PDF, MSG/EML, receipt) without hydrating offline placeholders."""
    fp = Path(path)
    ext = fp.suffix.casefold()
    if ext in NON_FINANCIAL_CODE_EXTENSIONS:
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
    if _EXCLUDE_NOISE_PATH_RE.search("/".join(abs_fp.parts[:-1])):
        return None

    mtime = _valid_utc_ts(st.st_mtime)
    is_offline = _is_offline_stat(st)
    if is_offline or not allow_parse:
        cand = identify_financial_path(
            abs_fp.parts,
            abs_fp.name,
            is_offline=is_offline,
            modified_at=mtime,
            include_receipts=include_receipts,
        )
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
            account_hint=cand.account_hint,
            currency=cand.currency,
            span_start=cand.span_start,
            span_end=cand.span_end,
            in_archive=cand.in_archive,
            flags=cand.flags,
            file_size=int(st.st_size),
            format=cand.format,
            owner=cand.owner,
            source_kind=cand.source_kind,
            years=cand.years,
        )

    if ext == ".csv":
        cand = identify_csv_external_data(abs_fp, rel_parts=abs_fp.parts)
        if cand is not None:
            acct = cand.account_hint or extract_account_hint_from_path(abs_fp.parts, abs_fp.name, institution=cand.institution)
            yrs = extract_years_from_path(abs_fp.parts, abs_fp.name, span_start=cand.span_start, span_end=cand.span_end, modified_at=mtime)
            owner = infer_financial_owner(abs_fp.parts, abs_fp.name, institution=cand.institution, account_hint=acct)
            return ExternalDataCandidate(
                kind="bank_statement_csv",
                subtype=cand.subtype,
                name=cand.name,
                institution=cand.institution,
                confidence=cand.confidence,
                identification_mode=cand.identification_mode,
                signals=cand.signals,
                columns=cand.columns,
                row_count=cand.row_count,
                header_row=cand.header_row,
                delimiter=cand.delimiter,
                encoding=cand.encoding,
                account_hint=acct,
                currency=cand.currency,
                span_start=cand.span_start,
                span_end=cand.span_end,
                in_archive=cand.in_archive,
                flags=cand.flags,
                file_size=cand.file_size,
                format="csv",
                owner=owner,
                source_kind="csv_export",
                years=yrs,
            )
        return identify_financial_path(abs_fp.parts, abs_fp.name, is_offline=False, modified_at=mtime, include_receipts=include_receipts)

    if ext in EXCEL_EXTENSIONS:
        cand = identify_excel_external_data(abs_fp, rel_parts=abs_fp.parts)
        if cand is not None:
            return cand
        return None

    if ext in OFX_EXTENSIONS:
        return identify_ofx_qif_external_data(abs_fp, rel_parts=abs_fp.parts)

    if ext == ".pdf":
        cand = identify_pdf_financial_document(abs_fp, rel_parts=abs_fp.parts, parse_text=parse_pdf_text)
        if cand is not None and (include_receipts or cand.kind != "receipt"):
            return cand
        return None

    cand = identify_financial_path(
        abs_fp.parts,
        abs_fp.name,
        is_offline=False,
        modified_at=mtime,
        include_receipts=include_receipts,
    )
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
        account_hint=cand.account_hint,
        currency=cand.currency,
        span_start=cand.span_start,
        span_end=cand.span_end,
        in_archive=cand.in_archive,
        flags=cand.flags,
        file_size=int(st.st_size),
        format=cand.format,
        owner=cand.owner,
        source_kind=cand.source_kind,
        years=cand.years,
    )


def scan_financial_files(
    root: str | Path,
    *,
    max_depth: int = 10,
    include_archive: bool = True,
    include_receipts: bool = True,
    parse_pdf_text: bool = False,
    max_files: int = 0,
) -> list[ScannedExternalDataFile]:
    """Walk a local directory tree and return all flagged financial records and (optionally) sidecar receipts.

    Never follows symlinks/junctions, skips ignored/dev directories, and never opens offline cloud placeholders.
    """
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise NotADirectoryError(f"scan_financial_files root is not a directory: {root_path}")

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
                    ext = Path(entry.name).suffix.casefold()
                    if ext in NON_FINANCIAL_CODE_EXTENSIONS:
                        continue
                    if ext not in FINANCIAL_SCAN_EXTENSIONS and ext not in (".jpg", ".jpeg", ".png", ".tif", ".tiff", ".doc", ".docx"):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if st.st_size <= 0:
                        continue
                    fp = Path(entry.path)
                    candidate = identify_local_financial_file(
                        fp,
                        allow_parse=True,
                        parse_pdf_text=parse_pdf_text,
                        include_receipts=include_receipts,
                    )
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
