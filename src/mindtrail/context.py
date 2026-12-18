"""Token-budgeted anti-pitfall context briefing builder for AI agents."""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Optional

from mindtrail.models import (
    Artifact,
    EdgeRelation,
    Node,
    NodeStatus,
    NodeType,
    SessionStatus,
    TaskSnapshot,
)

STATUS_ICON = {
    NodeStatus.todo: "○",
    NodeStatus.active: "●",
    NodeStatus.done: "✓",
    NodeStatus.dead_end: "✗",
    NodeStatus.blocked: "!",
}


def _build_children_map(nodes: list[Node]) -> dict[Optional[str], list[Node]]:
    children: dict[Optional[str], list[Node]] = defaultdict(list)
    node_ids = {n.id for n in nodes}
    for n in nodes:
        parent = n.parent_id if n.parent_id in node_ids else None
        children[parent].append(n)
    return children


def _render_skeleton_lines(
    nodes: list[Node],
    artifacts_by_node: dict[str, list[Artifact]],
    active_sessions_by_node: dict[str, list[str]],
) -> list[str]:
    children = _build_children_map(nodes)
    lines: list[str] = []
    visited: set[str] = set()

    def dfs(parent_id: Optional[str], depth: int) -> None:
        for n in children.get(parent_id, []):
            if n.id in visited:
                continue
            visited.add(n.id)
            indent = "  " * depth
            icon = STATUS_ICON.get(n.status, "?")
            arts = artifacts_by_node.get(n.id, [])
            art_str = f" [{len(arts)} art]" if arts else ""
            sess_list = active_sessions_by_node.get(n.id, [])
            sess_str = f" <-- active:{','.join(sess_list)}" if sess_list else ""
            lines.append(
                f"{indent}- [{icon} {n.status.value}] {n.id} ({n.type.value}) {n.title}{art_str}{sess_str}"
            )
            dfs(n.id, depth + 1)

    dfs(None, 0)
    return lines


def build_context_data(
    snapshot: TaskSnapshot,
    focus_node_id: Optional[str] = None,
) -> dict[str, Any]:
    nodes_by_id = {n.id: n for n in snapshot.nodes}
    artifacts_by_node: dict[str, list[Artifact]] = defaultdict(list)
    for a in snapshot.artifacts:
        artifacts_by_node[a.node_id].append(a)

    active_sessions_by_node: dict[str, list[str]] = defaultdict(list)
    for s in snapshot.sessions:
        if s.status == SessionStatus.active and s.focus_node_id:
            label = f"{s.id}({s.agent_name})" if s.agent_name else s.id
            active_sessions_by_node[s.focus_node_id].append(label)

    # 1. Pitfalls & dead ends
    pitfalls = [
        {
            "id": n.id,
            "title": n.title,
            "status": n.status.value,
            "type": n.type.value,
            "summary": n.summary,
            "artifacts": [
                {"id": a.id, "kind": a.kind.value, "uri": a.uri, "description": a.description}
                for a in artifacts_by_node.get(n.id, [])
            ],
        }
        for n in snapshot.nodes
        if n.status == NodeStatus.dead_end or n.type == NodeType.pitfall
    ]

    # 2. Upstream DAG ancestor chain (following both parent_id and depends_on edges)
    deps_by_node: dict[str, list[str]] = defaultdict(list)
    for e in snapshot.edges:
        if e.relation == EdgeRelation.depends_on and e.to_node in nodes_by_id:
            if e.to_node not in deps_by_node[e.from_node]:
                deps_by_node[e.from_node].append(e.to_node)

    focus_chain: list[dict[str, Any]] = []
    if focus_node_id and focus_node_id in nodes_by_id:
        visited_anc: set[str] = set()
        chain_nodes: list[Node] = []

        def collect_upstream(nid: str) -> None:
            if nid in visited_anc or nid not in nodes_by_id:
                return
            visited_anc.add(nid)
            cur_node = nodes_by_id[nid]
            if cur_node.parent_id and cur_node.parent_id in nodes_by_id:
                collect_upstream(cur_node.parent_id)
            for dep_id in deps_by_node.get(nid, []):
                collect_upstream(dep_id)
            chain_nodes.append(cur_node)

        collect_upstream(focus_node_id)
        for n in chain_nodes:
            focus_chain.append(
                {
                    "id": n.id,
                    "title": n.title,
                    "type": n.type.value,
                    "status": n.status.value,
                    "summary": n.summary,
                    "depends_on": deps_by_node.get(n.id, []),
                    "artifacts": [
                        {
                            "id": a.id,
                            "kind": a.kind.value,
                            "uri": a.uri,
                            "description": a.description,
                            "content_preview": a.content_preview,
                        }
                        for a in artifacts_by_node.get(n.id, [])
                    ],
                }
            )

    # 3. Completed key findings (done / conclusion nodes)
    conclusions = [
        {
            "id": n.id,
            "title": n.title,
            "type": n.type.value,
            "summary": n.summary,
            "artifacts": [
                {"id": a.id, "kind": a.kind.value, "uri": a.uri, "description": a.description}
                for a in artifacts_by_node.get(n.id, [])
            ],
        }
        for n in snapshot.nodes
        if n.status == NodeStatus.done and n.summary
    ]

    # 4. Sessions (active or with handoff note)
    sessions_info = [
        {
            "id": s.id,
            "agent_name": s.agent_name,
            "title": s.title,
            "external_id": s.external_id,
            "status": s.status.value,
            "focus_node_id": s.focus_node_id,
            "parent_session_id": s.parent_session_id,
            "handoff_note": s.handoff_note,
            "updated_at": s.updated_at,
        }
        for s in snapshot.sessions
        if s.status == SessionStatus.active or s.handoff_note or s.title
    ]

    # 5. Cross-links
    cross_links = [
        {
            "id": e.id,
            "from_node": e.from_node,
            "to_node": e.to_node,
            "relation": e.relation.value,
            "note": e.note,
        }
        for e in snapshot.edges
    ]

    skeleton = _render_skeleton_lines(
        snapshot.nodes, artifacts_by_node, active_sessions_by_node
    )

    return {
        "task": snapshot.task.model_dump(mode="json"),
        "focus_node_id": focus_node_id,
        "pitfalls_and_dead_ends": pitfalls,
        "focus_path": focus_chain,
        "key_conclusions": conclusions,
        "sessions": sessions_info,
        "cross_links": cross_links,
        "tree_skeleton": skeleton,
    }


def render_context_markdown(ctx: dict[str, Any], max_chars: int = 8000) -> str:
    task = ctx["task"]
    parts: list[str] = []
    parts.append(f"# MindTrail Context: {task['id']} — {task['title']} [{task['status']}]")
    if task.get("goal"):
        parts.append(f"**Goal:** {task['goal']}")
    if task.get("workspace"):
        parts.append(f"**Workspace:** `{task['workspace']}`")

    # Section 1: Pitfalls (highest priority, never drop)
    pitfalls = ctx["pitfalls_and_dead_ends"]
    parts.append("\n## ⚠ Pitfalls & Dead Ends (DO NOT RETRY)")
    if pitfalls:
        for p in pitfalls:
            line = f"- **{p['id']} [{p['status']}] {p['title']}**"
            if p["summary"]:
                line += f": {p['summary']}"
            parts.append(line)
            for a in p["artifacts"]:
                parts.append(f"  - artifact `{a['id']}` ({a['kind']}): `{a['uri']}` {a['description']}".rstrip())
    else:
        parts.append("- (None recorded yet)")

    # Section 2: Focus path (if requested)
    if ctx["focus_path"]:
        parts.append(f"\n## Focus Path (Root -> {ctx['focus_node_id']})")
        for n in ctx["focus_path"]:
            deps = n.get("depends_on") or []
            dep_str = f" (depends_on: {', '.join(deps)})" if deps else ""
            line = f"- **{n['id']} [{n['status']}/{n['type']}] {n['title']}**{dep_str}"
            if n["summary"]:
                line += f" — {n['summary']}"
            parts.append(line)
            for a in n["artifacts"]:
                parts.append(f"  - artifact `{a['id']}` ({a['kind']}): `{a['uri']}` {a['description']}".rstrip())

    # Section 3: Tree skeleton
    parts.append("\n## Exploration Graph Skeleton")
    if ctx["tree_skeleton"]:
        parts.extend(ctx["tree_skeleton"])
    else:
        parts.append("- (No nodes yet)")

    # Section 4: Key completed findings
    if ctx["key_conclusions"]:
        parts.append("\n## Completed Findings")
        for c in ctx["key_conclusions"]:
            parts.append(f"- **{c['id']} {c['title']}**: {c['summary']}")
            for a in c["artifacts"]:
                parts.append(f"  - artifact `{a['id']}` ({a['kind']}): `{a['uri']}` {a['description']}".rstrip())

    # Section 5: Cross-branch links
    if ctx["cross_links"]:
        parts.append("\n## Cross-Branch Links")
        for e in ctx["cross_links"]:
            note = f" ({e['note']})" if e["note"] else ""
            parts.append(f"- `{e['from_node']}` --[{e['relation']}]--> `{e['to_node']}`{note}")

    # Section 6: Sessions & handoffs
    if ctx["sessions"]:
        parts.append("\n## Active & Handoff Sessions")
        for s in ctx["sessions"]:
            agent = f" ({s['agent_name']})" if s["agent_name"] else ""
            title = f" \"{s['title']}\"" if s.get("title") else ""
            focus = f" focus={s['focus_node_id']}" if s["focus_node_id"] else ""
            parent = f" from={s['parent_session_id']}" if s["parent_session_id"] else ""
            ext = f" conv={s['external_id']}" if s.get("external_id") else ""
            note = f" | handoff: {s['handoff_note']}" if s["handoff_note"] else ""
            parts.append(f"- `{s['id']}`{agent}{title} [{s['status']}]{focus}{parent}{ext}{note}")

    text = "\n".join(parts)
    if max_chars > 0 and len(text) > max_chars:
        text = text[: max_chars - 40].rstrip() + "\n\n... [truncated to context budget]"
    return text
