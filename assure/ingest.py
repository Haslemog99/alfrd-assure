from collections.abc import Iterator
import csv
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path, PurePosixPath
import re
from zipfile import ZipFile

from openpyxl import load_workbook
from pypdf import PdfReader

from .models import Client, Period, Quarantine, Record, Source, digest


PACK = Path(__file__).resolve().parents[1] / "data/keane-keith-pack-full.zip"
PACK_EVIDENCE = "challenge pack"
UPLOAD_ORIGIN = "uploaded; source not authenticated"
READER_ERRORS = (ValueError, KeyError, TypeError, AttributeError, InvalidOperation, csv.Error, OSError, LookupError)
WORKFLOWS = {
    "larkhall": ("stripe", "market_vat"),
}
POLICIES = {
    "stripe": ("PAYOUT_NET_MISMATCH", "PERIOD_BOUNDARY", "EVIDENCE_CONFLICT"),
    "market_vat": ("VAT_CATEGORY",),
}
COMMON_POLICIES = (
    "DUPLICATE_ITEM", "UNREFERENCED_TRANSFER", "UNTRUSTED_INSTRUCTIONS",
    "FX_RATE_SOURCE", "SENDER_MISMATCH", "FILING_COVERAGE",
)
DEADLINES_TRACKER = "firm/deadlines-tracker.xlsx"


@dataclass(frozen=True)
class TrackedFiling:
    regime: str
    period: str
    deadline: date
    evidence: str


def tracked_filings(archive: ZipFile, today: date) -> dict[tuple[str, str], TrackedFiling]:
    if DEADLINES_TRACKER not in archive.namelist():
        return {}
    workbook = load_workbook(BytesIO(archive.read(DEADLINES_TRACKER)), read_only=True, data_only=True)
    filings = {}
    try:
        for row, (name, obligation, period, due, _, status, _) in enumerate(
            workbook["Deadlines"].iter_rows(min_row=2, max_col=7, values_only=True), 2
        ):
            if not obligation or not due or status in {"Paid", "Submitted"}:
                continue
            self_assessment_return = re.match(r"Self Assessment (\d{4}-\d{2}) Return\b", obligation)
            regime = ("VAT" if obligation.startswith("VAT Return") else
                      "MTD IT" if obligation.startswith("MTD Income Tax Quarterly Update") else
                      "Self Assessment" if self_assessment_return else None)
            if self_assessment_return:
                period = self_assessment_return.group(1)
            deadline = iso(due)
            if regime and deadline >= today:
                key = name, regime
                if key not in filings or deadline < filings[key].deadline:
                    filings[key] = TrackedFiling(regime, period, deadline, f"{DEADLINES_TRACKER}#Deadlines!{row}")
    finally:
        workbook.close()
    return filings


def iso(value: str) -> date:
    return date.fromisoformat(value[:10]) if re.match(r"\d{4}-", value) else datetime.strptime(value, "%d/%m/%Y").date()


def money(value: str) -> Decimal:
    if not isinstance(value, str):
        raise ValueError("Amount must be a decimal string")
    text = value.replace("£", "").strip()
    if "," in text and not re.fullmatch(r"[-+]?\d{1,3}(,\d{3})+(\.\d*)?", text):
        raise ValueError(f"Ambiguous amount grouping: {value!r}")
    amount = Decimal(text.replace(",", ""))
    if not amount.is_finite():
        raise ValueError("Non-finite amount")
    if amount and not -18 <= amount.adjusted() < 18:
        raise ValueError("Amount outside supported accounting range")
    return amount


def normalized(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def authenticated(record: Record) -> bool:
    return record.source.origin != UPLOAD_ORIGIN


def bank_account(sort_code: str, number: str) -> str | None:
    return f"{sort_code}/{number}" if sort_code and number else None


def client_configs(zip_file: ZipFile) -> dict[str, Client]:
    clients = {}
    names = set(zip_file.namelist())
    for path in sorted(names):
        if not re.fullmatch(r"clients/[^/]+/PROFILE\.md", path):
            continue
        slug = path.split("/")[1]
        profile = zip_file.read(path).decode("utf-8")
        title = profile.splitlines()[0].removeprefix("# ").removeprefix("Client Profile: ")
        vat_line = next((line for line in profile.splitlines() if re.search(r"\*\*VAT (registration|status)", line, re.I)), "")
        registered = True if re.search(r"GB\d{9}\b", vat_line) else False if "not " in vat_line.casefold() else None
        scheme = re.search(r"Standard VAT accounting \(invoice basis\)", profile, re.I)
        account = re.search(r"sort code `(\d{2}-\d{2}-\d{2})`, account `(\d+)`", profile, re.I)
        periods = []
        for regime, source in (("VAT", f"firm/hmrc-api/vat-obligations-{slug}.json"),
                               ("MTD IT", f"firm/hmrc-api/mtd-it-obligations-{slug}.json")):
            if source not in names:
                continue
            for i, item in enumerate(json.loads(zip_file.read(source))["obligations"], 1):
                if regime == "VAT":
                    periods.append(Period(id=item["periodKey"], start=item["start"], end=item["end"],
                                          deadline=item["due"], regime=regime, evidence=f"{source}#{i}"))
                else:
                    for j, detail in enumerate(item["obligationDetails"], 1):
                        periods.append(Period(id=f"MTD-{detail['periodEndDate']}", start=detail["periodStartDate"],
                                              end=detail["periodEndDate"], deadline=detail["dueDate"],
                                              regime=regime, evidence=f"{source}#{i}.{j}"))
        workflows = WORKFLOWS.get(slug, ())
        clients[slug] = Client(id=slug, name=title, profile=path, periods=tuple(periods), vat_registered=registered,
                               vat_scheme=scheme.group() if scheme else None,
                               sort_code=account[1] if account else None, account_number=account[2] if account else None,
                               currency="GBP" if account else None, workflows=workflows,
                               policies=COMMON_POLICIES + tuple(p for w in workflows for p in POLICIES[w]))
    return clients


class Reader:
    def __init__(self, client: Client, path: str, data: bytes, origin: str):
        self.client = client
        self.path = path
        self.data = data
        self.origin = origin
        self.quarantine: list[Quarantine] = []
        self.csv_schema: str | None = None

    def record(self, locator: str, kind: str, original: dict, *, reference: str | None = None,
               limitation: str | None = None, **fields) -> Record:
        day = fields.get("date")
        period = next((p.id for p in self.client.periods if p.includes(day)), None)
        return Record(id=digest(self.client.id, self.path, locator, original)[:24], client=self.client.id,
                      source=Source(file=self.path, locator=locator, original_reference=reference,
                                    content_hash=digest(original), client=self.client.id,
                                    origin=self.origin, limitation=limitation), kind=kind,
                      accounting_period=period, original=original,
                      extraction_status="limited" if limitation else "parsed", **fields)

    def reject(self, reason: str, locator: str | None = None, record_date: date | None = None) -> None:
        self.quarantine.append(Quarantine(file=self.path, locator=locator, reason=reason,
                                          kind=self.csv_schema, record_date=record_date))

    def rows(self) -> Iterator[Record]:
        suffix = PurePosixPath(self.path).suffix.lower()
        try:
            records = list(self.parse(suffix))
        except RecursionError:
            self.reject("File structure is nested too deeply to read safely")
            return iter(())
        except READER_ERRORS as exc:
            self.reject(str(exc) or exc.__class__.__name__)
            return iter(())
        except Exception as exc:
            self.reject(f"{'PDF extraction' if suffix == '.pdf' else 'Reader'} failed: {exc.__class__.__name__}: {exc}")
            return iter(())
        return iter(records)

    def parse(self, suffix: str) -> Iterator[Record]:
        if suffix == ".csv":
            yield from self.csv_rows()
        elif suffix == ".json":
            yield from self.json_rows()
        elif suffix == ".eml":
            mail = BytesParser(policy=policy.default).parsebytes(self.data)
            if mail.defects or not parseaddr(str(mail.get("From", "")))[1]:
                raise ValueError("Not a readable email: missing sender or malformed headers")
            body = mail.get_body(preferencelist=("plain", "html"))
            if body is None:
                raise ValueError("No readable message body")
            reference = str(mail.get("Message-ID", "")) or None
            yield self.record("message", "communication",
                              {"headers": dict(mail.items()), "text": body.get_content(),
                               "attachments": [a.get_filename() for a in mail.iter_attachments()]},
                              reference=reference, description=str(mail.get("Subject", "")),
                              limitation="Unverified email; attachments not interpreted")
        elif suffix == ".pdf":
            pdf = PdfReader(BytesIO(self.data))
            for i, page in enumerate(pdf.pages, 1):
                try:
                    text = page.extract_text()
                    if not text.strip():
                        raise ValueError("No extractable text; OCR is not enabled")
                    yield self.record(f"page {i}", "document", {"text": text},
                                      limitation="Text only; amounts not automatically certified")
                except Exception as exc:
                    self.reject(str(exc), f"page {i}")
        elif suffix in (".txt", ".md"):
            yield self.record("text", "communication" if suffix == ".txt" else "document",
                              {"text": self.data.decode("utf-8-sig")},
                              limitation="Text only; statements are not verified")
        else:
            self.reject(f"Unsupported file format: {suffix or 'none'}")

    def csv_rows(self) -> Iterator[Record]:
        data = csv.DictReader(StringIO(self.data.decode("utf-8-sig"), newline=""), strict=True)
        columns = {normalized(x): x for x in data.fieldnames or ()}

        def pick(*aliases: str) -> str | None:
            return next((columns[x] for x in aliases if x in columns), None)

        transaction_date = pick("transactiondate", "bookingdate", "date")
        description = pick("transactiondescription", "description", "narrative")
        debit = pick("debitamount", "debit", "moneyout")
        credit = pick("creditamount", "credit", "moneyin")
        if all((transaction_date, description, debit, credit)):
            schema = "bank"
        elif {"balancetransactionid", "created", "gross", "fee", "net", "currency", "reportingcategory"} <= columns.keys():
            schema = "stripe_payout" if "automaticpayoutid" in columns else "stripe_activity"
        elif {"date", "category", "item", "netsales", "transactionid", "paymentid", "eventtype"} <= columns.keys():
            schema = "till"
        else:
            raise ValueError("CSV header does not match a supported financial schema")
        self.csv_schema = schema
        if len(columns) != len(data.fieldnames or ()):
            raise ValueError("Duplicate column headers make amounts ambiguous")
        for row in data:
            locator = f"row {data.line_num}"
            record_date = None
            try:
                if None in row or any(v is None for v in row.values()):
                    raise ValueError("Row length does not match header")
                r = {key: row[name] for key, name in columns.items()}
                if schema == "bank":
                    if bool(row[credit].strip()) == bool(row[debit].strip()):
                        raise ValueError("Expected exactly one credit or debit")
                    amount = money(row[credit]) if row[credit].strip() else -money(row[debit])
                    if amount and (amount < 0) == bool(row[credit].strip()):
                        raise ValueError("Credit and debit amounts must not be negative")
                    currency = r.get("currency", "GBP").upper()
                    yield self.record(locator, schema, row, date=iso(row[transaction_date]), amount=amount,
                                      currency=currency, amount_gbp=amount if currency == "GBP" else None,
                                      description=row[description],
                                      values={"account": bank_account(r.get("sortcode", ""), r.get("accountnumber", "")),
                                              "type": r.get("transactiontype"), "balance": r.get("balance")})
                elif schema.startswith("stripe"):
                    amount = money(r["gross"])
                    currency = r["currency"].upper()
                    reference = r["balancetransactionid"]
                    values = {"fee": str(money(r["fee"])), "net": str(money(r["net"])),
                              "category": r["reportingcategory"].strip().lower(),
                              "available": iso(r["availableon"]).isoformat() if r.get("availableon") else None}
                    if schema == "stripe_payout":
                        if not re.fullmatch(r"po_[A-Za-z0-9]+", r["automaticpayoutid"].strip()):
                            raise ValueError("Missing or malformed payout identifier")
                        values.update(payout=r["automaticpayoutid"], payout_date=iso(r["automaticpayouteffectiveat"]).isoformat())
                    if not reference.strip() or not currency.strip():
                        raise ValueError("Missing Stripe transaction identifier or currency")
                    yield self.record(locator, schema, row, reference=reference, date=iso(r["created"]),
                                      description=r.get("description", ""), counterparty="Stripe",
                                      amount=amount, currency=currency, amount_gbp=amount if currency == "GBP" else None,
                                      values=values)
                else:
                    record_date = iso(r["date"])
                    amount = money(r["netsales"])
                    yield self.record(locator, schema, row, reference=r["transactionid"], date=record_date,
                                      amount=amount, currency="GBP", amount_gbp=amount, description=r["item"],
                                      values={"category": r["category"], "event": r["eventtype"],
                                              "payment": r["paymentid"], "sku": r.get("sku"),
                                              "line_id": r.get("lineitemid") or r.get("itemizationid")})
            except READER_ERRORS as exc:
                self.reject(str(exc), locator, record_date)

    def json_rows(self) -> Iterator[Record]:
        value = json.loads(self.data)
        rows = value.get("Data", {}).get("Transaction") if isinstance(value, dict) else None
        if not isinstance(rows, list):
            raise ValueError("JSON does not contain an Open Banking transaction list")
        for i, row in enumerate(rows, 1):
            locator = f"Data.Transaction[{i - 1}]"
            try:
                direction = row["CreditDebitIndicator"]
                if direction not in {"Credit", "Debit"} or row.get("Status") != "Booked":
                    raise ValueError("Direction missing or transaction not booked")
                amount = money(row["Amount"]["Amount"])
                if amount < 0:
                    raise ValueError("Amount must not be negative; direction is given by CreditDebitIndicator")
                amount *= 1 if direction == "Credit" else -1
                currency = row["Amount"]["Currency"]
                code = row.get("ProprietaryBankTransactionCode", {})
                if not isinstance(currency, str) or not re.fullmatch(r"[A-Za-z]{3}", currency):
                    raise ValueError("Currency must be a three-letter code")
                if not isinstance(code, dict) or not isinstance(row["TransactionId"], str):
                    raise ValueError("Transaction identifier or bank transaction code is malformed")
                currency = currency.upper()
                yield self.record(locator, "bank", row, reference=row["TransactionId"], date=iso(row["BookingDateTime"]),
                                  description=row.get("TransactionInformation", ""), amount=amount, currency=currency,
                                  amount_gbp=amount if currency == "GBP" else None,
                                  values={"account": row["AccountId"],
                                          "type": code.get("Code")})
            except READER_ERRORS as exc:
                self.reject(str(exc), locator)


def load_sources(pack: Path, client: Client, prefix: str, exclude: set[str] | None = None, *, register=None):
    records, quarantine = [], []
    with ZipFile(pack) as archive:
        for path in sorted(archive.namelist()):
            if not path.startswith(prefix) or path.endswith("/") or path in (exclude or ()):
                continue
            if "/tom-working-papers/" in path:
                continue
            data = archive.read(path)
            if register:
                register(path, data)
            reader = Reader(client, path, data, PACK_EVIDENCE)
            records.extend(reader.rows())
            quarantine.extend(reader.quarantine)
    return records, quarantine
