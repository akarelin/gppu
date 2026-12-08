"""Unit tests for content-based external data flagging (bank statement CSVs) across gppu.fs."""

from __future__ import annotations

from datetime import UTC
from pathlib import Path

import pytest

from gppu.fs import walk_files
from gppu.fs.external_data import (
    identify_csv_external_data,
    identify_external_data_path,
    scan_external_data_files,
)
from gppu.fs.gppufs import GppuFileSystem
from gppu.fs.handlers import CSVHandler


def test_boa_checking_with_summary_preamble_is_flagged(tmp_path: Path) -> None:
    path = tmp_path / "stmt.csv"
    path.write_text(
        "Description,,Summary Amt.\n"
        'Beginning balance as of 01/01/2025,,"12,345.67"\n'
        'Total credits,,"5,000.00"\n'
        'Total debits,,"-1,250.50"\n'
        'Ending balance as of 01/31/2025,,"16,095.17"\n'
        "\n"
        "Date,Description,Amount,Running Bal.\n"
        '01/01/2025,Beginning balance as of 01/01/2025,,"12,345.67"\n'
        '01/07/2025,"WIRE TRANSFER IN","5,000.00","17,345.67"\n'
        '01/22/2025,"ELECTRIC BILL","-1,250.50","16,095.17"\n',
        encoding="utf-8",
    )

    cand = identify_csv_external_data(path)
    assert cand is not None
    assert (cand.kind, cand.subtype, cand.institution, cand.confidence) == (
        "bank_statement",
        "bank_statement",
        "bank_of_america",
        "high",
    )
    assert cand.header_row == 6
    assert cand.columns == ("Date", "Description", "Amount", "Running Bal.")
    assert cand.row_count == 3
    assert cand.span_start is not None and cand.span_start.date().isoformat() == "2025-01-01"
    assert cand.span_end is not None and cand.span_end.date().isoformat() == "2025-01-22"

    rec = CSVHandler.parse(path)
    assert rec.data["external_data"]["candidate"] is True
    assert rec.data["external_data"]["institution"] == "bank_of_america"
    assert rec.span is not None and rec.span.start.astimezone(UTC).date().isoformat() == "2025-01-01"


def test_boa_bill_pay_with_uuid_filename_is_flagged(tmp_path: Path) -> None:
    path = tmp_path / "b1e463dc-d141-48d9-bb15-f9f1decd48c8.csv"
    path.write_text(
        "Payment Type,Frequency,From,To,Amount Type,Amount,Setup Date,Status,Effective Date,Confirmation or Transaction Number\n"
        "Other Bills,Once,Checking - 0300,SoCalGas - 9351,,$ 80.18,,Paid,08.21.2023,V9554-7FN3G\n"
        "Other Bills,Once,Checking - 0300,Bank - 7002,,$ 1000.00,,Paid,09.15.2023,V63LJ-1HWS5\n",
        encoding="utf-8",
    )
    cand = identify_csv_external_data(path)
    assert cand is not None
    assert (cand.institution, cand.subtype, cand.currency, cand.account_hint) == (
        "bank_of_america",
        "bill_pay",
        "USD",
        "****0300",
    )
    assert cand.span_start is not None and cand.span_start.date().isoformat() == "2023-08-21"
    assert cand.span_end is not None and cand.span_end.date().isoformat() == "2023-09-15"


def test_amex_modern_and_headerless_legacy_are_flagged(tmp_path: Path) -> None:
    modern = tmp_path / "activity.csv"
    modern.write_text(
        "Date,Description,Amount,Extended Details,Appears On Your Statement As,Category\n"
        '07/24/2026,"WHOLE FOODS",45.12,"Line 1\nLine 2","WHOLE FOODS",Groceries\n'
        '08/24/2026,"AIRLINE",512.00,"Ticket","AIRLINE",Travel\n',
        encoding="utf-8",
    )
    c_mod = identify_csv_external_data(modern)
    assert c_mod is not None
    assert (c_mod.institution, c_mod.subtype, c_mod.row_count) == ("amex", "credit_card", 2)
    assert c_mod.span_start is not None and c_mod.span_end is not None
    assert (c_mod.span_start.date().isoformat(), c_mod.span_end.date().isoformat()) == ("2026-07-24", "2026-08-24")

    legacy = tmp_path / "old_export.csv"
    legacy.write_text(
        "01/07/2015  Wed,,UBER TRIP,Alex Karelin,XXXX-XXXXXX-02048,,Transportation,,40.36\n"
        "12/30/2015  Wed,,DELTA AIR,Alex Karelin,XXXX-XXXXXX-02048,,Travel,,310.00\n",
        encoding="utf-8",
    )
    c_leg = identify_csv_external_data(legacy)
    assert c_leg is not None
    assert (c_leg.institution, c_leg.subtype, c_leg.account_hint, c_leg.header_row) == (
        "amex",
        "credit_card",
        "XXXX-XXXXXX-02048",
        None,
    )
    assert (c_leg.span_start.date().isoformat(), c_leg.span_end.date().isoformat()) == ("2015-01-07", "2015-12-30")


def test_citi_russia_headerless_including_unescaped_quotes_is_flagged(tmp_path: Path) -> None:
    path = tmp_path / "export_ru.csv"
    path.write_text(
        '"22/07/2019","ПЕРЕВОД СРЕДСТВ 100,000.00 RUB","100000.00","\'40817810330013420858\'"\n'
        '"25/07/2019","ПЛАТЕЖ АО "ТИНЬКОФФ БАНК" 110,000.00 RUB","-110000.00","\'40817810330013420858\'"\n',
        encoding="utf-8",
    )
    cand = identify_csv_external_data(path)
    assert cand is not None
    assert (cand.institution, cand.subtype, cand.currency, cand.account_hint, cand.row_count) == (
        "citi",
        "bank_statement",
        "RUB",
        "****0858",
        2,
    )
    assert (cand.span_start.date().isoformat(), cand.span_end.date().isoformat()) == ("2019-07-22", "2019-07-25")

    # CSVHandler must also succeed via declared recovery instead of failing with csv.Error
    rec = CSVHandler.parse(path)
    assert rec.data["external_data"]["institution"] == "citi"
    assert rec.span is not None


@pytest.mark.parametrize("encoding", ["cp1251", "cp866"])
def test_alfabank_cyrillic_semicolon_csv_is_flagged(tmp_path: Path, encoding: str) -> None:
    path = tmp_path / f"alfa_{encoding}.csv"
    content = (
        "Тип счета;Номер счета;Валюта;Дата операции;Референс проводки;Описание операции;Приход;Расход;\n"
        "Текущий счёт;40817810004260002886;RUR;15.01.16;REF1;Покупка в магазине;0;148,08;\n"
        "Текущий счёт;40817810004260002886;RUR;28.01.16;REF2;Зачисление;5000,00;0;\n"
    )
    path.write_bytes(content.encode(encoding))

    cand = identify_csv_external_data(path)
    assert cand is not None
    assert (cand.institution, cand.subtype, cand.encoding, cand.delimiter, cand.currency, cand.account_hint) == (
        "alfabank",
        "bank_statement",
        encoding,
        ";",
        "RUB",
        "****2886",
    )
    assert (cand.span_start.date().isoformat(), cand.span_end.date().isoformat()) == ("2016-01-15", "2016-01-28")

    rec = CSVHandler.parse(path)
    assert rec.data["external_data"]["institution"] == "alfabank"
    assert rec.span is not None and rec.span.start.astimezone(UTC).date().isoformat() == "2016-01-15"


def test_discover_merrill_rho_coinbase_paypal_and_generic_bank_csvs(tmp_path: Path) -> None:
    samples = {
        "discover.csv": (
            "Trans. Date,Post Date,Description,Amount,Category\n"
            "01/05/2016,01/05/2016,COFFEE SHOP,10.90,Restaurants\n",
            "discover",
            "credit_card",
        ),
        "lma.csv": (
            '"Trade Date","Settlement Date","Pending/Settled","Account Nickname","Account Registration","Account #","Type","Description 1 ","Description 2","Symbol/CUSIP #","Quantity","Price","Amount"\n'
            '"1/28/2025","1/28/2025","Settled","--","LMA","7HR-14512","FundTransfers","Withdrawal","TO BAC","--","--","--","(20,000.00)"\n',
            "merrill_lynch",
            "brokerage",
        ),
        "rho_card.csv": (
            "ID,Merchant Name,Amount,Total Line Amount,Cardholder,Card Last 4,Statement Descriptor,Transaction Date\n"
            "c_1,Vercel,-20.88,-20.88,Alex,'2011,VERCEL CA,2026-08-15\n",
            "rho",
            "credit_card",
        ),
        "rho_checking.csv": (
            "ID,Date,Description,Amount,Details,Type,User,Status,Settlement Date,Balance,Sender Account Name,Sender Account Number\n"
            "s_1,2025-12-31,GUSTO,-20069.55,DEBIT,ACH-US,,SETTLED,2025-12-31 12:20,100000.00,Main (Checking),5048\n",
            "rho",
            "bank_statement",
        ),
        "chase.csv": (
            "Transaction Date,Post Date,Description,Category,Type,Amount\n"
            "03/10/2025,03/11/2025,TRADER JOES,Groceries,Sale,-64.20\n",
            "chase",
            "credit_card",
        ),
        "coinbase.csv": (
            "\nTransactions\nUser,Alex,uid-1\n"
            "ID,Timestamp,Transaction Type,Asset,Quantity Transacted,Price Currency,Price at Transaction,Subtotal,Total\n"
            "id1,2025-09-25 14:14:57 UTC,Reward Income,USDC,0.06,USD,$1.00,$0.06,$0.06\n",
            "coinbase",
            "crypto",
        ),
        "paypal.csv": (
            "Date,Time,Name,Type,Status,Currency,Gross,Fee,Net\n"
            "01/05/2018,10:00:00,Merchant,Express Checkout,Completed,USD,-50.00,0.00,-50.00\n",
            "paypal",
            "payment_processor",
        ),
        "generic.csv": (
            "Date,Description,Amount,Balance\n"
            "2026-01-03,ACME STORE,-12.34,987.66\n",
            None,
            "bank_statement",
        ),
    }
    for filename, (content, expected_inst, expected_sub) in samples.items():
        fp = tmp_path / filename
        fp.write_text(content, encoding="utf-8")
        cand = identify_csv_external_data(fp)
        assert cand is not None, f"expected {filename} to be flagged"
        assert cand.institution == expected_inst, f"{filename}: got {cand.institution}"
        assert cand.subtype == expected_sub, f"{filename}: got {cand.subtype}"
        assert cand.span_start is not None, f"{filename}: missing span"


def test_non_bank_csvs_are_never_falsely_flagged(tmp_path: Path) -> None:
    negatives = {
        "SoCalGas_BillHistory.csv": (
            "Date Mailed,Billing Period,Billed Days,Therms,Current Charges,Total Due\n"
            '09/23/2026,08/21/2026 - 09/21/2026,32," 9","$21.45","$21.45"\n'
        ),
        "gyroscope_hr.csv": "time,bpm,source\n2024-01-01T10:00:00Z,72,apple_watch\n",
        "clockify.csv": "Date,Project,Task,Description,Duration,Amount\n2025-01-01,App,Fix,Work,02:00:00,200.00\n",
        "plain_table.csv": "title,tags\nOne,a\nTwo,b\n",
        "schema_only_template.csv": "Date,Description,Amount\nnot-a-date,hello,not-a-number\n",
    }
    for filename, content in negatives.items():
        fp = tmp_path / filename
        fp.write_text(content, encoding="utf-8")
        assert identify_csv_external_data(fp) is None, f"false positive on {filename}"
        rec = CSVHandler.parse(fp)
        assert "external_data" not in rec.data


def test_walk_files_gppufs_and_scan_surface_flagged_bank_csv(tmp_path: Path) -> None:
    bank = tmp_path / "bank.csv"
    bank.write_text(
        "Date,Description,Amount,Running Bal.\n"
        "02/01/2026,PAYROLL,5000.00,15000.00\n"
        "02/15/2026,RENT,-3000.00,12000.00\n",
        encoding="utf-8",
    )
    plain = tmp_path / "notes.csv"
    plain.write_text("title,tags\nAlpha,one\n", encoding="utf-8")

    # 1. walk_files (used by FileIndexer) emits external_data fingerprint and transaction span
    _, entries = next(walk_files(tmp_path, "", level="handlers", recursive=False, boundaries=()))
    by_name = {row["name"]: row for row in entries}
    assert ("external_data", "bank_statement") in by_name["bank.csv"]["fingerprints"]
    assert by_name["bank.csv"]["record"]["data"]["external_data"]["institution"] == "bank_of_america"
    assert by_name["bank.csv"]["span"].start.astimezone(UTC).date().isoformat() == "2026-02-01"
    assert "fingerprints" not in by_name["notes.csv"]

    # 2. GppuFileSystem (used by RAN/Systems/ld/fileindexer) indexes & queries flagged candidates
    gfs = GppuFileSystem()
    gfs.ls(tmp_path, refresh=True)
    flagged = gfs.external_data(tmp_path, kind="bank_statement")
    assert len(flagged) == 1
    assert Path(flagged[0]["name"]).name == "bank.csv"
    assert flagged[0]["gppu"]["record"]["data"]["external_data"]["institution"] == "bank_of_america"

    # 3. scan_external_data_files (used by Dagster26/fs) finds only the bank statement
    scanned = scan_external_data_files(tmp_path)
    assert [item.rel_path for item in scanned] == ["bank.csv"]
    assert scanned[0].span is not None
    assert scanned[0].span.start.date().isoformat() == "2026-02-01"


def test_path_only_detector_for_m365_and_offline_placeholders() -> None:
    hit = identify_external_data_path(
        ("Finance", "Discover", "Statements", "DFS-Search-20250101.csv"),
        is_offline=True,
    )
    assert hit is not None
    assert (hit.kind, hit.institution, hit.identification_mode, hit.confidence) == (
        "bank_statement",
        "discover",
        "path_only",
        "medium",
    )
    assert "offline_placeholder" in hit.signals

    # Generic CSV outside Statements folder is NOT flagged path-only
    assert identify_external_data_path(("Projects", "demo", "data.csv")) is None
