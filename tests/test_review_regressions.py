from zipfile import ZipFile

import pytest

from assure.graph import build_graph
from assure.ingest import PACK, Reader, client_configs
from assure.review import cash_dates
from assure.service import active_period, assess


@pytest.fixture
def larkhall():
    with ZipFile(PACK) as archive:
        return client_configs(archive)["larkhall"]


STRIPE = "balance_transaction_id,created,gross,fee,net,currency,reporting_category,description"
BANK = "Date,Description,Debit Amount,Credit Amount,Sort Code,Account Number"
TILL = "Date,Category,Item,Net Sales,Transaction ID,Payment ID,Event Type,SKU"


def read(client, path, header, *lines):
    reader = Reader(client, path, "\n".join((header, *lines)).encode(), "test")
    return list(reader.rows()), reader.quarantine


def stripe(client, key="a", created="2026-10-14", amount="100"):
    row = f"txn_{key},{created},{amount},0,{amount},GBP,charge,Order {key}"
    activity, _ = read(client, "activity.csv", STRIPE, row)
    payout, _ = read(client, "payout.csv", STRIPE + ",automatic_payout_id,automatic_payout_effective_at",
                     row + f",po_{key},2026-10-16")
    return activity + payout


def test_only_verified_credit_is_graph_match(larkhall):
    bank, _ = read(larkhall, "bank.csv", BANK,
                   "2026-10-16,STRIPE PAYMENTS UK LTD,,100,12-34-56,12345678",
                   "2026-10-16,STRIPE PAYMENTS UK LTD,,100,12-34-56,00000000")
    rows = stripe(larkhall) + bank
    snap = assess(larkhall, active_period(larkhall), rows, [])
    finding = next(f for f in snap.findings if f.id == "PAYOUT_NET_MISMATCH:po_a")
    assert finding.outcome == "SUPPORTED"
    assert bank[1].id in finding.evidence
    graph = build_graph(larkhall, snap.period, rows, snap.figures, snap.findings, [])
    assert [target for _, target, data in graph.out_edges("figure:po_a", data=True)
            if data["kind"] == "MATCHED_TO"] == [bank[0].id]


def test_payout_cannot_predate_its_transaction(larkhall):
    bank, _ = read(larkhall, "bank.csv", BANK, "2026-10-16,STRIPE PAYMENTS UK LTD,,100,12-34-56,12345678")
    _, payout = stripe(larkhall, created="2026-12-01")
    snap = assess(larkhall, active_period(larkhall), bank + [payout], [])
    findings = {f.id: f for f in snap.findings}
    assert findings["PAYOUT_NET_MISMATCH:po_a"].outcome == "CONTRADICTED"
    assert findings["PERIOD_BOUNDARY:stripe"].facts["carry_in_lines"] == 0


def test_incomplete_market_export_stays_ask(larkhall):
    rows, quarantine = read(larkhall, "market.csv", TILL,
                            "2026-10-17,Hot Drinks,Flat White,12,t1,p1,Payment,FW",
                            "2026-10-17,Hot Drinks,Flat White,bad-amount,t2,p2,Payment,FW")
    snap = assess(larkhall, active_period(larkhall), rows, quarantine)
    finding = next(f for f in snap.findings if f.id == "VAT_CATEGORY:market")
    assert finding.outcome == "ASK"
    assert finding.facts["quarantined_rows"] == 1
    assert "market.csv#row 3" in finding.evidence


def test_market_distinguishes_item_lines_within_one_sale(larkhall):
    drink = "2026-10-17,Hot Drinks,Flat White,12,t1,p1,Payment,FW"
    beans = "2026-10-17,Coffee Beans,Arch Rival 1kg Bag,30,t1,p1,Payment,AR"
    rows, quarantine = read(larkhall, "market.csv", TILL, drink, beans)
    snap = assess(larkhall, active_period(larkhall), rows, quarantine)
    assert snap.figures["vat_output"].amount == 2
    assert next(f for f in snap.findings if f.id == "VAT_CATEGORY:market").outcome == "SUPPORTED"
    assert not any(f.policy == "DUPLICATE_ITEM" for f in snap.findings)

    rows, quarantine = read(larkhall, "market.csv", TILL, drink, beans, drink)
    snap = assess(larkhall, active_period(larkhall), rows, quarantine)
    assert next(f for f in snap.findings if f.id == "VAT_CATEGORY:market").outcome == "ASK"
    assert any(f.policy == "DUPLICATE_ITEM" for f in snap.findings)


def test_ambiguous_same_day_candidate_is_not_a_contradiction(larkhall):
    bank, _ = read(larkhall, "bank.csv", BANK, "2026-10-16,STRIPE PAYMENTS UK LTD,,100,12-34-56,12345678")
    rows = stripe(larkhall) + stripe(larkhall, key="b", amount="120") + bank
    snap = assess(larkhall, active_period(larkhall), rows, [])
    assert {f.id: f.outcome for f in snap.findings if f.policy == "PAYOUT_NET_MISMATCH"} == {
        "PAYOUT_NET_MISMATCH:po_a": "ASK", "PAYOUT_NET_MISMATCH:po_b": "ASK",
    }


@pytest.mark.parametrize("optional_header,optional_value", [("", ""), (",Line Item ID", ",line-1")])
def test_market_reexport_with_changed_optional_columns_is_not_supported(larkhall, optional_header, optional_value):
    line = "2026-10-17,Hot Drinks,Flat White,12,t1,p1,Payment"
    first, _ = read(larkhall, "first.csv", TILL, line + ",FW")
    reexport, _ = read(larkhall, "second.csv", TILL.removesuffix(",SKU") + optional_header,
                       line.replace(",12,", ",12.00,") + optional_value)
    snap = assess(larkhall, active_period(larkhall), first + reexport, [])
    assert next(f for f in snap.findings if f.policy == "VAT_CATEGORY").outcome == "ASK"
    duplicate = next(f for f in snap.findings if f.policy == "DUPLICATE_ITEM")
    assert set(duplicate.evidence) == {first[0].id, reexport[0].id}


def test_market_distinct_line_ids_preserve_identical_items(larkhall):
    line = "2026-10-17,Hot Drinks,Flat White,12,t1,p1,Payment,FW"
    rows, _ = read(larkhall, "first.csv", TILL + ",Line Item ID", line + ",line-1", line + ",line-2")
    snap = assess(larkhall, active_period(larkhall), rows, [])
    assert next(f for f in snap.findings if f.policy == "VAT_CATEGORY").outcome == "SUPPORTED"
    assert not any(f.policy == "DUPLICATE_ITEM" for f in snap.findings)


@pytest.mark.parametrize("header,good_row,bad_row", [
    (TILL,
     "2026-10-17,Hot Drinks,Flat White,12,t1,p1,Payment,FW",
     "2026-08-22,Hot Drinks,Flat White,12,t2,p2,Payment"),
    (TILL.replace("Date,Category", "Category,Date"),
     "Hot Drinks,2026-10-17,Flat White,12,t1,p1,Payment,FW",
     "Hot Drinks,2026-08-22,2026-10-17,Flat White,12,t2,p2,Payment,FW"),
])
def test_market_quarantine_discards_unreliable_dates_when_row_has_wrong_length(larkhall, header, good_row, bad_row):
    rows, quarantine = read(larkhall, "mixed.csv", header, good_row, bad_row)
    assert len(rows) == 1
    assert [(q.locator, q.record_date, q.reason) for q in quarantine] == [
        ("row 3", None, "Row length does not match header"),
    ]
    snap = assess(larkhall, active_period(larkhall), rows, quarantine)
    assert next(f for f in snap.findings if f.policy == "VAT_CATEGORY").outcome == "ASK"


@pytest.mark.parametrize("bad_date,outcome", [("2026-08-22", "SUPPORTED"), ("2026-10-17", "ASK")])
def test_market_quarantine_keeps_date_when_row_has_correct_length(larkhall, bad_date, outcome):
    rows, quarantine = read(larkhall, "mixed.csv", TILL,
                            "2026-10-17,Hot Drinks,Flat White,12,t1,p1,Payment,FW",
                            f"{bad_date},Hot Drinks,Flat White,invalid,t2,p2,Payment,FW")
    assert len(rows) == 1
    assert [(q.locator, q.record_date.isoformat()) for q in quarantine] == [("row 3", bad_date)]
    snap = assess(larkhall, active_period(larkhall), rows, quarantine)
    assert next(f for f in snap.findings if f.policy == "VAT_CATEGORY").outcome == outcome


@pytest.mark.parametrize(("date_text", "linked"), [
    ("on 2026-11-14", False),
    ("on 14 Nov", False),
    ("on 14/11/2026", False),
    ("on 15/11/2025", False),
    ("on 2026-11-15", True),
    ("on 15th November 2026", True),
    ("on 14 Nov or 15/11/2026", True),
    ("", True),
])
def test_cash_reply_explicit_date_limits_equal_amount_matches(larkhall, date_text, linked):
    bank, _ = read(larkhall, "bank.csv", BANK + ",Transaction Type",
                   "2026-11-15,Cash withdrawal,300,,12-34-56,12345678,CPT")
    reply, _ = read(larkhall, "reply-2026-12-02.txt", f"The £300 cash {date_text} was float.")
    snap = assess(larkhall, active_period(larkhall), bank + reply, [])
    finding, = [f for f in snap.findings if f.policy == "UNREFERENCED_TRANSFER"]
    assert (reply[0].id in finding.evidence) == linked
    assert finding.outcome == "ASK"


def test_cash_dates_ignores_invalid_and_non_ascii_date_tokens():
    assert cash_dates("14 Aprİl, 31 Feb, 31/02/2026, 0000-04-14 or 15 April 2026") == {(2026, 4, 15)}
