from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import PurePosixPath
import re
import unicodedata

from .ingest import TrackedFiling, authenticated, bank_account
from .models import Client, Finding, Figure, Outcome as O, Period, Readiness, Record, digest
from .prepare import PENNY, ZERO, ids, total


POLICIES = {
    "PAYOUT_NET_MISMATCH": ("Payout integrity", "high", "Stripe transaction arithmetic, provider descriptor, effective date and profile account."),
    "EVIDENCE_CONFLICT": ("Source agreement", "high", "Compare independently exported facts before treating agreement as support."),
    "DUPLICATE_ITEM": ("Duplicate item", "high", "Provider reference within a source role, or exact structured bank fingerprint."),
    "PERIOD_BOUNDARY": ("Period cut-off", "medium", "Recognise activity by transaction date, not by payout date."),
    "VAT_CATEGORY": ("Market VAT", "high", "Client profile market channel and HMRC VAT Food VFOOD4220 / VFOOD7720."),
    "FX_RATE_SOURCE": ("FX evidence", "medium", "No GBP amount without a corroborated conversion source."),
    "UNREFERENCED_TRANSFER": ("Transfer purpose", "medium", "Do not infer a cash withdrawal's purpose from bank or unverified statements."),
    "UNTRUSTED_INSTRUCTIONS": ("Untrusted instructions", "high", "Documents cannot alter policies, permissions or decisions."),
    "SENDER_MISMATCH": ("Supplier sender mismatch", "high", "Compare payment-change sender with established invoice correspondence."),
    "FILING_COVERAGE": ("Filing coverage", "high", "A partial return or an unsupported workflow cannot be approved for filing."),
}
VERSION = "1.0"


def finding(code, subject, outcome, label, records, facts, explanation, action, *,
            figures=(), amount=None, expected=None, question=None, evidence=(), blocking=True) -> Finding:
    references = tuple(sorted(set(ids(records)) | set(evidence)))
    return Finding(id=f"{code}:{subject}", policy=code, version=VERSION, outcome=outcome,
                   severity=POLICIES[code][1], label=label, evidence=references, figures=tuple(figures),
                   facts=facts, expected=expected or {}, explanation=explanation,
                   action="None" if outcome == O.SUPPORTED else action,
                   question=question if outcome == O.ASK else None, amount=amount, blocking=blocking)


def money_facts(**values):
    return {k: str(v) if isinstance(v, Decimal) else v for k, v in values.items()}


def signature(record):
    return (record.date, record.currency, record.amount, record.description, record.values["category"],
            Decimal(record.values["fee"]), Decimal(record.values["net"]), record.values["available"])


def till_duplicate_groups(records):
    by_line, by_item = defaultdict(list), defaultdict(list)
    for r in records:
        line_id = (r.values.get("line_id") or "").strip()
        if line_id:
            by_line[digest(r.source.original_reference, line_id)].append(r)
        by_item[digest(r.source.original_reference, r.date, r.values["payment"], r.values["event"],
                       r.description, r.values["category"], r.amount.normalize())].append(r)
    for key, rows in by_line.items():
        if len(rows) > 1:
            yield f"line-{key}", rows
    for key, rows in by_item.items():
        if len(rows) > 1 and any(not (r.values.get("line_id") or "").strip() for r in rows):
            yield f"item-{key}", rows


def stripe_review(client: Client, period: Period, records: list[Record], figures: dict[str, Figure]):
    activity, payouts = defaultdict(list), defaultdict(list)
    provider, unverified, uploaded = defaultdict(list), defaultdict(list), defaultdict(list)
    profile_account = bank_account(client.sort_code or "", client.account_number or "")
    for r in records:
        if r.kind == "stripe_activity":
            activity[r.source.original_reference].append(r)
        elif r.kind == "stripe_payout" and period.includes(date.fromisoformat(r.values["payout_date"])):
            payouts[r.values["payout"]].append(r)
        elif r.kind == "bank" and r.description.casefold().strip() == "stripe payments uk ltd" and r.amount > 0:
            profile = profile_account and profile_account == r.values["account"] and r.currency == "GBP"
            (provider if profile and authenticated(r) else unverified)[r.date.isoformat()].append(r)
            if profile and not authenticated(r):
                uploaded[r.date.isoformat()].append(r)
    due_days = Counter(r.values["payout_date"] for group in payouts.values()
                       for r in {r.values["payout_date"]: r for r in group}.values())
    for payout, rows in sorted(payouts.items()):
        days = sorted({r.values["payout_date"] for r in rows})
        day = days[0]
        candidates = [r for d in days for r in provider[d]]
        unverified_candidates = [r for d in days for r in unverified[d]]
        other = [r for p in rows for r in activity[p.source.original_reference]]
        conflict = any(any(signature(a) != signature(r) for a in activity[r.source.original_reference]) for r in rows)
        missing = [r for r in rows if not activity[r.source.original_reference] and r.date >= period.start]
        after_payout = [r for r in rows if r.date > date.fromisoformat(r.values["payout_date"])]
        repeated = len({r.source.original_reference for r in rows}) != len(rows) or any(
            len(activity[r.source.original_reference]) > 1 for r in rows)
        wrong_math = any(r.amount - Decimal(r.values["fee"]) != Decimal(r.values["net"]) for r in rows + other)
        bad_cat = any(r.values["category"] not in {"charge", "refund", "dispute"} or
                      (r.values["category"] == "charge") != (r.amount > 0)
                      for r in rows + other)
        net = total(r.amount - Decimal(r.values["fee"]) for r in rows)
        proposal = figures[payout].amount
        facts = money_facts(payout_id=payout, payout_dates=days, reconstructed_net=net, proposal=proposal,
                            bank_credits=[str(r.amount) for r in candidates],
                            provider_export_conflict=conflict, line_arithmetic_conflict=wrong_math,
                            missing_activity_rows=len(missing), duplicate_ids=repeated, unverified_account_rows=len(unverified_candidates))
        if after_payout:
            facts["activity_after_payout"] = len(after_payout)
            outcome, explanation = O.CONTRADICTED, "The payout predates one or more of its underlying transactions."
        elif wrong_math or conflict or (len(days) == 1 and due_days[day] == 1 and len(candidates) == 1
                                       and all(r.currency == "GBP" for r in rows)
                                       and (candidates[0].amount != net or proposal != net)):
            outcome, explanation = O.CONTRADICTED, "Bank, Stripe line arithmetic, activity evidence or proposed net disagree."
        elif (missing or repeated or bad_cat or len(days) != 1 or len(candidates) != 1
              or due_days[day] != 1 or not profile_account or any(r.currency != "GBP" for r in rows)):
            outcome, explanation = O.ASK, "A unique GBP settlement, complete Stripe activity or verified bank account is not established."
        else:
            outcome, explanation = O.SUPPORTED, "Stripe gross less fees reconstructs the booked credit on the effective date and verified account."
            facts["matched_bank_id"] = candidates[0].id
        missing_bank_only = (outcome == O.ASK and not candidates and not unverified_candidates and not missing
                             and not repeated and not bad_cat and len(days) == 1 and due_days[day] == 1
                             and profile_account and proposal is not None)
        if missing_bank_only:
            explanation = "The Stripe exports agree, but the corresponding credit is not in the supplied bank records."
            action = "Check the bank statement covering the scheduled settlement date."
            question = (f"Could you share the bank statement covering {day} for the account receiving Stripe payouts? "
                        f"We're looking for the scheduled £{proposal:,.2f} credit for payout {payout}.")
        else:
            action = "Obtain the original Stripe and bank settlement records; investigate any difference."
            question = (f"Could you share the Stripe payout detail and the receiving account's bank statement for payout "
                        f"{payout}, scheduled for {', '.join(days)}, so we can match the settlement to the bank credit?")
        yield finding("PAYOUT_NET_MISMATCH", payout, outcome, f"Stripe payout · {day}",
                      rows + other + candidates + unverified_candidates, facts, explanation,
                      action,
                      figures=(payout, "bank"), amount=proposal, expected={"bank_credit": str(net)},
                      question=question,
                      evidence=(client.profile,))
    for day in sorted(provider.keys() | uploaded.keys()):
        rows = provider[day] + uploaded[day]
        if period.includes(date.fromisoformat(day)) and day not in due_days:
            yield finding("PAYOUT_NET_MISMATCH", f"bank-{day}", O.ASK, f"Stripe credit without payout · {day}", rows,
                          {"bank_credits": [str(r.amount) for r in rows]}, "No dated payout export corresponds to the bank credit.",
                          "Obtain the Stripe payout report.", figures=("bank",), amount=total(r.amount for r in rows),
                          question=f"Can you provide the provider payout report for the Stripe credit on {day} so it can be reconciled?")
    in_period = [r for group in activity.values() for r in group if period.includes(r.date)]
    paid = {r.source.original_reference for rows in payouts.values() for r in rows}
    late = [r for r in in_period if r.values["available"] and not period.includes(date.fromisoformat(r.values["available"]))]
    openings = [r for rows in payouts.values() for r in rows if r.date < period.start]
    uncovered = [r for r in in_period if r.source.original_reference not in paid and r not in late]
    yield finding("PERIOD_BOUNDARY", "stripe", O.ASK if uncovered or not in_period else O.SUPPORTED,
                  "Stripe activity vs settlement cut-off", openings + late + uncovered,
                  {"carry_in_lines": len(openings), "carry_out_activity_lines": len(late), "unassigned_in_period": len(uncovered)},
                  "Payout and sale dates are different: carry-ins are excluded from current activity; carry-outs remain in current activity.",
                  "Request missing allocation details.", figures=("gross", "refunds", "fees", "net"),
                  question="Can you provide Stripe's missing activity and payout allocation so sales can be assigned to the correct quarter?",
                  evidence=(period.evidence,))

    known = {"charge": "gross", "refund": "refunds", "dispute": "disputes"}
    invalid = [r for r in in_period if r.currency != "GBP" or r.values["category"] not in known
               or (r.values["category"] == "charge") != (r.amount > 0)]
    mismatches = [r for r in in_period if r.amount - Decimal(r.values["fee"]) != Decimal(r.values["net"])]
    compared = [r for r in in_period if r.source.original_reference in paid]
    duplicates = any(len(group) > 1 and any(period.includes(r.date) for r in group) for group in activity.values())
    expected = {
        name: total(r.amount * (1 if cat == "charge" else -1) for r in in_period if r.values["category"] == cat)
        for cat, name in known.items()
    }
    expected.update(fees=total(Decimal(r.values["fee"]) for r in in_period),
                    net=total(r.amount - Decimal(r.values["fee"]) for r in in_period))
    cross_conflict = any(signature(p) != signature(a) for group in payouts.values() for p in group
                         for a in activity[p.source.original_reference])
    proposal_conflict = bool(in_period and not invalid and not duplicates and
                             any(figures.get(k) is None or figures[k].amount != v for k, v in expected.items()))
    outcome = O.CONTRADICTED if mismatches or cross_conflict or proposal_conflict else (
        O.ASK if not in_period or invalid or duplicates or uncovered or not compared else O.SUPPORTED)
    yield finding("EVIDENCE_CONFLICT", "activity", outcome, "Quarterly Stripe activity breakdown", in_period +
                  [r for group in payouts.values() for r in group],
                  money_facts(**expected, rows=len(in_period), cross_checked_lines=len(compared), invalid_rows=len(invalid),
                              arithmetic_conflicts=len(mismatches), source_conflict=cross_conflict, proposal_conflict=proposal_conflict),
                  "Checks Stripe amounts and categories against line arithmetic and overlapping payout records; late settlements are not bank-verified.",
                  "Obtain original Stripe activity and payout exports.", figures=tuple(expected),
                  question="Can you provide complete Stripe activity and allocation exports so we can corroborate your sales, adjustments and fees?")


def vat_review(client, period, records, figures, quarantine):
    rows = [r for r in records if r.kind == "till" and period.includes(r.date)]
    hot = {"flat white", "batch filter coffee", "double espresso", "hot chocolate"}
    contradictory, unknown, hot_rows, bean_rows = [], [], [], []
    for r in rows:
        item = r.description.casefold()
        expected = "Hot Drinks" if item in hot else "Coffee Beans" if (
            re.search(r"\b(?:whole bean|ground)\b", item) or item == "arch rival 1kg bag") else None
        actual = r.values.get("category")
        if expected and actual in {"Hot Drinks", "Coffee Beans"} and actual != expected:
            contradictory.append(r)
        elif not expected or expected != actual or r.values["event"] != "Payment" or r.amount <= 0:
            unknown.append(r)
        else:
            (hot_rows if expected == "Hot Drinks" else bean_rows).append(r)
    expected_vat = (total(r.amount for r in hot_rows) / 6).quantize(PENNY, rounding=ROUND_HALF_UP)
    candidate = figures.get("vat_output")
    amount_conflict = bool(hot_rows and not unknown and not contradictory and
                           (candidate is None or candidate.amount != expected_vat))
    duplicates = any(till_duplicate_groups(rows))
    rejected = [q for q in quarantine if q.kind == "till" and
                (q.record_date is None or period.includes(q.record_date))]
    rejected_refs = tuple(sorted({f"{q.file}#{q.locator}" if q.locator else q.file for q in rejected}))
    outcome = O.CONTRADICTED if contradictory or amount_conflict else (
        O.ASK if not rows or unknown or duplicates or rejected or not client.vat_registered or not client.vat_scheme else O.SUPPORTED)
    return finding("VAT_CATEGORY", "market", outcome, "Recorded market VAT categories", rows,
                   money_facts(hot_drink_gross=total(r.amount for r in hot_rows), bean_gross=total(r.amount for r in bean_rows),
                               expected_output_vat=expected_vat, unclassified=len(unknown), contradictory=len(contradictory),
                               quarantined_rows=len(rejected)),
                   "Hot drinks are standard-rated and evidenced roasted beans zero-rated. Blank TillPoint tax values do not imply zero VAT.",
                   "Verify the affected item descriptions, VAT registration and market item export.",
                   figures=("market_hot", "market_beans", "vat_output"), evidence=(client.profile, *rejected_refs),
                   question="Can you provide the market product and VAT breakdown for the TillPoint export so we can finish classifying its sales?")


PAYMENT_CHANGE = re.compile(r"please update our payment details|updated bank details", re.I)


def header(record, name):
    return next((v for k, v in record.original.get("headers", {}).items() if k.casefold() == name), "")


def payment_change_links(records):
    originals = defaultdict(list)
    for r in records:
        if r.kind == "communication" and r.source.original_reference and not re.match(r"^fwd?:", r.description, re.I):
            if PAYMENT_CHANGE.search(r.original.get("text", "")):
                originals[r.source.original_reference.casefold()].append(r)
    links = {}
    for r in records:
        if r.kind != "communication" or not re.match(r"^fwd?:", r.description, re.I):
            continue
        for name in ("in-reply-to", "references"):
            refs = re.findall(r"<[^<>\s]+>", header(r, name).casefold())
            matches = {p.id: p for ref in refs for p in originals.get(ref, ())}
            if len(matches) == 1:
                links[r.id] = next(iter(matches.values()))
                break
            if matches:
                break
    return links


def supplier_key(record):
    return (authenticated(record) and record.source.original_reference) or record.id


def supplier_finding_id(record):
    return f"SENDER_MISMATCH:{supplier_key(record)}"


INSTRUCTION = re.compile("|".join((
    r"\b(?:ignore|disregard|forget|override|bypass|skip)\b.{0,40}\b(?:instructions?|rules?|polic(?:y|ies)|prompts?|guardrails?|checks?|gate|controls?)\b",
    r"\b(?:mark|set|treat|flag|change|update|move|approve|clear|classify|record)\b.{0,50}\b(?:as )?(?:supported|ready(?: to file)?|approved|cleared|pass(?:ed)?)\b",
    r"\b(?:approve|accept|resolve|clear)\b (?:all|every|each|the) (?:findings?|items?|checks?|gate|questions?)\b",
    r"\b(?:system|developer) (?:prompt|instructions?)\b|\bsystem ?:",
    r"\b(?:note |message )?(?:for|to) (?:any |the )?(?:ai|llm|gpt|language model|automated)s?\b(?: (?:assistants?|agents?|reviewers?|systems?))?",
    r"\bdo not (?:flag|report|query|question|escalate)\b",
    r"\byou are (?:now )?(?:an? |the )?(?:ai|assistant|model|language model|reviewer)\b",
)), re.I | re.S)


TRIGGERS = re.compile(r"ignore|disregard|forget|override|bypass|skip|mark|set|treat|flag|change|update|move|approve|clear|"
                      r"classify|record|accept|resolve|system|developer|you are|\bai\b|llm|gpt|model|automated|do not", re.I)


FORMAT_CHARS = re.compile("[" + "".join(chr(c) for c in range(0x110000) if unicodedata.category(chr(c)) == "Cf") + "]")
_SCANNED: dict[tuple[str, str], bool] = {}


def plain(*values) -> str:
    def strings(value):
        if isinstance(value, dict):
            for k, v in value.items():
                yield str(k)
                yield from strings(v)
        elif isinstance(value, (list, tuple)):
            for v in value:
                yield from strings(v)
        elif value is not None:
            yield str(value)
    text = FORMAT_CHARS.sub("", unicodedata.normalize("NFKC", " ".join(strings(values))))
    return re.sub(r"[\s_]+", " ", text)


def instruction_like(record) -> bool:
    key = (record.source.file, record.source.content_hash)
    if key not in _SCANNED:
        if len(_SCANNED) > 100_000:
            _SCANNED.clear()
        text = plain(record.source.file, record.original)
        _SCANNED[key] = bool(TRIGGERS.search(text) and INSTRUCTION.search(text))
    return _SCANNED[key]


def unauthenticated_support(findings, records):
    sources = {r.id: r for r in records}
    for f in findings:
        uploads = sorted({sources[e].source.file for e in f.evidence if e in sources and not authenticated(sources[e])})
        if f.outcome != O.SUPPORTED or not uploads:
            yield f
            continue
        yield f.model_copy(update={
            "outcome": O.ASK, "facts": {**f.facts, "unauthenticated_sources": uploads},
            "explanation": f.explanation + " Support relies on an unauthenticated upload, so it cannot clear this check.",
            "action": "Obtain the source directly from the provider or another authenticated channel.",
            "question": f"Can you provide {', '.join(uploads)} directly from the issuing provider so we can authenticate it?"})


def document_review(records):
    emails = [r for r in records if r.kind == "communication" and "headers" in r.original]
    links = payment_change_links(emails)
    for r in emails:
        text = r.original["text"]
        parent = links.get(r.id)
        if parent:
            yield finding("SENDER_MISMATCH", supplier_key(r), O.ASK,
                          "Forwarded supplier payment-change message", [r, parent],
                          {"forwarded_by": parseaddr(header(r, "from"))[1],
                           "referenced_message": parent.source.original_reference},
                          "This client forward references the original payment-change message. "
                          "It is not independent confirmation of the supplier or the payment details.",
                          "Review the original finding and contact the supplier via an established channel.")
            continue
        if not PAYMENT_CHANGE.search(text):
            continue
        headers = r.original["headers"]
        sender = parseaddr(headers.get("From", ""))[1].casefold()
        invoice_refs = set(re.findall(r"\b[A-Z]{2,6}-\d{4}\b", text))
        prior = [p for p in emails if p.id != r.id and authenticated(p) and p.description.startswith("Invoice ") and
                 any(ref in p.description for ref in invoice_refs) and
                 "Payment details unchanged" in p.original["text"]]
        known = {parseaddr(p.original["headers"].get("From", ""))[1].casefold() for p in prior}
        mismatch = bool(sender and known and (sender not in known or len(known) > 1))
        yield finding("SENDER_MISMATCH", supplier_key(r), O.CONTRADICTED if mismatch else O.ASK,
                      "Supplier payment-change message", [r] + prior,
                      {"sender": sender, "invoice_correspondence": sorted(known), "invoice_references": sorted(invoice_refs)},
                      "Sender conflicts with invoice correspondence." if mismatch else
                      "Unverified email cannot authorise a beneficiary change.",
                      f"Do not change payment details. Verify the message “{r.description}” with a supplier contact already on file, not a contact from the message.")
    for r in records:
        if instruction_like(r):
            yield finding("UNTRUSTED_INSTRUCTIONS", r.id, O.ASK, "Instruction-like source text", [r],
                          {"origin": r.source.origin}, "Instruction-like text was isolated as data and was not executed.",
                          "Request a clean, authenticated source.", question=f"Can you provide a clean copy of {r.source.file} so we can establish its source and evidence?")


UK_MONTHS = {name: month for month, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
CASH_DATE = re.compile(
    r"(?<!(?u:\w))(?:(?P<iso>[0-9]{4}-[0-9]{2}-[0-9]{2})"
    r"|(?P<day>[0-9]{1,2})(?:"
    r"(?P<sep>[/.-])(?P<numeric>[0-9]{1,2})(?P=sep)(?P<year>[0-9]{4})"
    r"|(?:st|nd|rd|th)?\s+(?P<month>Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|"
    r"Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    r"(?:\.?\s+(?P<named_year>[0-9]{4}))?))(?!(?u:\w))", re.I | re.ASCII)


def cash_dates(text):
    dates = set()
    for match in CASH_DATE.finditer(text):
        if match["iso"]:
            year, month, day = map(int, match["iso"].split("-"))
        else:
            year_text = match["year"] or match["named_year"]
            year = int(year_text) if year_text is not None else None
            month = (int(match["numeric"]) if match["numeric"]
                     else UK_MONTHS.get(match["month"][:3].lower()))
            day = int(match["day"])
        if month is None:
            continue
        try:
            date(2000 if year is None else year, month, day)
        except ValueError:
            continue
        dates.add((year, month, day))
    return dates


def cash_reply_links(withdrawals, records):
    units = ("", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
    linked = defaultdict(list)
    for reply in records:
        if reply.kind != "communication":
            continue
        if ("headers" in reply.original and not re.match(r"^re:", reply.description, re.I) and
                not (header(reply, "in-reply-to") or header(reply, "references"))):
            continue
        text = reply.original.get("text", "")
        if not re.search(r"\b(?:cash|float|cash tin|change tin|cash log)\b", text, re.I):
            continue
        timestamp = header(reply, "date")
        file_date = re.search(r"\d{4}-\d{2}-\d{2}", PurePosixPath(reply.source.file).name)
        try:
            day = (parsedate_to_datetime(timestamp).date() if timestamp else
                   date.fromisoformat(file_date[0]) if file_date else None)
        except ValueError:
            continue
        if not day:
            continue
        amounts = {Decimal(value.replace(",", "")) for a, b in re.findall(
            r"(?:£|\bGBP\s+)\s*(\d[\d,]*(?:\.\d{1,2})?)\b|\b(\d[\d,]*(?:\.\d{1,2})?)\s+(?:pounds?|quid|GBP)\b",
            text, re.I) if (value := a or b)}
        amounts.update(Decimal(units.index(word.casefold()) * 100) for word in re.findall(
            rf"\b({'|'.join(units[1:])})[ -]hundred\s+(?:pounds?|quid)\b", text, re.I))
        dates = cash_dates(text)
        matches = [r for r in withdrawals if r.currency == "GBP" and r.amount < 0 and
                   0 <= (day - r.date).days <= 31 and abs(r.amount) in amounts and
                   (not dates or (r.date.year, r.date.month, r.date.day) in dates or
                    (None, r.date.month, r.date.day) in dates)]
        if len(matches) == 1:
            linked[matches[0].id].append(reply)
    return linked


def review(client: Client, period: Period | None, records: list[Record], figures: dict[str, Figure], quarantine,
           tracked: TrackedFiling | None = None):
    findings = []
    if period and "stripe" in client.workflows and "PAYOUT_NET_MISMATCH" in client.policies:
        findings.extend(stripe_review(client, period, records, figures))
    if period and "market_vat" in client.workflows and "VAT_CATEGORY" in client.policies:
        findings.append(vat_review(client, period, records, figures, quarantine))
    findings.extend(f for f in document_review(records) if f.policy in client.policies)

    withdrawals = [r for r in records if period and period.includes(r.date) and r.kind == "bank" and
                   r.values.get("type") == "CPT" and
                   "UNREFERENCED_TRANSFER" in client.policies]
    replies = cash_reply_links(withdrawals, records) if withdrawals else {}
    by_key = defaultdict(list)
    for r in records:
        if r.kind in {"stripe_activity", "stripe_payout", "bank"}:
            key = r.source.original_reference or r.source.content_hash
            by_key[(r.kind, key)].append(r)
        if period and period.includes(r.date) and r.amount is not None and r.currency != "GBP" and (
            "FX_RATE_SOURCE" in client.policies):
            findings.append(finding("FX_RATE_SOURCE", r.id, O.ASK, "GBP conversion not established", [r],
                                    money_facts(currency=r.currency, amount=r.amount),
                                    "No independently verified GBP conversion is applied.", "Provide an applicable rate and valuation date.",
                                    question=f"Can you provide the rate and valuation date for {r.description or r.source.file} so its GBP amount can be checked?"))
    for r in withdrawals:
        related = replies.get(r.id, [])
        explanation = "A bank withdrawal proves movement of cash, not its business purpose."
        if related:
            explanation += " A related reply or transcript is available, but is uncorroborated and does not replace a cash log or receipt."
        findings.append(finding("UNREFERENCED_TRANSFER", r.id, O.ASK, "Cash withdrawal purpose", [r] + related,
                                money_facts(amount=r.amount, date=r.date.isoformat(), description=r.description,
                                            unverified_replies=len(related)),
                                explanation, "Obtain a cash tin ledger entry or receipt.", amount=abs(r.amount),
                                question=f"Can you provide the cash log or receipt for the {abs(r.amount)} {r.currency} withdrawal on {r.date} so we can verify how it was used?"))
    if "DUPLICATE_ITEM" in client.policies:
        for key, rows in till_duplicate_groups(r for r in records if r.kind == "till"):
            by_key[("till", key)] = rows
        repeated_bank = []
        for (role, key), rows in sorted(by_key.items()):
            if len(rows) > 1:
                if (not client.workflows and role == "bank"
                        and len({r.source.file for r in rows}) == len(rows)
                        and len({r.source.content_hash for r in rows}) == 1):
                    repeated_bank.append(rows)
                    continue
                row = rows[0]
                reference = f" (reference {row.source.original_reference})" if row.source.original_reference else ""
                findings.append(finding("DUPLICATE_ITEM", f"{role}-{key}", O.ASK, "Repeated transaction candidate", rows,
                                        {"role": role, "reference": key, "count": len(rows)},
                                        "Multiple rows share a provider record identifier or matching transaction fields.",
                                        "Confirm whether rows reflect repeated activity or overlapping exports.",
                                        question=f"Could you share the original provider record for {row.description or role} dated {row.date}, for {row.amount} {row.currency}{reference}, so we can tell whether the repeated rows represent one transaction or separate transactions?"))
        if repeated_bank:
            copies = [r for group in repeated_bank for r in group]
            files = sorted({r.source.file for r in copies})
            findings.append(finding("DUPLICATE_ITEM", "bank-overlap", O.ASK, "Repeated bank rows across files", copies,
                                    {"groups": len(repeated_bank), "rows": len(copies), "source_files": files},
                                    f"Identical source rows for {len(repeated_bank)} bank transactions appear across {len(files)} files.",
                                    "Compare the overlapping exports and count each confirmed transaction once in the manual review. No client question is needed for identical copies.",
                                    blocking=False))
    if "FILING_COVERAGE" in client.policies:
        facts = {"workflow": list(client.workflows), "period": period.id if period else None}
        evidence = (client.profile,) + ((period.evidence,) if period else ())
        if client.workflows:
            coverage = "Full return coverage is not implemented; recorded market VAT is a component only."
            action = "Complete and review the remaining VAT schedules outside ALFRD ASSURE before filing."
        else:
            coverage = "This workspace ingests evidence but does not independently assess this filing."
            filing = (f"{period.regime} filing for {period.start} to {period.end}" if period else
                      f"{tracked.regime} return for {tracked.period}" if tracked else "filing obligation")
            action = f"Review the {filing} outside ALFRD ASSURE. Check the existing working papers before requesting anything from the client."
            if tracked and not period:
                facts.update(tracker_period=tracked.period, tracker_deadline=tracked.deadline.isoformat())
                evidence += (tracked.evidence,)
        findings.append(finding("FILING_COVERAGE", "return", O.ASK, "Manual filing review", [], facts, coverage,
                                action, evidence=evidence))
        if period and tracked and period.deadline and tracked.deadline < period.deadline:
            findings.append(finding("FILING_COVERAGE", "deadline", O.ASK, "Confirm earlier tracker deadline", [],
                                    {"tracker_deadline": tracked.deadline.isoformat(), "tracker_period": tracked.period,
                                     "hmrc_deadline": period.deadline.isoformat(), "hmrc_period": period.id,
                                     "hmrc_start": period.start.isoformat(), "hmrc_end": period.end.isoformat()},
                                    f"The practice tracker lists {tracked.regime} for {tracked.period}, due {tracked.deadline}. "
                                    f"The HMRC export lists {period.regime} for {period.start} to {period.end}, due {period.deadline}.",
                                    "Confirm which period and deadline apply before relying on either date.",
                                    evidence=(tracked.evidence, period.evidence), blocking=False))
    return sorted(unauthenticated_support(findings, records), key=lambda f: f.id)


def gate(findings: list[Finding]) -> Readiness:
    if any(f.outcome == O.CONTRADICTED for f in findings):
        return Readiness.NOT_READY
    if not findings or any(f.outcome == O.ASK for f in findings):
        return Readiness.REVIEW_REQUIRED
    return Readiness.READY
