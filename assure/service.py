from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
import logging
from pathlib import Path
from threading import RLock
from uuid import uuid4
from zipfile import ZipFile

import networkx as nx

from .graph import build_graph, trace
from .ingest import PACK, PACK_EVIDENCE, UPLOAD_ORIGIN, Reader, TrackedFiling, client_configs, load_sources, tracked_filings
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


def evidence_delta(before, after, files):
    added, removed = sorted(set(after) - set(before)), sorted(set(before) - set(after))
    parts = []
    for verb, group in (("added", added), ("removed", removed)):
        if group:
            by_file = Counter(files.get(e, e) for e in group)
            parts.append(f"{len(group)} evidence item(s) {verb}: " + ", ".join(f"{n} from {f}" for f, n in sorted(by_file.items())))
    return "; ".join(parts) + "." if parts else "Evidence unchanged; the derived value or assessment changed."


def changes(before: Snapshot, after: Snapshot, new: list[Record]):
    new_ids = {r.id for r in new}
    files = {r.id: r.source.file for r in before.records + after.records}
    changed, unchanged = [], []
    for key in sorted(set(before.figures) | set(after.figures)):
        a, b = before.figures.get(key), after.figures.get(key)
        item = {"id": key, "label": (b or a).label,
                "previous": str(a.amount) if a and a.amount is not None else None,
                "current": str(b.amount) if b and b.amount is not None else None,
                "previous_evidence": a.evidence if a else (), "new_evidence": b.evidence if b else ()}
        if a != b:
            item["reason"] = f"{(b or a).derivation} {evidence_delta(item['previous_evidence'], item['new_evidence'], files)}"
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
                        "reason": (f"{old_outcome or 'New'} -> {new_outcome}. " if old_outcome != new_outcome else "") +
                                  (b.explanation if b else "The finding no longer applies to current source records.") + " " +
                                  evidence_delta(a.evidence if a else (), b.evidence if b else (), files)})
    affected = set()
    if after.graph:
        for node in new_ids & set(after.graph):
            affected.update(nx.ancestors(after.graph, node))
    refs = {ref for item in changed + unchanged + updated
            for key in ("previous_evidence", "new_evidence") for ref in item[key]}
    label = lambda r: f"{r.description or r.kind} · {r.source.file} · {r.source.locator}"
    labels = {r.id: label(r) for r in after.records if r.id in refs}
    removed = {r.id: label(r) for r in before.records if r.id in refs and r.id not in labels}
    return {"new_records": len(new), "changed": changed, "unchanged": unchanged, "findings": updated,
            "record_labels": labels, "removed_record_labels": removed,
            "direct_dependencies": sorted(n for n in affected if n.startswith("figure:") or n in new_findings),
            "source_files": sorted({r.source.file for r in new}), "previous_status": gate(before.findings),
            "current_status": gate(after.findings)}


def superseded(path, trusted):
    return Quarantine(file=path, reason=f"Unauthenticated copy of {trusted}; superseded by the authenticated source")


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
        self.events = [json.loads(line) for line in self.log.read_text(encoding="utf-8").split("\n") if line] if self.log.exists() else []
        with ZipFile(pack) as archive:
            self.clients = client_configs(archive)
            self.tracked_filings = tracked_filings(archive, DEMO_DATE)
        self.snapshots = {}
        self.latest_impact = {}
        self.sources = {}
        self.source_hashes = {}
        self.source_aliases = {}
        for slug, client in self.clients.items():
            self.sources[slug] = {}
            self.source_hashes[slug] = {}
            self.source_aliases[slug] = {}
            excluded = {DEMO_BANK} if slug == "larkhall" else set()
            records, quarantine = load_sources(
                pack, client, f"clients/{slug}/", excluded,
                register=lambda path, data: self.register(slug, path, sha256(data).hexdigest(), None))
            loaded = self.loaded(slug)
            replaced = {e["path"]: e["by"] for e in self.events if e["client"] == slug and e["type"] == "superseded"}
            for path in loaded:
                if path in replaced:
                    self.sources[slug][path] = loaded[path]["upload_key"]
                    self.source_aliases[slug][path] = replaced[path]
                    quarantine.append(superseded(path, replaced[path]))
                    continue
                if path == DEMO_BANK or path.startswith(f"this-week/{slug}/"):
                    with ZipFile(self.pack) as archive:
                        data = archive.read(path)
                    origin = PACK_EVIDENCE
                else:
                    data = (self.uploads / loaded[path]["upload_key"]).read_bytes()
                    origin = UPLOAD_ORIGIN
                digest = sha256(data).hexdigest()
                parsed, rejected, existing = self.read_source(client, path, data, origin, digest)
                self.register(slug, path, digest, loaded[path]["upload_key"])
                if existing is not None:
                    if existing != path:
                        self.source_aliases[slug][path] = existing
                    continue
                records.extend(parsed)
                quarantine.extend(rejected)
            self.evaluate(client, records, quarantine)

    def loaded(self, client):
        return {event["path"]: event for event in self.events
                if event["client"] == client and event["type"] == "evidence"}

    def read_source(self, client, path, data, origin, digest):
        slug = client.id
        if path in self.sources[slug]:
            return [], [], self.source_aliases[slug].get(path, path)
        suffix = Path(path).suffix.lower()
        existing = self.source_hashes[slug].get((digest, suffix))
        fixture_prefix = f"this-week/{slug}/"
        if existing is not None and not (
            not client.workflows and suffix in {".csv", ".json"} and
            path.startswith(fixture_prefix) and existing.startswith(fixture_prefix)
        ):
            return [], [], existing
        reader = Reader(client, path, data, origin)
        parsed = list(reader.rows())
        if existing is not None and (reader.quarantine or not parsed or any(r.kind != "bank" for r in parsed)):
            return [], [], existing
        return parsed, reader.quarantine, None

    def untrusted_copy(self, slug, path, digest, origin):
        key = (digest, Path(path).suffix.lower())
        existing = self.source_hashes[slug].get(key)
        if origin == UPLOAD_ORIGIN or existing is None or path in self.sources[slug] or not self.sources[slug].get(existing):
            return None
        del self.source_hashes[slug][key]
        return existing

    def register(self, slug, path, digest, upload_key):
        self.sources[slug][path] = upload_key
        self.source_hashes[slug].setdefault((digest, Path(path).suffix.lower()), path)

    def source(self, slug, path):
        snap = self.snapshots[slug]
        config = {snap.client.profile, *(p.evidence.split("#", 1)[0] for p in snap.client.periods)}
        if path not in self.sources[slug] and path not in config:
            raise KeyError(path)
        key = self.sources[slug].get(path)
        if key:
            return (self.uploads / key).read_bytes()
        with ZipFile(self.pack) as archive:
            return archive.read(path)

    def append(self, event):
        payload = {"timestamp": utcnow().isoformat(), **event}
        with self.log.open("a", encoding="utf-8") as file:
            file.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
        self.events.append(payload)
        LOG.info("assurance_event type=%s client=%s event=%s", event["type"], event["client"],
                 event.get("decision_id", event.get("path")))

    def decisions(self, slug):
        return [event for event in self.events if event["client"] == slug and event["type"] == "decision"]

    def history(self, slug):
        return [event for event in self.events
                if event["client"] == slug and event["type"] in {"decision", "attachment"}]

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

    def add(self, slug, sources, *, finding_id=None):
        before = self.snapshots[slug]
        if finding_id is not None and not any(f.id == finding_id for f in before.findings):
            raise KeyError(finding_id)
        records, quarantine = [], []
        duplicates, ingested = [], []
        attached = []
        prior_records = list(before.records)
        for path, data, origin, key in sources:
            digest = sha256(data).hexdigest()
            copy = self.untrusted_copy(slug, path, digest, origin)
            if copy:
                prior_records = [r for r in prior_records if r.source.file != copy]
                quarantine.append(superseded(copy, path))
                self.source_aliases[slug][copy] = path
                self.append({"type": "superseded", "client": slug, "path": copy, "by": path})
            parsed, rejected, existing = self.read_source(before.client, path, data, origin, digest)
            if existing is not None:
                duplicates.append({"file": path, "existing": existing})
                attached.append(existing)
                continue
            records.extend(parsed)
            quarantine.extend(rejected)
            if key:
                (self.uploads / key).write_bytes(data)
            self.append({"type": "evidence", "client": slug, "path": path, "upload_key": key, "origin": origin})
            self.register(slug, path, digest, key)
            ingested.append(path)
            attached.append(path)
        if finding_id is not None:
            prior = self.attachments(slug, {finding_id}).get(finding_id, [])
            for path in dict.fromkeys(attached):
                if path not in prior:
                    self.append({"type": "attachment", "client": slug, "path": path, "finding_id": finding_id})
        after = (self.evaluate(before.client, prior_records + records, before.quarantine + quarantine)
                 if ingested or finding_id is not None else before)
        impact = changes(before, after, records)
        impact["quarantine"] = [q.model_dump() for q in quarantine]
        impact["duplicates"] = duplicates
        if ingested:
            self.latest_impact[slug] = impact
        return impact

    def attachments(self, slug, finding_ids):
        result = {}
        for event in self.events:
            if event["client"] == slug and event["type"] == "attachment" and event["finding_id"] in finding_ids:
                result.setdefault(event["finding_id"], []).append(event["path"])
        return result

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
        records_by_id = {r.id: r for r in snapshot.records}
        figure = snapshot.figures.get(node)
        record = records_by_id.get(node)
        findings = [f for f in snapshot.findings if f.id == node or (figure and node in f.figures)]
        if not figure and not findings and not record:
            raise KeyError(node)
        ids = set(figure.evidence if figure else ())
        ids.update(ref for finding in findings for ref in finding.evidence)
        if record:
            ids.add(record.id)
        if figure and snapshot.period:
            ids.add(snapshot.period.evidence)
        finding_ids = {f.id for f in findings}
        dispositions = {}
        for event in self.decisions(slug):
            if event["finding_id"] in finding_ids and event["actor"] == "human":
                dispositions[event["finding_id"]] = {key: event[key] for key in ("actor", "action", "note", "timestamp")}
        relationships = trace(snapshot.graph, f"figure:{node}" if figure else node)
        linked = {edge["to"] for edge in relationships
                  if edge["relationship"] == "REFERS_TO_FINDING" and edge["from"] in finding_ids}
        aliases = self.source_aliases[slug]
        attachments = {fid: list(dict.fromkeys(aliases.get(p, p) for p in paths))
                       for fid, paths in self.attachments(slug, finding_ids).items()}
        attached_paths = {path for paths in attachments.values() for path in paths}
        return {"figure": figure, "record": record, "findings": findings,
                "records": [r for r in snapshot.records if r.id in ids],
                "attached_records": [r for r in snapshot.records if r.source.file in attached_paths],
                "attachments": attachments, "human_dispositions": dispositions,
                "related_findings": [{"id": f.id, "label": f.label, "outcome": f.outcome}
                                     for f in snapshot.findings if f.id in linked],
                "input_ids": figure.evidence if figure else (),
                "configuration_refs": sorted(ids - records_by_id.keys()),
                "policies": {f.policy: POLICIES[f.policy] for f in findings},
                "relationships": relationships}
