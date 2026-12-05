from datetime import date as Date, datetime, timezone
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
import json
from typing import Any

from pydantic import BaseModel, Field


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def digest(*values: Any) -> str:
    return sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()


class Outcome(StrEnum):
    SUPPORTED = "SUPPORTED"
    CONTRADICTED = "CONTRADICTED"
    ASK = "ASK"


class Readiness(StrEnum):
    READY = "READY"
    NOT_READY = "NOT_READY"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"


class Source(BaseModel):
    file: str
    locator: str
    original_reference: str | None = None
    extracted_at: datetime = Field(default_factory=utcnow)
    content_hash: str
    client: str
    origin: str
    limitation: str | None = None


class Record(BaseModel):
    id: str
    client: str
    source: Source
    kind: str
    date: Date | None = None
    accounting_period: str | None = None
    description: str = ""
    counterparty: str | None = None
    amount: Decimal | None = None
    currency: str | None = None
    amount_gbp: Decimal | None = None
    related_documents: tuple[str, ...] = ()
    extraction_status: str = "parsed"
    original: dict[str, Any]
    values: dict[str, Any] = Field(default_factory=dict)


class Quarantine(BaseModel):
    file: str
    locator: str | None = None
    reason: str
    kind: str | None = None
    record_date: Date | None = None


class Period(BaseModel):
    id: str
    start: Date
    end: Date
    deadline: Date | None = None
    regime: str
    evidence: str

    def includes(self, value: Date | None) -> bool:
        return value is not None and self.start <= value <= self.end


class Client(BaseModel):
    id: str
    name: str
    profile: str
    periods: tuple[Period, ...] = ()
    vat_registered: bool | None = None
    vat_scheme: str | None = None
    sort_code: str | None = None
    account_number: str | None = None
    workflows: tuple[str, ...] = ()
    policies: tuple[str, ...] = ()
    currency: str | None = None


class Figure(BaseModel):
    id: str
    label: str
    amount: Decimal | None
    currency: str = "GBP"
    evidence: tuple[str, ...]
    derivation: str
    scope: str


class Finding(BaseModel):
    id: str
    policy: str
    version: str
    outcome: Outcome
    severity: str
    label: str
    facts: dict[str, Any]
    expected: dict[str, Any] = Field(default_factory=dict)
    evidence: tuple[str, ...]
    figures: tuple[str, ...] = ()
    explanation: str
    action: str
    question: str | None = None
    amount: Decimal | None = None
    blocking: bool = True
