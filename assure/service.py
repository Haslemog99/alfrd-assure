from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import json
import logging
from pathlib import Path
from threading import RLock
from uuid import uuid4
from zipfile import ZipFile

import networkx as nx

from .graph import build_graph, trace
from .ingest import PACK, Reader, TrackedFiling, client_configs, load_sources, tracked_filings
from .models import Client, Figure, Finding, Outcome, Period, Quarantine, Record, utcnow
from .prepare import prepare
from .review import POLICIES, gate, review


LOG = logging.getLogger(__name__)
DEMO_DATE = date(2026, 12, 5)
DEMO_BANK = "clients/larkhall/bank/2026-11.csv"


def active_period(client: Client, today: date = DEMO_DATE) -> Period | None:
    open_periods = [p for p in client.periods if p.deadline and p.start <= today <= p.deadline]
    return min(open_periods, key=lambda p: p.deadline, default=None)


@dataclass
class Snapshot:
    client: Client
    period: Period | None
    records: list[Record]
    quarantine: list[Quarantine]
    figures: dict[str, Figure]
    findings: list[Finding]
    tracked_filing: TrackedFiling | None = None
    graph: nx.MultiDiGraph | None = None

    def summary(self):
        return {"client": self.client.id, "name": self.client.name, "period": self.period,
                "tracked_filing": self.tracked_filing,
                "filing_status": gate(self.findings), "records": len(self.records),
                "quarantine_count": len(self.quarantine), "workflow": "Partial filing" if self.client.workflows else "Ingestion only",
                "open_count": sum(f.outcome != Outcome.SUPPORTED for f in self.findings)}


def assess(client, period, records, quarantine, tracked=None):
    sorted_records = sorted(records, key=lambda r: (r.source.file, r.source.locator, r.id))
    figures = prepare(client, period, sorted_records)
    findings = review(client, period, sorted_records, figures, quarantine, tracked)
    return Snapshot(client, period, sorted_records, quarantine, figures, findings, tracked)


def changes(before: Snapshot, after: Snapshot, new: list[Record]):
    new_ids = {r.id for r in new}
    changed, unchanged = [], []
    for key in sorted(set(before.figures) | set(after.figures)):
        a, b = before.figures.get(key), after.figures.get(key)
        item = {"id": key, "label": (b or a).label,
                "previous": str(a.amount) if a and a.amount is not None else None,
                "current": str(b.amount) if b and b.amount is not None else None,
                "previous_evidence": a.evidence if a else (), "new_evidence": b.evidence if b else ()}
        if a != b:
            item["reason"] = (b or a).derivation
            changed.append(item)
        else:
            item["reason"] = "New source rows do not change this derivation."
            unchanged.append(item)
    old_findings = {f.id: f for f in before.findings}
    new_findings = {f.id: f for f in after.findings}
    updated = []
    for key in sorted(old_findings.keys() | new_findings.keys()):
        a, b = old_findings.get(key), new_findings.get(key)
        if a == b:
            continue
        old_outcome, new_outcome = a.outcome if a else None, b.outcome if b else None
        old_open = old_outcome in {Outcome.ASK, Outcome.CONTRADICTED}
        new_open = new_outcome in {Outcome.ASK, Outcome.CONTRADICTED}
        updated.append({"id": key, "label": (b or a).label, "previous": old_outcome, "current": new_outcome,
                        "opened": new_open and not old_open, "resolved": old_open and not new_open,
                        "previous_evidence": a.evidence if a else (), "new_evidence": b.evidence if b else (),
                        "reason": b.explanation if b else "The finding no longer applies to current source records."})
    affected = set()
    if after.graph:
        for node in new_ids & set(after.graph):
            affected.update(nx.ancestors(after.graph, node))
    return {"new_records": len(new), "changed": changed, "unchanged": unchanged, "findings": updated,
            "direct_dependencies": sorted(n for n in affected if n.startswith("figure:") or n in new_findings),
            "source_files": sorted({r.source.file for r in new}), "previous_status": gate(before.findings),
            "current_status": gate(after.findings)}


def queue(snapshots):
    entries = []
    for snap in snapshots:
        for f in snap.findings:
            if f.outcome == Outcome.SUPPORTED:
                continue
            period = snap.period
            tracked = snap.tracked_filing
            deadline = period.deadline if period else None
            if tracked and (f.id == "FILING_COVERAGE:deadline" or (not period and f.id == "FILING_COVERAGE:return")):
                deadline = tracked.deadline
                due = f"{tracked.regime} tracker date {deadline} · Confirm with filing records"
            elif deadline:
                due = f"{period.regime} obligation due {deadline} (HMRC export)"
            else:
                due = "No filing deadline linked to this item"
            key = (deadline or date.max, 0 if f.outcome == Outcome.CONTRADICTED else 1,
                   f.amount is None, -abs(f.amount or Decimal(0)), not f.blocking, snap.client.id, f.id)
            reason = due
            if f.amount is not None:
                amount_label = ("Scheduled settlement" if "payout_id" in f.facts else
                                "Observed bank credit" if "bank_credits" in f.facts else "Amount referenced")
                reason += f" · {amount_label} £{abs(f.amount):,.2f}"
            if f.blocking and snap.client.workflows:
                reason += " · Filing blocker"
            entries.append((key, {"client": snap.client.id, "name": snap.client.name, "period": period,
                                  "finding": f, "reason": reason}))
    return [{"rank": i, **item} for i, (_, item) in enumerate(sorted(entries, key=lambda e: e[0]), 1)]


class Assurance:
    def __init__(self, directory: Path, pack: Path = PACK):
        self.directory = directory
        self.pack = pack
        self.lock = RLock()
        directory.mkdir(parents=True, exist_ok=True)
        self.log = directory / "decisions.jsonl"
        self.uploads = directory / "evidence"
        self.uploads.mkdir(exist_ok=True)
        self.events = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        with ZipFile(pack) as archive:
            self.clients = client_configs(archive)
            self.tracked_filings = tracked_filings(archive, DEMO_DATE)
        self.snapshots = {}
        self.latest_impact = {}
        for slug, client in self.clients.items():
            excluded = {DEMO_BANK} if slug == "larkhall" else set()
            records, quarantine = load_sources(pack, client, f"clients/{slug}/", excluded)
            loaded = self.loaded(slug)
            for path in sorted(loaded):
                if path == DEMO_BANK or path.startswith(f"this-week/{slug}/"):
                    with ZipFile(self.pack) as archive:
                        data = archive.read(path)
                    origin = "challenge pack"
                else:
                    data = (self.uploads / loaded[path]["upload_key"]).read_bytes()
                    origin = "uploaded; source not authenticated"
                reader = Reader(client, path, data, origin)
                records.extend(reader.rows())
                quarantine.extend(reader.quarantine)
            self.evaluate(client, records, quarantine)

    def loaded(self, client):
        return {event["path"]: event for event in self.events
                if event["client"] == client and event["type"] == "evidence"}

    def append(self, event):
        payload = {"timestamp": utcnow().isoformat(), **event}
        with self.log.open("a", encoding="utf-8") as file:
            file.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
        self.events.append(payload)
        LOG.info("assurance_event type=%s client=%s event=%s", event["type"], event["client"],
                 event.get("decision_id", event.get("path")))

    def decisions(self, slug):
        return [event for event in self.events if event["client"] == slug and event["type"] == "decision"]

    def evaluate(self, client, records, quarantine, *, force_id=None):
        period = active_period(client)
        tracked = self.tracked_filings.get((client.name, period.regime if period else "Self Assessment"))
        if period and tracked and period.deadline and tracked.deadline >= period.deadline:
            tracked = None
        snapshot = assess(client, period, records, quarantine, tracked)
        decisions = self.decisions(client.id)
        previous = {e["finding_id"]: e for e in decisions}
        current = {f.id for f in snapshot.findings}
        for finding_id in sorted(previous.keys() - current):
            prior = previous[finding_id]
            if prior.get("status") == "withdrawn":
                continue
            self.append({"type": "decision", "decision_id": uuid4().hex, "client": client.id,
                         "period": prior["period"], "finding_id": finding_id, "policy": prior["policy"],
                         "version": prior["version"], "outcome": None, "status": "withdrawn", "actor": "engine",
                         "finding": prior["finding"], "previous": prior["decision_id"],
                         "note": "The finding no longer applies to current source records."})
        for f in snapshot.findings:
            prior = previous.get(f.id)
            payload = f.model_dump(mode="json")
            if prior and prior["actor"] == "engine" and prior.get("status") != "withdrawn" and (
                prior["finding"] == payload and force_id != f.id
            ):
                continue
            self.append({"type": "decision", "decision_id": uuid4().hex, "client": client.id,
                         "period": snapshot.period.id if snapshot.period else None, "finding_id": f.id,
                         "policy": f.policy, "version": f.version, "outcome": f.outcome,
                         "actor": "engine", "finding": payload, "previous": prior["decision_id"] if prior else None})
        snapshot.graph = build_graph(client, snapshot.period, records, snapshot.figures, snapshot.findings, self.decisions(client.id))
        self.snapshots[client.id] = snapshot
        return snapshot

    def add(self, slug, sources):
        before = self.snapshots[slug]
        records, quarantine = [], []
        loaded = self.loaded(slug)
        for path, data, origin, key in sources:
            if path in loaded:
                continue
            reader = Reader(before.client, path, data, origin)
            records.extend(reader.rows())
            quarantine.extend(reader.quarantine)
            if key:
                (self.uploads / key).write_bytes(data)
            self.append({"type": "evidence", "client": slug, "path": path, "upload_key": key, "origin": origin})
        after = self.evaluate(before.client, before.records + records, before.quarantine + quarantine)
        impact = changes(before, after, records)
        impact["quarantine"] = [q.model_dump() for q in quarantine]
        self.latest_impact[slug] = impact
        return impact

    def fixture(self, slug, batch):
        with ZipFile(self.pack) as archive:
            if batch == "bank" and slug == "larkhall":
                paths = [DEMO_BANK]
            elif batch == "this-week":
                paths = sorted(path for path in archive.namelist()
                               if path.startswith(f"this-week/{slug}/") and not path.endswith("/"))
            else:
                raise KeyError(batch)
            return self.add(slug, [(p, archive.read(p), "challenge pack", None) for p in paths])

    def human(self, slug, finding_id, action, note):
        before = self.snapshots[slug]
        finding = next((f for f in before.findings if f.id == finding_id), None)
        if not finding:
            raise KeyError(finding_id)
        prior = next(e for e in reversed(self.decisions(slug)) if e["finding_id"] == finding_id)
        self.append({"type": "decision", "decision_id": uuid4().hex, "client": slug,
                     "period": before.period.id if before.period else None, "finding_id": finding_id,
                     "policy": finding.policy, "version": finding.version, "outcome": finding.outcome, "actor": "human",
                     "action": action, "note": note, "finding": finding.model_dump(mode="json"),
                     "previous": prior["decision_id"]})
        after = self.evaluate(before.client, before.records, before.quarantine, force_id=finding_id)
        return changes(before, after, [])

    def trace(self, slug, node):
        snapshot = self.snapshots[slug]
        figure = snapshot.figures.get(node)
        findings = [f for f in snapshot.findings if f.id == node or (figure and node in f.figures)]
        if not figure and not findings:
            raise KeyError(node)
        ids = set(figure.evidence if figure else ())
        ids.update(ref for finding in findings for ref in finding.evidence)
        return {"figure": figure, "findings": findings,
                "records": [r for r in snapshot.records if r.id in ids],
                "configuration_refs": sorted(ids - {r.id for r in snapshot.records}),
                "policies": {f.policy: POLICIES[f.policy] for f in findings},
                "relationships": trace(snapshot.graph, f"figure:{node}" if figure else node)}
