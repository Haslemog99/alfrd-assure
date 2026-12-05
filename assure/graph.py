import networkx as nx

from .ingest import bank_account
from .review import POLICIES, payment_change_links, supplier_finding_id


def build_graph(client, period, records, figures, findings, decisions):
    graph = nx.MultiDiGraph()
    org = f"org:{client.id}"
    graph.add_node(org, kind="Organisation", label=client.name)
    graph.add_node(client.profile, kind="Evidence", label=client.profile)
    graph.add_edge(org, client.profile, kind="SUPPORTED_BY")
    account = bank_account(client.sort_code or "", client.account_number or "")
    if account:
        graph.add_node(f"account:{account}", kind="Bank account", label=account)
        graph.add_edge(org, f"account:{account}", kind="OWNS_ACCOUNT", evidence=client.profile)
    if period:
        graph.add_node(f"period:{period.id}", kind="Accounting period", label=period.id)
        graph.add_node(period.evidence, kind="Evidence", label=period.evidence)
        graph.add_edge(f"period:{period.id}", period.evidence, kind="SUPPORTED_BY")
    for record in records:
        evidence = f"source:{record.source.file}#{record.source.locator}"
        graph.add_node(evidence, kind="Evidence", label=evidence.removeprefix("source:"))
        kind = "Evidence" if record.kind in {"document", "communication"} else "Transaction"
        graph.add_node(record.id, kind=kind, label=record.description or record.source.file)
        graph.add_edge(record.id, evidence, kind="SUPPORTED_BY")
        if account and record.values.get("account") == account:
            graph.add_edge(record.id, f"account:{account}", kind="DEPENDS_ON")
    for figure in figures.values():
        node = f"figure:{figure.id}"
        kind = "Payout" if figure.id.startswith("po_") else "Journal proposal"
        graph.add_node(node, kind=kind, label=figure.label)
        if period:
            graph.add_edge(node, f"period:{period.id}", kind="DEPENDS_ON")
        for record in figure.evidence:
            graph.add_edge(node, record, kind="DEPENDS_ON", derivation=figure.derivation)
    for finding in findings:
        graph.add_node(finding.id, kind="Assurance finding", label=finding.label)
        graph.add_node(f"policy:{finding.policy}", kind="Policy", label=POLICIES[finding.policy][0])
        graph.add_edge(finding.id, f"policy:{finding.policy}", kind="GOVERNED_BY")
        for evidence in finding.evidence:
            graph.add_edge(finding.id, evidence, kind="SUPPORTED_BY")
        for figure in finding.figures:
            if figure in figures:
                graph.add_edge(finding.id, f"figure:{figure}", kind="AFFECTS")
        if finding.policy == "PAYOUT_NET_MISMATCH" and finding.outcome == "SUPPORTED":
            payout = finding.facts["payout_id"]
            graph.add_edge(f"figure:{payout}", finding.facts["matched_bank_id"], kind="MATCHED_TO", derivation=finding.id)
    forwards = payment_change_links(records)
    latest = {}
    for event in decisions:
        key = event["decision_id"]
        latest[event["finding_id"]] = key
        graph.add_node(key, kind="Decision", label=f"{event['actor']} · {event.get('status') or event['outcome']}")
        if event["finding_id"] in graph:
            graph.add_edge(key, event["finding_id"], kind="DEPENDS_ON")
        for evidence in event["finding"]["evidence"]:
            graph.add_edge(key, evidence, kind="SUPPORTED_BY")
        if event["previous"]:
            graph.add_edge(key, event["previous"], kind="SUPERSEDES")
    for record in records:
        parent = forwards.get(record.id)
        if not parent:
            continue
        related = supplier_finding_id(parent)
        child = supplier_finding_id(record)
        graph.add_edge(record.id, parent.id, kind="FORWARDS")
        if child in graph and related in graph:
            graph.add_edge(child, related, kind="REFERS_TO_FINDING")
            if related in latest:
                graph.add_edge(child, latest[related], kind="REFERS_TO_DECISION")
    return graph


def trace(graph, node):
    if node not in graph:
        return []
    touched = {node}
    for _ in range(2):
        touched |= {other for item in touched for other in graph.successors(item)}
    touched |= set(graph.predecessors(node))
    return [{"from": a, "to": b, "relationship": data["kind"],
             "from_label": graph.nodes[a].get("label"), "to_label": graph.nodes[b].get("label")}
            for a, b, data in graph.subgraph(touched).edges(data=True)]
