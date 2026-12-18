"""Exporters for MindTrail: Rich terminal tree, Mermaid flowchart, and Markdown."""

from __future__ import annotations

from collections import defaultdict
from typing import Optional

from rich.tree import Tree

from mindtrail.models import (
    Artifact,
    Node,
    NodeStatus,
    SessionStatus,
    TaskSnapshot,
)

RICH_STATUS_STYLE = {
    NodeStatus.todo: ("○", "dim white"),
    NodeStatus.active: ("●", "bold cyan"),
    NodeStatus.done: ("✓", "bold green"),
    NodeStatus.dead_end: ("✗", "bold red"),
    NodeStatus.blocked: ("!", "bold yellow"),
}


def build_rich_tree(snapshot: TaskSnapshot) -> Tree:
    task = snapshot.task
    root_label = f"[bold magenta]{task.id}[/] [bold]{task.title}[/] [dim]({task.status.value})[/]"
    if task.goal:
        root_label += f"\n[dim]Goal: {task.goal}[/]"
    tree = Tree(root_label)

    artifacts_by_node: dict[str, list[Artifact]] = defaultdict(list)
    for a in snapshot.artifacts:
        artifacts_by_node[a.node_id].append(a)

    active_sess_by_node: dict[str, list[str]] = defaultdict(list)
    for s in snapshot.sessions:
        if s.status == SessionStatus.active and s.focus_node_id:
            label = f"{s.id}:{s.agent_name}" if s.agent_name else s.id
            active_sess_by_node[s.focus_node_id].append(label)

    node_ids = {n.id for n in snapshot.nodes}
    children: dict[Optional[str], list[Node]] = defaultdict(list)
    for n in snapshot.nodes:
        parent = n.parent_id if n.parent_id in node_ids else None
        children[parent].append(n)

    visited: set[str] = set()

    def attach(parent_id: Optional[str], branch: Tree) -> None:
        for n in children.get(parent_id, []):
            if n.id in visited:
                continue
            visited.add(n.id)
            icon, style = RICH_STATUS_STYLE.get(n.status, ("?", "white"))
            arts = artifacts_by_node.get(n.id, [])
            art_badge = f" [blue]({len(arts)} art)[/]" if arts else ""
            sess = active_sess_by_node.get(n.id, [])
            sess_badge = f" [bold yellow]<-- {', '.join(sess)}[/]" if sess else ""
            label = f"[{style}][{icon} {n.status.value}][/] [bold]{n.id}[/] [dim]({n.type.value})[/] {n.title}{art_badge}{sess_badge}"
            if n.summary:
                short_sum = n.summary.replace("\n", " ")
                if len(short_sum) > 90:
                    short_sum = short_sum[:87] + "..."
                label += f"\n  [dim italic]{short_sum}[/]"
            child_branch = branch.add(label)
            attach(n.id, child_branch)

    attach(None, tree)

    if snapshot.edges:
        links_branch = tree.add("[bold dim]Cross-Branch Links[/]")
        for e in snapshot.edges:
            note = f": {e.note}" if e.note else ""
            links_branch.add(f"[cyan]{e.from_node}[/] --[yellow]{e.relation.value}[/]--> [cyan]{e.to_node}[/]{note}")

    return tree


def _mermaid_escape(text: str) -> str:
    return text.replace('"', "'").replace("\n", " ")


def export_mermaid(snapshot: TaskSnapshot) -> str:
    lines: list[str] = ["flowchart TD"]
    task = snapshot.task
    root_id = f"TASK_{task.id.replace('-', '_')}"
    lines.append(f'    {root_id}["{_mermaid_escape(task.id + ": " + task.title)}"]')
    lines.append(f"    class {root_id} taskRoot")

    node_ids = {n.id for n in snapshot.nodes}
    for n in snapshot.nodes:
        nid = n.id.replace("-", "_")
        label = _mermaid_escape(f"{n.id} [{n.status.value}] {n.title}")
        lines.append(f'    {nid}["{label}"]')
        lines.append(f"    class {nid} st_{n.status.value}")

    for n in snapshot.nodes:
        nid = n.id.replace("-", "_")
        if n.parent_id and n.parent_id in node_ids:
            pid = n.parent_id.replace("-", "_")
            lines.append(f"    {pid} --> {nid}")
        else:
            lines.append(f"    {root_id} --> {nid}")

    for e in snapshot.edges:
        src = e.from_node.replace("-", "_")
        dst = e.to_node.replace("-", "_")
        lbl = _mermaid_escape(e.relation.value)
        lines.append(f"    {src} -.->|{lbl}| {dst}")

    lines.extend(
        [
            "    classDef taskRoot fill:#1e293b,stroke:#6366f1,color:#f8fafc,stroke-width:2px;",
            "    classDef st_done fill:#dcfce7,stroke:#16a34a,color:#14532d;",
            "    classDef st_active fill:#dbeafe,stroke:#2563eb,color:#1e3a8a,stroke-width:2px;",
            "    classDef st_dead_end fill:#fee2e2,stroke:#dc2626,color:#7f1d1d,stroke-dasharray: 5 5;",
            "    classDef st_todo fill:#f1f5f9,stroke:#94a3b8,color:#334155;",
            "    classDef st_blocked fill:#fef3c7,stroke:#d97706,color:#78350f;",
        ]
    )
    return "\n".join(lines) + "\n"


def export_markdown(snapshot: TaskSnapshot) -> str:
    task = snapshot.task
    lines: list[str] = [
        f"# {task.id}: {task.title}",
        "",
        f"- **Status:** `{task.status.value}`",
        f"- **Goal:** {task.goal or '-'}",
        f"- **Workspace:** `{task.workspace or '-'}`",
        f"- **Updated:** {task.updated_at}",
        "",
        "## Visual Map (Mermaid)",
        "",
        "```mermaid",
        export_mermaid(snapshot).rstrip(),
        "```",
        "",
        "## Nodes & Findings",
        "",
    ]

    artifacts_by_node: dict[str, list[Artifact]] = defaultdict(list)
    for a in snapshot.artifacts:
        artifacts_by_node[a.node_id].append(a)

    for n in snapshot.nodes:
        parent_str = f" (parent: `{n.parent_id}`)" if n.parent_id else " (root)"
        lines.append(f"### `{n.id}` [{n.status.value} / {n.type.value}] {n.title}{parent_str}")
        if n.session_id:
            lines.append(f"- **Session:** `{n.session_id}`")
        if n.summary:
            lines.append(f"- **Summary:** {n.summary}")
        arts = artifacts_by_node.get(n.id, [])
        if arts:
            lines.append("- **Artifacts:**")
            for a in arts:
                desc = f" — {a.description}" if a.description else ""
                lines.append(f"  - `{a.id}` ({a.kind.value}): `{a.uri}`{desc}")
                if a.content_preview:
                    lines.append(f"    > {a.content_preview}")
        lines.append("")

    if snapshot.edges:
        lines.append("## Cross-Branch Links\n")
        for e in snapshot.edges:
            note = f": {e.note}" if e.note else ""
            lines.append(f"- `{e.from_node}` --[{e.relation.value}]--> `{e.to_node}`{note}")
        lines.append("")

    if snapshot.sessions:
        lines.append("## Sessions\n")
        for s in snapshot.sessions:
            lines.append(
                f"- `{s.id}` ({s.agent_name or 'agent'}) [{s.status.value}] focus=`{s.focus_node_id or '-'}`"
                + (f" — {s.handoff_note}" if s.handoff_note else "")
            )
        lines.append("")

    return "\n".join(lines)
