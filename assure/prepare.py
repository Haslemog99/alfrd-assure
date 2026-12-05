from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import re

from .ingest import authenticated, bank_account
from .models import Client, Figure, Period, Record


ZERO = Decimal("0.00")
PENNY = Decimal("0.01")
STRIPE_DESCRIPTOR = "stripe payments uk ltd"


def total(values) -> Decimal:
    return sum(values, ZERO)


def ids(records) -> tuple[str, ...]:
    return tuple(sorted({r.id for r in records}))


def refs(*groups) -> tuple[str, ...]:
    return tuple(sorted({ref for group in groups for ref in group}))


def figure(key, label, amount, records, derivation, scope) -> Figure:
    return Figure(id=key, label=label, amount=amount, evidence=ids(records),
                  derivation=derivation, scope=scope)


def stripe_credits(client: Client, records: list[Record]) -> list[Record]:
    account = bank_account(client.sort_code or "", client.account_number or "")
    return [r for r in records if account and r.kind == "bank" and authenticated(r) and r.amount and r.amount > 0
            and r.currency == "GBP" and r.values.get("account") == account
            and r.description.strip().casefold() == STRIPE_DESCRIPTOR]


def stripe_components(records: list[Record]) -> dict[str, Decimal]:
    return {
        "gross": total(r.amount for r in records if r.values["category"] == "charge"),
        "refunds": -total(r.amount for r in records if r.values["category"] == "refund"),
        "disputes": -total(r.amount for r in records if r.values["category"] == "dispute"),
        "fees": total(Decimal(r.values["fee"]) for r in records),
        "net": total(Decimal(r.values["net"]) for r in records),
    }


COMPONENT_LABELS = {
    "gross": ("Stripe gross charges", "Sum of charge gross amounts, before fees and refunds."),
    "refunds": ("Stripe refunds", "Magnitude of Stripe gross refund amounts."),
    "disputes": ("Stripe disputed principal", "Magnitude of dispute principal; not assumed to be a VAT adjustment."),
    "fees": ("Stripe processing and dispute fees", "Sum of reported Stripe fees."),
    "net": ("Stripe net activity", "Sum of reported net activity; not gross sales or bank receipts."),
}


def prepare(client: Client, period: Period | None, records: list[Record]) -> dict[str, Figure]:
    figures = {}
    if not period:
        return figures
    if "stripe" in client.workflows:
        activity = [r for r in records if r.kind == "stripe_activity" and period.includes(r.date) and r.currency == "GBP"]
        if activity:
            for k, amount in stripe_components(activity).items():
                label, derivation = COMPONENT_LABELS[k]
                figures[k] = figure(k, label, amount, activity, derivation, "Quarter · Stripe activity date")
        bank = [r for r in stripe_credits(client, records) if period.includes(r.date)]
        if bank:
            figures["bank"] = figure("bank", "Observed Stripe bank credits", total(r.amount for r in bank), bank,
                                     "Sum of observed GBP Stripe credits to the profile account; may be incomplete.",
                                     "Quarter · bank booking date")
        groups = defaultdict(list)
        for r in records:
            if r.kind == "stripe_payout" and period.includes(date.fromisoformat(r.values["payout_date"])):
                groups[r.values["payout"]].append(r)
        for key, rows in sorted(groups.items()):
            gbp = all(r.currency == "GBP" for r in rows)
            amount = stripe_components(rows)["net"] if gbp else None
            figures[key] = figure(key, "Scheduled Stripe settlement", amount, rows, "Sum of Stripe payout line net amounts.",
                                  f"Settlement · {rows[0].values['payout_date']}")
    if "market_vat" in client.workflows:
        market = [r for r in records if r.kind == "till" and period.includes(r.date)]
        for key, category, label in (("market_hot", "Hot Drinks", "Market hot-drink gross"),
                                     ("market_beans", "Coffee Beans", "Market coffee-bean gross")):
            rows = [r for r in market if r.values["category"] == category and r.values["event"] == "Payment"]
            if rows:
                amount = total(r.amount for r in rows)
                figures[key] = figure(key, label, amount, rows, "Sum of TillPoint Net Sales (after discounts, VAT-inclusive here).",
                                      "Quarter · market items in TillPoint")
                if key == "market_hot":
                    vat = (amount / 6).quantize(PENNY, rounding=ROUND_HALF_UP)
                    figures["vat_output"] = figure("vat_output", "Draft Box 1 contribution · recorded market items", vat, rows,
                                                   "VAT-inclusive hot drinks × 1/6; round aggregate to pence.",
                                                   "Partial VAT only · excludes other channels and unrecorded cash")
    return figures
