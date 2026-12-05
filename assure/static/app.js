"use strict";

const $ = (id) => document.getElementById(id);
const drawer = $("drawer");
const content = $("drawer-content");
const pounds = new Intl.NumberFormat("en-GB", {style: "currency", currency: "GBP"});
const money = (value) => value == null ? "Not established" : pounds.format(Number(value));
const endpoint = (client) => "/api/clients/" + encodeURIComponent(client);
let selected = "larkhall";
let clientSelection = 0;
let drawerOpener;
let activeControl;
let fieldSequence = 0;
const clientNames = new Map();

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
function traceButton(label, client, id, cls, location) {
  const node = button(label, () => inspect(client, id), cls);
  node.dataset.focusKey = location + "/" + client + "/" + id;
  return node;
}
function replacementFor(control, scope = document) {
  return [...scope.querySelectorAll("button")].find((candidate) => control?.dataset.focusKey
    ? candidate.dataset.focusKey === control.dataset.focusKey
    : candidate.textContent === control?.textContent);
}
async function run(handler, control) {
  clearNotice();
  activeControl = control;
  if (control) { control.disabled = true; control.setAttribute("aria-busy", "true"); }
  try { await handler(); }
  catch (error) { announce(error.message === "Failed to fetch" ? "Connection lost. Check your connection and try again." : error.message, true); }
  finally {
    if (control) { control.disabled = control.dataset.disabled === "true"; control.removeAttribute("aria-busy"); }
    if (control && !control.isConnected && !drawer.open) {
      restoreFocus(replacementFor(control, $("client-detail")));
    }
  }
}
function restoreFocus(control) {
  if (!control) return;
  for (let parent = control.parentElement; parent; parent = parent.parentElement) {
    if (parent.tagName === "DETAILS") parent.open = true;
  }
  control.focus();
}
function clearNotice() { for (const id of ["notice", "drawer-notice"]) $(id).replaceChildren(); }
function announce(message, error = false) {
  const target = $(drawer.open ? "drawer-notice" : "notice");
  target.setAttribute("role", error ? "alert" : "status");
  target.replaceChildren(el("span", message), button("Dismiss", () => target.replaceChildren(), "link"));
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
  if (!children.length) return el("p", label + ": none recorded.", "empty");
  const node = el("details");
  node.append(el("summary", label), ...children);
  return node;
}
const json = (value) => Array.isArray(value) && !value.length ? el("p", "None recorded.", "empty") : el("pre", JSON.stringify(value, null, 2));
function collection(label, items, render, searchText = (item) => JSON.stringify(item)) {
  if (!items.length) return el("p", "No " + label.toLowerCase() + " recorded.", "empty");
  const list = el("div", "", "stack");
  // The collection is populated lazily, rather than mounting thousands of disclosures.
  const shell = el("details");
  shell.append(el("summary", label + " (" + items.length + ")"));
  const search = el("input");
  search.type = "search"; search.placeholder = "Search " + label.toLowerCase();
  search.setAttribute("aria-label", search.placeholder);
  const count = el("p", "", "muted"); count.setAttribute("role", "status");
  const controls = el("div", "", "actions");
  let page = 0;
  const previous = button("Previous", () => { page--; update(); }, "button quiet");
  const next = button("Next", () => { page++; update(); }, "button quiet");
  const reset = button("Clear search", () => { search.value = ""; page = 0; update(); search.focus(); }, "button quiet");
  controls.append(previous, next, reset);
  function update() {
    const query = search.value.trim().toLowerCase();
    const filtered = items.filter((item) => searchText(item).toLowerCase().includes(query));
    const start = page * 25;
    list.replaceChildren(...filtered.slice(start, start + 25).map(render));
    if (!filtered.length) list.append(el("p", "No matching " + label.toLowerCase() + ". Clear the search to see all records.", "empty"));
    count.textContent = filtered.length ? "Showing " + (start + 1) + "–" + Math.min(start + 25, filtered.length) + " of " + filtered.length : "0 matches";
    previous.disabled = page === 0; next.disabled = start + 25 >= filtered.length; reset.hidden = !query;
    previous.dataset.disabled = String(previous.disabled); next.dataset.disabled = String(next.disabled);
  }
  search.addEventListener("input", () => { page = 0; update(); });
  shell.append(search, count, list, controls);
  shell.addEventListener("toggle", () => { if (shell.open && !list.childElementCount) update(); });
  return shell;
}
function openDrawer(title, ...nodes) {
  $("drawer-title").textContent = title;
  $("drawer-notice").textContent = "";
  content.replaceChildren(...nodes);
  if (!drawer.open) { drawerOpener = activeControl || document.activeElement; drawer.showModal(); }
  $("drawer-title").focus({preventScroll:true});
  drawer.scrollTop = 0;
}

async function dashboard() {
  for (const id of ["metrics", "queue-list"]) $(id).setAttribute("aria-busy", "true");
  let data;
  try { data = await request("/api/dashboard"); }
  catch (error) {
    const retry = () => dashboard();
    $("metrics").replaceChildren(el("p", "Practice overview could not be loaded. Check your connection.", "empty"), button("Retry overview", retry));
    $("client-list").replaceChildren();
    const cell = el("td", "Client portfolio unavailable until the overview reconnects."); cell.colSpan = 5;
    const row = el("tr"); row.append(cell); $("client-list").append(row);
    $("queue-list").replaceChildren(el("p", "Work queue unavailable. Retry the overview to reconnect.", "empty"));
    throw error;
  } finally { for (const id of ["metrics", "queue-list"]) $(id).removeAttribute("aria-busy"); }
  for (const c of data.clients) clientNames.set(c.client, c.name);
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
    name.querySelector("button").setAttribute("aria-current", String(c.client === selected));
    const status = el("td");
    status.append(badge(c.filing_status));
    tr.append(name, status, el("td", c.open_count), el("td", filingDeadline(c)), el("td", c.workflow));
    [...tr.children].forEach((cell, index) => cell.dataset.label = ["Client", "Filing status", "Open findings", "Filing deadline", "Coverage"][index]);
    tr.classList.toggle("selected-client", c.client === selected);
    return tr;
  }));
  if (!data.clients.length) {
    const row = el("tr"); const cell = el("td", "No clients are available yet.", "empty"); cell.colSpan = 5; row.append(cell); $("client-list").append(row);
  }
  $("queue-list").replaceChildren(...data.queue.map((q) => {
    const card = el("article", "", "card");
    const top = el("div");
    top.append(el("b", "#" + q.rank, "rank"), badge(q.finding.outcome));
    card.append(top, traceButton(q.finding.label, q.client, q.finding.id, "link", "queue"),
      button(q.name, () => select(q.client, true), "link"),
      el("small", (q.period?.id || "No accounting period established") + " · " + q.finding.policy),
      el("p", q.reason, "muted"), el("p", q.finding.explanation),
      el("p", (q.finding.question ? "Next step: " : "Practice action: ") + q.finding.action, "muted"));
    if (q.finding.question) card.append(draftQuestion(q.finding.question));
    return card;
  }));
  if (!data.queue.length) $("queue-list").append(el("p", "No open findings in the work queue. Review each client's coverage before filing.", "empty"));
}

async function select(client, scroll = false) {
  selected = client;
  const generation = ++clientSelection;
  const target = $("client-detail");
  const open = target.dataset.client === client
    ? new Set([...target.querySelectorAll("details[data-section][open]")].map((node) => node.dataset.section))
    : new Set();
  const section = (key, label, child) => {
    const node = details(label, child);
    node.dataset.section = key;
    node.open = open.has(key);
    return node;
  };
  target.dataset.client = client;
  target.hidden = false;
  target.setAttribute("aria-busy", "true");
  target.replaceChildren(el("p", "Loading " + (clientNames.get(client) || "client case") + "…", "empty"));
  let data;
  try { data = await request(endpoint(client)); }
  catch (error) {
    if (generation !== clientSelection) return;
    target.replaceChildren(el("p", "This client case could not be loaded. Check your connection and retry.", "empty"), button("Retry client case", () => select(client, scroll)));
    throw error;
  } finally { if (generation === clientSelection) target.removeAttribute("aria-busy"); }
  if (generation !== clientSelection) return;
  clientNames.set(client, data.name);
  for (const row of $("client-list").querySelectorAll("tr")) {
    const control = row.querySelector("button");
    if (control) { const current = control.textContent === data.name; control.setAttribute("aria-current", String(current)); row.classList.toggle("selected-client", current); }
  }
  const heading = el("div", "", "heading");
  const title = el("div");
  title.append(el("p", "Client case" + (data.period ? " · " + data.period.id : ""), "caps"), el("h2", data.name));
  heading.append(title, badge(data.filing_status));
  const panels = el("div", "", "figures");
  for (const f of data.figures.filter((f) => !f.scope.startsWith("Settlement"))) {
    const card = traceButton(f.label, client, f.id, "figure", "figure");
    card.append(el("strong", money(f.amount)), el("small", f.scope));
    panels.append(card);
  }
  const payouts = el("div", "", "stack");
  for (const f of data.figures.filter((f) => f.scope.startsWith("Settlement"))) {
    payouts.append(traceButton(f.scope + " · " + money(f.amount), client, f.id, "link", "settlement"));
  }
  const findings = el("div", "", "stack");
  for (const f of data.findings.sort((a, b) => sortOutcome(a.outcome) - sortOutcome(b.outcome))) {
    const line = el("div", "", "actions");
    line.append(badge(f.outcome), traceButton(f.label, client, f.id, "link", "finding"));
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
  const upload = el("input"); upload.type = "file"; upload.id = "evidence-file"; upload.setAttribute("aria-describedby", "upload-help");
  const uploadLabel = el("label", "Evidence file"); uploadLabel.htmlFor = upload.id;
  const uploadGroup = el("div", "", "upload-field");
  const uploadHelp = el("small", "1 byte–5 MiB. Unreadable formats are quarantined; sources are not authenticated."); uploadHelp.id = "upload-help";
  uploadGroup.append(uploadLabel, upload, uploadHelp);
  actions.append(uploadGroup, button("Upload evidence", async () => {
    if (!upload.files.length) { upload.focus(); throw new Error("Choose an evidence file first"); }
    if (!upload.files[0].size || upload.files[0].size > 5 * 1024 * 1024) { upload.focus(); throw new Error("Upload must be between 1 byte and 5 MiB"); }
    const body = new FormData(); body.append("file", upload.files[0]);
    await addEvidence(client, "/upload", {method:"POST", body});
  }, "button quiet"), button("Reassess", async () => {
    await request(endpoint(client) + "/reassess", {method:"POST"});
    await refresh(client);
    announce("Reassessment complete. Evidence still controls filing.");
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
  if (payouts.childElementCount) target.append(section("payouts", "Scheduled Stripe settlements (" + payouts.childElementCount + ")", payouts));
  if (data.findings.length) {
    const findingList = section("findings", "Assurance findings (" + data.findings.length + ")", findings);
    findingList.open = data.workflow !== "Partial filing";
    target.append(findingList);
  } else {
    target.append(el("p", "No assurance findings recorded. Check this client's coverage before filing.", "empty"));
  }
  if (data.quarantine.length) target.append(section("quarantine", "Quarantine (" + data.quarantine_count + ")", json(data.quarantine)));
  if (data.impact) target.append(button("View last impact analysis", () => impactView(data.impact, client), "button quiet"));
  if (scroll) target.scrollIntoView({behavior:"smooth"});
}

function sortOutcome(value) { return {CONTRADICTED:0, ASK:1, SUPPORTED:2}[value]; }
async function refresh(client) { await Promise.all([dashboard(), selected === client ? select(client) : Promise.resolve()]); }

function fileInput(label) {
  const input = el("input");
  input.type = "file";
  input.setAttribute("aria-label", label);
  return input;
}
function sourceLink(client, path, label = "Open original file") {
  const link = el("a", label, "link");
  link.href = endpoint(client) + "/source?file=" + encodeURIComponent(path);
  link.target = "_blank";
  link.rel = "noopener";
  return link;
}
function configurationEvidence(client, ref) {
  const path = ref.split("#")[0];
  return path === "firm/deadlines-tracker.xlsx"
    ? document.createTextNode(ref) : sourceLink(client, path, ref);
}
function sourceDetails(client, record) {
  return details(record.source.file + " · " + record.source.locator,
    el("small", [record.description, record.source.origin, record.source.limitation].filter(Boolean).join(" · ")),
    sourceLink(client, record.source.file),
    json({original_reference:record.source.original_reference, normalized:record.values, original:record.original}));
}
const dispositionLabel = (action) => action === "reject" ? "Rejected proposal" : "Recorded resolution attempt";

async function inspect(client, id) {
  let data;
  try { data = await request(endpoint(client) + "/trace/" + encodeURIComponent(id)); }
  catch (error) {
    openDrawer((clientNames.get(client) || client) + " · Evidence unavailable",
      el("p", "The evidence trace could not be loaded. Check your connection and retry.", "empty"),
      button("Retry evidence trace", () => inspect(client, id)));
    throw error;
  }
  const cards = data.findings.map((f) => {
    const card = el("article", "", "card");
    card.append(badge(f.outcome), el("h3", f.label), el("small", f.policy + " v" + f.version + " · " + f.severity),
      el("p", data.policies[f.policy]?.[2] || ""), el("p", f.explanation), el("p", f.action, "muted"),
      details("Facts and expected values", json({observed:f.facts, expected:f.expected})));
    if (f.question) card.append(draftQuestion(f.question));
    const latest = data.human_dispositions[f.id];
    if (latest) {
      const summary = el("div", "", "disposition");
      const time = new Date(latest.timestamp).toLocaleString("en-GB", {timeZone:"UTC", timeZoneName:"short"});
      summary.append(el("strong", "Latest human disposition · " + dispositionLabel(latest.action)),
        el("small", latest.actor + " · " + time + " · independent of engine outcome"), el("p", latest.note));
      card.append(summary);
    }
    for (const related of data.related_findings) {
      const line = el("div", "", "actions");
      line.append(badge(related.outcome), button("Open original finding: " + related.label, () => inspect(client, related.id), "link"));
      card.append(line);
    }
    const note = el("textarea");
    note.id = "rationale-" + ++fieldSequence;
    note.maxLength = 1000;
    note.placeholder = "Record your rationale; it cannot override the engine";
    note.setAttribute("aria-label", "Disposition rationale");
    const noteLabel = el("label", "Disposition rationale (required)"); noteLabel.htmlFor = note.id;
    const help = el("small", "Maximum 1,000 characters. A human disposition cannot override unresolved evidence."); help.id = note.id + "-help";
    const validation = el("p", "", "field-error"); validation.id = note.id + "-error"; validation.setAttribute("role", "alert");
    note.setAttribute("aria-describedby", help.id + " " + validation.id);
    note.addEventListener("input", () => { note.removeAttribute("aria-invalid"); validation.textContent = ""; });
    const action = (kind) => async () => {
      if (!note.value.trim()) { note.setAttribute("aria-invalid", "true"); validation.textContent = "Enter a disposition rationale first."; note.focus(); return; }
      await request(endpoint(client) + "/findings/" + encodeURIComponent(f.id) + "/disposition",
        {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({action:kind, note:note.value})});
      await refresh(client);
      await inspect(client, id);
      announce("Disposition and reassessment appended to the decision history. Evidence still controls filing.");
    };
    const actions = el("div", "", "actions");
    actions.append(button("Record resolution attempt", action("record_resolution"), "button quiet"),
      button("Reject proposal", action("reject"), "button quiet"));
    card.append(details("Record human disposition", noteLabel, note, help, validation, actions));
    const upload = fileInput("Finding evidence file");
    const uploadError = el("p", "", "field-error");
    uploadError.id = "finding-upload-error-" + ++fieldSequence;
    uploadError.setAttribute("role", "alert");
    upload.setAttribute("aria-describedby", uploadError.id);
    const clearUploadError = () => { upload.removeAttribute("aria-invalid"); uploadError.textContent = ""; };
    upload.addEventListener("change", clearUploadError);
    const uploadField = el("div", "", "upload-field");
    uploadField.append(upload, uploadError);
    const uploadActions = el("div", "", "actions");
    uploadActions.append(uploadField, button("Add evidence", async () => {
      const file = upload.files[0];
      if (!file || !file.size || file.size > 5 * 1024 * 1024) {
        upload.setAttribute("aria-invalid", "true");
        uploadError.textContent = file ? "Upload must be between 1 byte and 5 MiB" : "Choose an evidence file first";
        upload.focus({preventScroll:true});
        uploadActions.scrollIntoView({block:"center"});
        return;
      }
      const body = new FormData();
      body.append("file", file);
      const impact = await request(endpoint(client) + "/upload?finding=" + encodeURIComponent(f.id), {method:"POST", body});
      clearUploadError();
      await refresh(client);
      if (impact.findings.some((change) => change.id === id && change.current === null)) {
        impactView(impact, client);
        announce("Evidence attached and reassessed. This finding no longer applies.");
        return;
      }
      await inspect(client, id);
      announce((impact.duplicates.length ? duplicateMessage(impact.duplicates[0]) + " " : "") +
        "Evidence attached to the finding and reassessed.");
    }, "button quiet"));
    const attached = collection("Attached evidence", data.attachments[f.id] || [], (path) =>
      details(path, sourceLink(client, path), collection("Attached records",
        data.attached_records.filter((r) => r.source.file === path), (r) => sourceDetails(client, r))));
    card.append(details("Add evidence to finding", el("p", "Attached evidence is available for review; it does not override policy."),
      uploadActions, attached));
    return card;
  });
  const inputIds = new Set(data.input_ids);
  const inputs = collection("Direct calculation inputs", data.records.filter((r) => inputIds.has(r.id)), (r) => sourceDetails(client, r));
  const sources = collection(data.figure ? "Related finding evidence" : "Original sources",
    data.records.filter((r) => !inputIds.has(r.id)), (r) => sourceDetails(client, r));
  const config = collection("Configuration evidence", data.configuration_refs, (ref) => configurationEvidence(client, ref));
  const graph = collection("Graph relationships", data.relationships, (r) => el("p", (r.from_label || r.from) + " → " + r.relationship + " → " + (r.to_label || r.to)));
  const intro = data.figure
    ? el("p", money(data.figure.amount) + " · " + data.figure.derivation)
    : el("p", "The original source data and deterministic policy facts behind this decision.");
  const traceLabel = data.figure?.label || data.findings[0]?.label || data.record?.description || "Source record";
  openDrawer((clientNames.get(client) || client) + " · " + traceLabel + (data.figure?.scope?.startsWith("Settlement") ? " · " + data.figure.scope : ""),
    intro, ...(data.figure ? [inputs] : []), ...cards, sources, config, graph);
}

async function addEvidence(client, suffix, options) {
  const impact = await request(endpoint(client) + suffix, options);
  await refresh(client);
  impactView(impact, client);
}
const duplicateMessage = (item) => "Already ingested as " + item.existing + ". No duplicate records added.";
function impactView(impact, client = selected) {
  const figureSearch = (f) => JSON.stringify(f) + " " + money(f.previous) + " " + money(f.current);
  const evidenceList = (label, ids) => collection(label, ids, (id) => {
    const node = el("p", "", "evidence-list");
    const removed = impact.removed_record_labels?.[id];
    node.append(impact.record_labels[id] ? traceButton(impact.record_labels[id], client, id, "link", label)
      : removed ? el("span", removed + " (superseded)") : configurationEvidence(client, id));
    if (impact.record_labels[id] || removed) node.append(el("small", id));
    return node;
  }, (id) => (impact.record_labels[id] || impact.removed_record_labels?.[id] || "") + " " + id);
  const evidence = (entry) => [evidenceList("Current evidence", entry.new_evidence), evidenceList("Prior evidence", entry.previous_evidence)];
  const showFigure = (f) => details(f.label + " · " + money(f.previous) + " → " + money(f.current),
    el("p", f.reason), traceButton("Open figure trace", client, f.id, "link", "impact"), ...evidence(f));
  const showFinding = (f) => details(f.label + " · " + (f.previous || "New") + " → " + (f.current || "Withdrawn"),
    el("p", f.reason), ...(f.current ? [traceButton("Open finding trace", client, f.id, "link", "impact")] : []),
    json({opened:f.opened, resolved:f.resolved}), ...evidence(f));
  const status = el("div", "", "actions");
  status.append(badge(impact.previous_status), el("span", "→"), badge(impact.current_status));
  openDrawer((clientNames.get(client) || client) + " · Evidence impact", status,
    ...(impact.duplicates || []).map((item) => el("p", duplicateMessage(item))),
    el("p", impact.new_records + " new records · " + (impact.source_files.join(", ") || "No new readable source files")),
    ...(!impact.new_records ? [el("p", "No new financial records were added. Duplicate or unreadable evidence does not change figures on its own.", "empty")] : []),
    collection("Figures changed", impact.changed, showFigure, figureSearch),
    collection("Figures unchanged", impact.unchanged, showFigure, figureSearch),
    collection("Decision changes", impact.findings, showFinding),
    details("Affected graph dependencies", json(impact.direct_dependencies)),
    details("New quarantine entries", json(impact.quarantine)));
}
async function history(client) {
  const data = await request(endpoint(client) + "/decisions");
  const labels = new Map(data.filter((e) => e.type === "decision").map((e) => [e.finding_id, e.finding.label]));
  const eventLabel = (e) => e.type === "attachment" ? "Evidence attached · " + (labels.get(e.finding_id) || e.finding_id)
    : (e.action ? dispositionLabel(e.action) : e.actor) + " · " + (e.status || e.outcome) + " · " + e.finding.label;
  const events = collection("Decision events", [...data].reverse(), (e) => {
    if (e.type === "attachment") {
      return details(eventLabel(e),
        el("small", e.timestamp + " · " + e.finding_id), el("p", e.path), sourceLink(client, e.path));
    }
    return details(eventLabel(e),
      el("small", e.timestamp + " · " + e.decision_id + (e.previous ? " · supersedes " + e.previous : "")),
      ...(e.note ? [el("p", e.action ? e.action + " · " + e.note : e.note)] : []), json(e.finding));
  }, (e) => eventLabel(e) + " " + JSON.stringify(e));
  openDrawer((clientNames.get(client) || client) + " · Decision history",
    el("p", data.length + " append-only decision and attachment events"), events);
}

$("close-drawer").addEventListener("click", () => drawer.close());
drawer.addEventListener("close", () => {
  $("drawer-notice").replaceChildren();
  if (drawerOpener?.isConnected) restoreFocus(drawerOpener);
  else {
    const replacement = replacementFor(drawerOpener, document.querySelector("main"));
    restoreFocus(replacement || $("client-detail"));
  }
});
$("client-detail").tabIndex = -1;
function updateNavigation() {
  for (const link of document.querySelectorAll("nav a")) {
    if (link.hash === (location.hash || "#overview")) link.setAttribute("aria-current", "location");
    else link.removeAttribute("aria-current");
  }
}
window.addEventListener("hashchange", updateNavigation);
updateNavigation();
run(() => Promise.all([dashboard(), select(selected)]));
