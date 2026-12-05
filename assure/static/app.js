"use strict";

const $ = (id) => document.getElementById(id);
const drawer = $("drawer");
const content = $("drawer-content");
const pounds = new Intl.NumberFormat("en-GB", {style: "currency", currency: "GBP"});
const money = (value) => value == null ? "Not established" : pounds.format(Number(value));
const endpoint = (client) => "/api/clients/" + encodeURIComponent(client);
let selected = "larkhall";
let clientSelection = 0;

function el(tag, text = "", className = "") {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}
function button(label, handler, cls = "button") {
  const node = el("button", label, cls);
  node.type = "button";
  node.addEventListener("click", () => run(handler, node));
  return node;
}
async function run(handler, control) {
  if (control) control.disabled = true;
  try { await handler(); }
  catch (error) { $("notice").textContent = error.message; }
  finally { if (control) control.disabled = false; }
}
async function request(path, options) {
  const response = await fetch(path, options);
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(typeof error.detail === "string" ? error.detail : "Request failed (" + response.status + ")");
  }
  return response.json();
}
function badge(value) { return el("span", value.replaceAll("_", " "), "badge " + value); }
function filingDeadline(client) {
  if (client.period && client.tracked_filing) return client.tracked_filing.deadline + " (tracker; confirm)";
  if (client.period?.deadline) return client.period.deadline + " (HMRC)";
  if (client.tracked_filing) return client.tracked_filing.deadline + " (tracker)";
  return "Not established";
}
function draftQuestion(question) {
  const paragraph = el("p");
  paragraph.append(el("b", "Draft client question: "), document.createTextNode(question));
  return paragraph;
}
function details(label, ...children) {
  const node = el("details");
  node.append(el("summary", label), ...children);
  return node;
}
const json = (value) => el("pre", JSON.stringify(value, null, 2));
function openDrawer(title, ...nodes) {
  $("drawer-title").textContent = title;
  content.replaceChildren(...nodes);
  if (!drawer.open) drawer.showModal();
  drawer.scrollTop = 0;
}

async function dashboard() {
  const data = await request("/api/dashboard");
  const metrics = [
    ["Clients monitored", data.clients.length],
    ["Open findings", data.queue.length],
    ["Contradictions", data.queue.filter((q) => q.finding.outcome === "CONTRADICTED").length],
    ["Ready to file", data.clients.filter((c) => c.filing_status === "READY").length],
  ].map(([label, value]) => {
    const node = el("div", "", "metric");
    node.append(el("span", label, "muted"), el("strong", value));
    return node;
  });
  $("metrics").replaceChildren(...metrics);
  $("client-list").replaceChildren(...data.clients.map((c) => {
    const tr = el("tr");
    const name = el("td");
    name.append(button(c.name, () => select(c.client, true), "link"));
    const status = el("td");
    status.append(badge(c.filing_status));
    tr.append(name, status, el("td", c.open_count), el("td", filingDeadline(c)), el("td", c.workflow));
    return tr;
  }));
  $("queue-list").replaceChildren(...data.queue.map((q) => {
    const card = el("article", "", "card");
    const top = el("div");
    top.append(el("b", "#" + q.rank, "rank"), badge(q.finding.outcome));
    card.append(top, button(q.finding.label, () => inspect(q.client, q.finding.id), "link"),
      button(q.name, () => select(q.client, true), "link"),
      el("small", (q.period?.id || "No accounting period established") + " · " + q.finding.policy),
      el("p", q.reason, "muted"), el("p", q.finding.explanation),
      el("p", (q.finding.question ? "Next step: " : "Practice action: ") + q.finding.action, "muted"));
    if (q.finding.question) card.append(draftQuestion(q.finding.question));
    return card;
  }));
}

async function select(client, scroll = false) {
  selected = client;
  const generation = ++clientSelection;
  const data = await request(endpoint(client));
  if (generation !== clientSelection) return;
  const target = $("client-detail");
  target.hidden = false;
  const heading = el("div", "", "heading");
  const title = el("div");
  title.append(el("p", "Client case" + (data.period ? " · " + data.period.id : ""), "caps"), el("h2", data.name));
  heading.append(title, badge(data.filing_status));
  const panels = el("div", "", "figures");
  for (const f of data.figures.filter((f) => !f.scope.startsWith("Settlement"))) {
    const card = button(f.label, () => inspect(client, f.id), "figure");
    card.append(el("strong", money(f.amount)), el("small", f.scope));
    panels.append(card);
  }
  const payouts = el("div", "", "stack");
  for (const f of data.figures.filter((f) => f.scope.startsWith("Settlement"))) {
    payouts.append(button(f.scope + " · " + money(f.amount), () => inspect(client, f.id), "link"));
  }
  const findings = el("div", "", "stack");
  for (const f of data.findings.sort((a, b) => sortOutcome(a.outcome) - sortOutcome(b.outcome))) {
    const line = el("div", "", "actions");
    line.append(badge(f.outcome), button(f.label, () => inspect(client, f.id), "link"));
    findings.append(line);
  }
  const actions = el("div", "", "actions");
  if (client === "larkhall" && !data.loaded.includes("clients/larkhall/bank/2026-11.csv")) {
    actions.append(button("Add November bank statement", () => addEvidence(client, "/fixture/bank", {method:"POST"})));
  }
  const thisWeekLoaded = data.loaded.some((s) => s.startsWith("this-week/"));
  if (!thisWeekLoaded) {
    actions.append(button("Ingest This Week", () => addEvidence(client, "/fixture/this-week", {method:"POST"}), "button quiet"));
  }
  const upload = el("input"); upload.type = "file"; upload.setAttribute("aria-label", "Evidence file");
  actions.append(upload, button("Upload evidence", async () => {
    if (!upload.files.length) throw new Error("Choose an evidence file first");
    const body = new FormData(); body.append("file", upload.files[0]);
    await addEvidence(client, "/upload", {method:"POST", body});
  }, "button quiet"), button("Reassess", async () => {
    await request(endpoint(client) + "/reassess", {method:"POST"});
    await refresh(client);
    $("notice").textContent = "Reassessment complete. Evidence still controls filing.";
  }, "button quiet"), button("Decision history", () => history(client), "button quiet"));
  const coverage = data.workflow === "Partial filing"
    ? "Partial filing only. Stripe and recorded market VAT are in scope; this is not a complete VAT return."
    : "Evidence ingestion only. Review the filing outside ALFRD ASSURE; uploaded records do not make it ready to file.";
  target.replaceChildren(heading, el("p", coverage, "muted"),
    el("small", data.records + " parsed records · " + data.quarantine_count + " quarantined source entries"), actions, panels);
  if (data.workflow !== "Partial filing") {
    const obligation = data.period
      ? `${data.period.regime} · ${data.period.start} to ${data.period.end} · due ${data.period.deadline} (HMRC export)`
      : data.tracked_filing
        ? `${data.tracked_filing.regime} · ${data.tracked_filing.period} · due ${data.tracked_filing.deadline} (practice tracker; not HMRC-verified)`
        : "No filing obligation established from these sources.";
    const deadlineCheck = data.findings.find((f) => f.id === "FILING_COVERAGE:deadline");
    const summary = el("p", obligation);
    if (deadlineCheck) {
      const warning = el("p");
      warning.append(el("b", "Confirm earlier tracker deadline: "), document.createTextNode(deadlineCheck.explanation));
      actions.before(summary, warning);
    } else {
      actions.before(summary);
    }
    if (thisWeekLoaded) actions.before(el("p", "This Week evidence ingested. Review what changed before chasing the client.", "muted"));
  }
  if (payouts.childElementCount) target.append(details("Scheduled Stripe settlements (" + payouts.childElementCount + ")", payouts));
  const findingList = details("Assurance findings (" + data.findings.length + ")", findings);
  findingList.open = data.workflow !== "Partial filing";
  target.append(findingList);
  if (data.quarantine.length) target.append(details("Quarantine (" + data.quarantine_count + ")", json(data.quarantine)));
  if (data.impact) target.append(button("View last impact analysis", () => impactView(data.impact), "button quiet"));
  if (scroll) target.scrollIntoView({behavior:"smooth"});
}

function sortOutcome(value) { return {CONTRADICTED:0, ASK:1, SUPPORTED:2}[value]; }
async function refresh(client) { await Promise.all([dashboard(), selected === client ? select(client) : Promise.resolve()]); }

async function inspect(client, id) {
  const data = await request(endpoint(client) + "/trace/" + encodeURIComponent(id));
  const cards = data.findings.map((f) => {
    const card = el("article", "", "card");
    card.append(badge(f.outcome), el("h3", f.label), el("small", f.policy + " v" + f.version + " · " + f.severity),
      el("p", data.policies[f.policy]?.[2] || ""), el("p", f.explanation), el("p", f.action, "muted"),
      details("Facts and expected values", json({observed:f.facts, expected:f.expected})));
    if (f.question) card.append(draftQuestion(f.question));
    const note = el("textarea");
    note.placeholder = "Record your rationale; it cannot override the engine";
    note.setAttribute("aria-label", "Disposition rationale");
    const action = (kind) => async () => {
      if (!note.value.trim()) { note.focus(); throw new Error("Enter a disposition rationale first"); }
      await request(endpoint(client) + "/findings/" + encodeURIComponent(f.id) + "/disposition",
        {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({action:kind, note:note.value})});
      await refresh(client);
      await inspect(client, id);
      $("notice").textContent = "Disposition and reassessment appended to the decision history.";
    };
    const actions = el("div", "", "actions");
    actions.append(button("Record resolution attempt", action("record_resolution"), "button quiet"),
      button("Reject proposal", action("reject"), "button quiet"));
    card.append(details("Record human disposition", note, actions));
    return card;
  });
  const sources = data.records.map((r) => details(r.source.file + " · " + r.source.locator,
    el("small", r.source.origin + (r.source.limitation ? " · " + r.source.limitation : "")),
    json({original_reference:r.source.original_reference, normalized:r.values, original:r.original})));
  const config = data.configuration_refs.map((ref) => el("li", ref));
  const graph = data.relationships.map((r) => el("li", (r.from_label || r.from) + " → " + r.relationship + " → " + (r.to_label || r.to)));
  const intro = data.figure
    ? el("p", money(data.figure.amount) + " · " + data.figure.derivation)
    : el("p", "The original source data and deterministic policy facts behind this decision.");
  openDrawer(data.figure?.label || data.findings[0].label, intro, ...cards,
    details("Original sources (" + sources.length + ")", ...sources),
    details("Configuration evidence (" + config.length + ")", ...config),
    details("Graph relationships (" + graph.length + ")", ...graph));
}

async function addEvidence(client, suffix, options) {
  const impact = await request(endpoint(client) + suffix, options);
  await refresh(client);
  impactView(impact);
}
function impactView(impact) {
  const showFigure = (f) => details(f.label + " · " + money(f.previous) + " → " + money(f.current),
    el("p", f.reason), json({prior:f.previous_evidence, current:f.new_evidence}));
  const showFinding = (f) => details(f.label + " · " + (f.previous || "New") + " → " + (f.current || "Withdrawn"),
    el("p", f.reason), json({opened:f.opened, resolved:f.resolved, prior:f.previous_evidence, current:f.new_evidence}));
  const status = el("div", "", "actions");
  status.append(badge(impact.previous_status), el("span", "→"), badge(impact.current_status));
  openDrawer("Evidence impact", status,
    el("p", impact.new_records + " new records · " + (impact.source_files.join(", ") || "No new readable source files")),
    el("h3", "Figures changed (" + impact.changed.length + ")"), ...impact.changed.map(showFigure),
    details("Figures unchanged (" + impact.unchanged.length + ")", ...impact.unchanged.map(showFigure)),
    el("h3", "Decision changes (" + impact.findings.length + ")"), ...impact.findings.map(showFinding),
    details("Affected graph dependencies", json(impact.direct_dependencies)),
    details("New quarantine entries", json(impact.quarantine)));
}
async function history(client) {
  const data = await request(endpoint(client) + "/decisions");
  const events = [...data].reverse().map((e) => details(e.actor + " · " + (e.status || e.outcome) + " · " + e.finding.label,
    el("small", e.timestamp + " · " + e.decision_id + (e.previous ? " · supersedes " + e.previous : "")),
    ...(e.note ? [el("p", e.action ? e.action + " · " + e.note : e.note)] : []), json(e.finding)));
  openDrawer("Decision history", el("p", data.length + " append-only decision events"), ...events);
}

$("close-drawer").addEventListener("click", () => drawer.close());
run(() => Promise.all([dashboard(), select(selected)]));
