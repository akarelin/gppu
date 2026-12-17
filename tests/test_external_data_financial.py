"""Unit tests for multi-format financial record detection (Excel, OFX/QFX/QIF, PDF, path-only, sidecar receipts)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import openpyxl
import pymupdf

from gppu.fs.external_data import (
    extract_account_hint_from_path,
    extract_years_from_path,
    identify_excel_external_data,
    identify_financial_path,
    identify_local_financial_file,
    identify_ofx_qif_external_data,
    identify_pdf_financial_document,
    infer_financial_owner,
    scan_financial_files,
)


def _write_xlsx(path: Path, sheets: dict[str, list[list[object]]]) -> None:
    wb = openpyxl.Workbook()
    first = True
    for name, rows in sheets.items():
        ws = wb.active if first else wb.create_sheet(title=name)
        ws.title = name
        first = False
        for row in rows:
            ws.append(row)
    wb.save(path)


def _write_pdf(path: Path, text: str) -> None:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    doc.save(path)
    doc.close()


def test_amex_xlsx_extracts_preamble_account_and_dates(tmp_path: Path) -> None:
    fp = tmp_path / "Finance" / "AmEx" / "2024 Amex Blue.xlsx"
    fp.parent.mkdir(parents=True)
    _write_xlsx(
        fp,
        {
            "Transaction Summary": [["Transaction Summary", "Blue Cash"], ["Charges", 120.50]],
            "Transaction Details": [
                ["Transaction Details", "Blue Cash / Apr 13, 2024 to Dec 31, 2024"],
                ["Prepared for"],
                ["ALEX KARELIN"],
                ["Account Number"],
                ["XXXX-XXXXXX-04002"],
                [""],
                ["Date", "Description", "Card Member", "Account #", "Amount", "Extended Details", "Appears On Your Statement As"],
                ["04/15/2024", "AMAZON MARKETPLACE", "IRINA BUSHMAKINA", "-03053", 66.25, "Details", "AMAZON"],
                ["12/30/2024", "TRADER JOES", "ALEX KARELIN", "-04002", 49.49, "Details", "TRADER JOES"],
            ],
        },
    )
    cand = identify_excel_external_data(fp)
    assert cand is not None
    assert (cand.kind, cand.subtype, cand.institution, cand.format, cand.source_kind) == (
        "bank_statement_excel",
        "credit_card",
        "amex",
        "xlsx",
        "excel_export",
    )
    assert cand.account_hint == "XXXX-XXXXXX-04002"
    assert cand.sheet_name == "Transaction Details"
    assert cand.row_count == 2
    assert cand.years == (2024,)
    assert cand.owner == "Alex / Personal"


def test_ramp_xlsx_tulaco_corporate_card_is_flagged(tmp_path: Path) -> None:
    fp = tmp_path / "Finance" / "TulaCo accounts" / "2025 Ramp" / "Transactions" / "2025-01-07 - 2025-02-06 - Ramp Transactions.xlsx"
    fp.parent.mkdir(parents=True)
    _write_xlsx(
        fp,
        {
            "Ramp": [
                ["Transaction Date", "Amount", "User", "Merchant Name", "Ramp Category", "Ramp Department", "Ramp Location"],
                [datetime(2025, 1, 8), 32.88, "Alena", "Aroma Coffee", "Restaurants", "Office Leads", "TulaCo Poland"],
                [datetime(2025, 2, 5), 110.00, "Alex", "OpenAI", "Software", "Engineering", "US"],
            ]
        },
    )
    cand = identify_excel_external_data(fp)
    assert cand is not None
    assert (cand.kind, cand.subtype, cand.institution, cand.owner) == (
        "bank_statement_excel",
        "credit_card",
        "ramp",
        "TulaCo",
    )
    assert cand.row_count == 2
    assert cand.years == (2025,)


def test_citi_xls_csv_and_html_xls_and_negative_utility_xlsx(tmp_path: Path) -> None:
    # 1. Citibank Russia UTF-8 BOM CSV with .xls extension
    citi = tmp_path / "Finance" / "Citi" / "Statements" / "2018" / "ACCT_003_01_01_2018.xls"
    citi.parent.mkdir(parents=True)
    citi.write_bytes(
        '\ufeff"31/03/2018","DOORDASH*SUPERBA","-3067.80","\'4193510058465003\'"\n'
        '"15/02/2018","COFFEE SHOP","-450.00","\'4193510058465003\'"\n'.encode("utf-8")
    )
    c_citi = identify_excel_external_data(citi)
    assert c_citi is not None
    assert (c_citi.kind, c_citi.institution, c_citi.format, c_citi.account_hint, c_citi.years) == (
        "bank_statement_excel",
        "citi",
        "xls_csv",
        "****5003",
        (2018,),
    )

    # 2. HTML table saved with .xls extension
    html_xls = tmp_path / "Finance" / "Chase" / "chase_export.xls"
    html_xls.parent.mkdir(parents=True)
    html_xls.write_text(
        "<html><body><table>"
        "<tr><th>Transaction Date</th><th>Post Date</th><th>Description</th><th>Category</th><th>Type</th><th>Amount</th></tr>"
        "<tr><td>05/01/2025</td><td>05/02/2025</td><td>WHOLE FOODS</td><td>Groceries</td><td>Sale</td><td>-88.10</td></tr>"
        "</table></body></html>",
        encoding="utf-8",
    )
    c_html = identify_excel_external_data(html_xls)
    assert c_html is not None
    assert (c_html.kind, c_html.institution, c_html.format, c_html.row_count) == (
        "bank_statement_excel",
        "chase",
        "xls_html",
        1,
    )

    # 3. Negative test: utility meter telemetry xlsx must NOT be flagged
    util = tmp_path / "Finance" / "_data" / "SoCalGas" / "SoCalGas_Gas_60_Minute_01-01-2023_12-31-2023.xlsx"
    util.parent.mkdir(parents=True)
    _write_xlsx(
        util,
        {
            "Gas": [
                ["Date", "Billing Period", "Therms", "Description", "Amount"],
                ["01/01/2023", "Jan 2023", 12.5, "Gas usage", 22.10],
            ]
        },
    )
    assert identify_excel_external_data(util) is None


def test_qfx_ofx_and_qif_bank_exports(tmp_path: Path) -> None:
    qfx = tmp_path / "Finance" / "Discover" / "Statements" / "Discover-Statement-20160316.qfx"
    qfx.parent.mkdir(parents=True)
    qfx.write_text(
        "OFXHEADER:100\nDATA:OFXSGML\n\n"
        "<OFX><SIGNONMSGSRSV1><SONRS><FI><ORG>Discover Card Account Center</FI></SONRS></SIGNONMSGSRSV1>"
        "<CREDITCARDMSGSRSV1><CCSTMTTRNRS><CCSTMTRS><CURDEF>USD<CCACCTFROM><ACCTID>6011000000006561</CCACCTFROM>"
        "<BANKTRANLIST><DTSTART>20160217000000<DTEND>20160316000000"
        "<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20160220000000<TRNAMT>-45.00<NAME>CAFE</STMTTRN>"
        "</BANKTRANLIST></CCSTMTRS></CCSTMTTRNRS></CREDITCARDMSGSRSV1></OFX>",
        encoding="utf-8",
    )
    c_qfx = identify_ofx_qif_external_data(qfx)
    assert c_qfx is not None
    assert (c_qfx.kind, c_qfx.subtype, c_qfx.institution, c_qfx.account_hint, c_qfx.currency, c_qfx.row_count) == (
        "bank_statement_ofx",
        "credit_card",
        "discover",
        "****6561",
        "USD",
        1,
    )
    assert c_qfx.years == (2016,)

    qif = tmp_path / "Finance" / "BoA" / "Statements.csv" / "2016-01-01 2016-07-21 B of A #0300.qif"
    qif.parent.mkdir(parents=True)
    qif.write_text(
        "!Type:Bank\nD01/05/16\nN1217\nPCheck 1217\nT-25.00\n^\nD07/20/16\nPDeposit\nT500.00\n^\n",
        encoding="utf-8",
    )
    c_qif = identify_ofx_qif_external_data(qif)
    assert c_qif is not None
    assert (c_qif.kind, c_qif.institution, c_qif.account_hint, c_qif.row_count, c_qif.years) == (
        "bank_statement_ofx",
        "bank_of_america",
        "****0300",
        2,
        (2016,),
    )


def test_pdf_statement_confirmation_tax_and_receipt_separation(tmp_path: Path) -> None:
    stmt = tmp_path / "Finance" / "TulaCo accounts" / "2025 Chase" / "Checking" / "Account Statements" / "7311 account" / "20250131-statements-7311-.pdf"
    stmt.parent.mkdir(parents=True)
    _write_pdf(stmt, "JPMorgan Chase Bank\nAccount Statement\nStatement Period: Jan 01, 2025 - Jan 31, 2025\nAccount Number: 0000007311\nEnding Balance: $10,000.00")
    c_stmt = identify_pdf_financial_document(stmt, parse_text=True)
    assert c_stmt is not None
    assert (c_stmt.kind, c_stmt.institution, c_stmt.account_hint, c_stmt.owner, c_stmt.years) == (
        "bank_statement_pdf",
        "chase",
        "****7311",
        "TulaCo",
        (2025,),
    )

    # Check confirmation must NOT turn check number #5368 into account mask
    chk = tmp_path / "Finance" / "BoA" / "all Payments to Suntrust" / "Check Cleared" / "2021-05 #5368 Check Cleared.pdf"
    chk.parent.mkdir(parents=True)
    _write_pdf(chk, "Bank of America\nCheck Cleared\nCheck #5368\nAccount ending in 0300\nPaid $4,500.00")
    c_chk = identify_pdf_financial_document(chk, parse_text=True)
    assert c_chk is not None
    assert c_chk.kind == "transaction_confirmation"
    assert c_chk.institution == "bank_of_america"
    assert c_chk.account_hint == "****0300"
    assert c_chk.years == (2021,)

    # Receipt PDF goes to sidecar receipt stream, not bank_statement_pdf
    rcpt = tmp_path / "Expense Documents" / "2026" / "Anthropic_Receipt_2026-02-23.pdf"
    rcpt.parent.mkdir(parents=True)
    _write_pdf(rcpt, "Anthropic, PBC\nReceipt #2466-7685\nAmount Paid: $100.00")
    c_rcpt = identify_pdf_financial_document(rcpt, parse_text=True)
    assert c_rcpt is not None
    assert (c_rcpt.kind, c_rcpt.source_kind, c_rcpt.years) == ("receipt", "receipt", (2026,))


def test_path_only_sharepoint_metadata_and_check_number_guard() -> None:
    # SharePoint Statement content type with custom StartDate/EndDate
    sp_stmt = identify_financial_path(
        ("SharePoint", "Finance", "BoA", "statement.pdf"),
        content_type="Statement",
        fields={"StartDate": "2019-03-01", "EndDate": "2019-03-31"},
    )
    assert sp_stmt is not None
    assert (sp_stmt.kind, sp_stmt.institution, sp_stmt.years) == ("bank_statement_pdf", "bank_of_america", (2019,))

    # TD Ameritrade (MB 2020) maps to td_auto_finance, not td_ameritrade
    td = identify_financial_path(("Finance", "TD Ameritrade (MB 2020)", "2020-01_statement.pdf"))
    assert td is not None
    assert (td.kind, td.institution, td.years) == ("bank_statement_pdf", "td_auto_finance", (2020,))

    # Check confirmation path must not treat check #5368 as account mask
    assert extract_account_hint_from_path(
        ("Finance", "BoA", "all Payments to Suntrust", "Check Cleared"),
        "2021-05 #5368 Check Cleared.pdf",
        institution="bank_of_america",
    ) is None

    # Noise / code / game paths are strictly excluded
    assert identify_financial_path(("Dev", "CRAP", "node_modules", "bank_statement.pdf")) is None
    assert identify_financial_path(("Finance", "BoA", "Statements", "clean_blank_pages.py")) is None
    assert identify_financial_path(("Game Studio", "Office Fortress", "receipt.png")) is None

    assert extract_years_from_path(("Finance", "2016 Statements", "AlfaBank"), "02-2016 Интернет-банк _Альфа-Клик_ #2886.pdf") == (2016,)
    assert infer_financial_owner(("Finance", "TulaCo accounts", "2025 Rho"), "2025-08-31 - statement - 5048.pdf", institution="rho") == "TulaCo"


def test_scan_financial_files_separates_core_and_receipts(tmp_path: Path) -> None:
    (tmp_path / "Finance" / "BoA" / "Statements").mkdir(parents=True)
    (tmp_path / "Receipts" / "2026").mkdir(parents=True)
    (tmp_path / "Finance" / "BoA" / "Statements" / "eStmt_2025-01-29.pdf").write_bytes(b"%PDF-1.4\n%stub\n")
    (tmp_path / "Receipts" / "2026" / "Amazon_Order_2026-03-01.pdf").write_bytes(b"%PDF-1.4\n%stub\n")
    (tmp_path / "Finance" / "BoA" / "Statements" / "helper.py").write_text("print(1)\n", encoding="utf-8")

    all_hits = scan_financial_files(tmp_path, include_receipts=True, parse_pdf_text=False)
    assert {h.candidate.kind for h in all_hits} == {"bank_statement_pdf", "receipt"}

    core_only = scan_financial_files(tmp_path, include_receipts=False, parse_pdf_text=False)
    assert [h.candidate.kind for h in core_only] == ["bank_statement_pdf"]
    assert identify_local_financial_file(tmp_path / "Finance" / "BoA" / "Statements" / "helper.py") is None
