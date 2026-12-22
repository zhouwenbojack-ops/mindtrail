"""Typer CLI entry point for MindTrail."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

import typer
from rich.console import Console
from rich.table import Table

from mindtrail import __version__
from mindtrail.context import build_context_data, render_context_markdown
from mindtrail.exporters import build_rich_tree, export_markdown, export_mermaid
from mindtrail.models import (
    ArtifactKind,
    EdgeRelation,
    NodeStatus,
    NodeType,
    SessionStatus,
    TaskStatus,
)
from mindtrail.skill_template import SKILL_MD_CONTENT
from mindtrail.storage import (
    SESSION_MARKER_FILENAME,
    MindTrailError,
    MindTrailStore,
    resolve_default_session,
)
from mindtrail.visualizer import render_single_file_html, serve_ui

app = typer.Typer(
    name="mindtrail",
    help="Agent-first CLI for tracking long-horizon AI exploration graphs, cross-session handoffs, artifacts, and interactive DAG roadmaps.",
    no_args_is_help=True,
)
task_app = typer.Typer(help="Manage top-level exploration tasks.", no_args_is_help=True)
session_app = typer.Typer(help="Manage cross-session bindings and handoffs.", no_args_is_help=True)
node_app = typer.Typer(help="Manage exploration nodes, branches, and cross-links.", no_args_is_help=True)
artifact_app = typer.Typer(help="Bind and inspect stage artifacts on nodes.", no_args_is_help=True)

app.add_typer(task_app, name="task")
app.add_typer(session_app, name="session")
app.add_typer(node_app, name="node")
app.add_typer(artifact_app, name="artifact")

console = Console()
err_console = Console(stderr=True)


class _State:
    data_dir: Optional[Path] = None
    json_output: bool = False


state = _State()


def _get_store() -> MindTrailStore:
    return MindTrailStore(data_dir=state.data_dir)


def _is_json(local_json: bool = False) -> bool:
    return local_json or state.json_output or os.environ.get("MINDTRAIL_JSON") == "1"


def _emit_json(data: Any) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2))


def _fail(msg: str, local_json: bool = False) -> None:
    if _is_json(local_json):
        typer.echo(json.dumps({"error": msg}, ensure_ascii=False))
    else:
        err_console.print(f"[bold red]Error:[/] {msg}")
    raise typer.Exit(code=1)


def _parse_tags(tags: Optional[str]) -> list[str]:
    if not tags:
        return []
    return [t.strip() for t in tags.split(",") if t.strip()]


def _flatten_id_list(values: Optional[list[str]]) -> list[str]:
    """Flatten repeatable CLI options that may also contain comma-separated IDs."""
    if not values:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in values:
        for part in item.split(","):
            pid = part.strip()
            if pid and pid not in seen:
                seen.add(pid)
                out.append(pid)
    return out


def _resolve_session_arg(
    store: MindTrailStore,
    explicit_session: Optional[str],
    task_id: Optional[str] = None,
) -> Optional[str]:
    if explicit_session is not None:
        return explicit_session
    inferred, _ = resolve_default_session(store, task_id=task_id)
    return inferred


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"mindtrail {__version__}")
        raise typer.Exit()


@app.callback()
def main_callback(
    data_dir: Optional[Path] = typer.Option(
        None,
        "--data-dir",
        "-d",
        envvar="MINDTRAIL_DIR",
        help="Storage directory (defaults to ~/.mindtrail).",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit machine-readable JSON output.",
    ),
    version: Optional[bool] = typer.Option(
        None,
        "--version",
        "-v",
        callback=_version_callback,
        is_eager=True,
        help="Show version and exit.",
    ),
) -> None:
    state.data_dir = data_dir
    state.json_output = json_output


# ======================================================================
# task commands
# ======================================================================
@task_app.command("create")
def task_create(
    title: str = typer.Argument(..., help="Short title of the exploration task."),
    goal: str = typer.Option("", "--goal", "-g", help="Goal or acceptance criteria."),
    workspace: str = typer.Option(
        "", "--workspace", "-w", help="Associated repository/workspace path."
    ),
    tags: Optional[str] = typer.Option(None, "--tags", help="Comma-separated tags."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    try:
        store = _get_store()
        task = store.create_task(
            title=title, goal=goal, workspace=workspace, tags=_parse_tags(tags)
        )
        if _is_json(json_out):
            _emit_json(task.model_dump(mode="json"))
        else:
            console.print(
                f"[bold green]Created task[/] [bold magenta]{task.id}[/]: {task.title} "
                f"[dim](store: {store.data_dir})[/]"
            )
    except MindTrailError as e:
        _fail(str(e), json_out)


@task_app.command("list")
def task_list(
    status: Optional[TaskStatus] = typer.Option(None, "--status", "-s", help="Filter by status."),
    workspace: Optional[str] = typer.Option(None, "--workspace", "-w", help="Filter by workspace."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    store = _get_store()
    tasks = store.list_tasks(status=status, workspace=workspace)
    if _is_json(json_out):
        _emit_json([t.model_dump(mode="json") for t in tasks])
        return
    if not tasks:
        console.print(f"[dim]No tasks found in {store.data_dir}.[/]")
        return
    table = Table(title=f"MindTrail Tasks ({store.data_dir})")
    table.add_column("ID", style="bold magenta")
    table.add_column("Status")
    table.add_column("Title", style="bold")
    table.add_column("Workspace", style="dim")
    table.add_column("Updated", style="dim")
    for t in tasks:
        table.add_row(t.id, t.status.value, t.title, t.workspace or "-", t.updated_at[:19])
    console.print(table)


@task_app.command("delete")
def task_delete(
    task_id: str = typer.Argument(..., help="Exact task ID, e.g. T-01."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm permanent deletion without prompting."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON. Requires --yes."),
) -> None:
    """Permanently delete a task, its graph and bindings. Keep external files and event history."""
    try:
        store = _get_store()
        task = store.get_task(task_id)
        if not yes:
            if _is_json(json_out):
                _fail("Task deletion requires --yes in JSON mode.", json_out)
            typer.confirm(
                f"Permanently delete {task.id} {task.title!r}, including all nodes, "
                "session bindings and artifact references? This cannot be undone.",
                abort=True,
            )
        store.delete_task(task.id)
        if _is_json(json_out):
            _emit_json({"deleted": task.id})
        else:
            typer.echo(f"Deleted {task.id}")
    except MindTrailError as e:
        _fail(str(e), json_out)


@task_app.command("update")
def task_update(
    task_id: str = typer.Argument(..., help="Task ID, e.g. T-01."),
    title: Optional[str] = typer.Option(None, "--title", help="New title."),
    goal: Optional[str] = typer.Option(None, "--goal", "-g", help="New goal."),
    status: Optional[TaskStatus] = typer.Option(None, "--status", "-s", help="New status."),
    workspace: Optional[str] = typer.Option(None, "--workspace", "-w", help="New workspace."),
    tags: Optional[str] = typer.Option(None, "--tags", help="Comma-separated tags."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    try:
        store = _get_store()
        task = store.update_task(
            task_id=task_id,
            title=title,
            goal=goal,
            status=status,
            workspace=workspace,
            tags=_parse_tags(tags) if tags is not None else None,
        )
        if _is_json(json_out):
            _emit_json(task.model_dump(mode="json"))
        else:
            console.print(f"[bold green]Updated[/] {task.id} \\[{task.status.value}] {task.title}")
    except MindTrailError as e:
        _fail(str(e), json_out)


# ======================================================================
# session commands
# ======================================================================
@session_app.command("start")
def session_start(
    task_id: str = typer.Argument(..., help="Task ID to attach to."),
    node: Optional[str] = typer.Option(None, "--node", "-n", help="Initial focus node ID."),
    from_session: Optional[str] = typer.Option(
        None, "--from-session", help="Parent session ID if branched from another session."
    ),
    agent: str = typer.Option("", "--agent", "-a", help="Agent name (e.g. antigravity, claude-code)."),
    title: str = typer.Option("", "--title", "-t", help="Short label describing this session or branch."),
    external_id: str = typer.Option(
        "", "--external-id", "--conv-id", help="Optional IDE/Agent conversation ID for traceability."
    ),
    note: str = typer.Option("", "--note", help="Initial note."),
    save_local: bool = typer.Option(
        False,
        "--save-local",
        help=f"Write the new session ID to ./{SESSION_MARKER_FILENAME} for automatic inference.",
    ),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    try:
        store = _get_store()
        sess = store.start_session(
            task_id=task_id,
            focus_node_id=node,
            parent_session_id=from_session,
            agent_name=agent,
            title=title,
            external_id=external_id,
            handoff_note=note,
        )
        if save_local:
            marker_path = Path.cwd() / SESSION_MARKER_FILENAME
            marker_path.write_text(f"{sess.id}\n", encoding="utf-8")
        if _is_json(json_out):
            _emit_json(sess.model_dump(mode="json"))
        else:
            console.print(
                f"[bold green]Started session[/] [bold cyan]{sess.id}[/] on [magenta]{sess.task_id}[/]"
                + (f" ({sess.title})" if sess.title else "")
                + (f" focus={sess.focus_node_id}" if sess.focus_node_id else "")
                + (f" [dim](saved to {SESSION_MARKER_FILENAME})[/]" if save_local else "")
            )
    except MindTrailError as e:
        _fail(str(e), json_out)


@session_app.command("current")
def session_current(
    task_id: Optional[str] = typer.Option(None, "--task", "-t", help="Optional task ID to scope inference."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    """Show the currently inferred default session (from MINDTRAIL_SESSION, .mindtrail-session, or workspace)."""
    store = _get_store()
    sid, source = resolve_default_session(store, task_id=task_id)
    if sid is None:
        if _is_json(json_out):
            _emit_json({"session": None, "source": ""})
        else:
            console.print("[dim]No default session inferred.[/]")
        return
    sess = store.get_session(sid)
    if _is_json(json_out):
        _emit_json({"session": sess.model_dump(mode="json"), "source": source})
    else:
        console.print(
            f"[bold cyan]{sess.id}[/] on [magenta]{sess.task_id}[/] "
            f"\\[{sess.status.value}] {sess.title or '-'} [dim](source: {source})[/]"
        )


@session_app.command("update")
def session_update(
    session_id: str = typer.Argument(..., help="Session ID, e.g. s-01."),
    title: Optional[str] = typer.Option(None, "--title", "-t", help="Session title."),
    external_id: Optional[str] = typer.Option(None, "--external-id", "--conv-id", help="External conversation ID."),
    status: Optional[SessionStatus] = typer.Option(None, "--status", "-s", help="Session status."),
    note: Optional[str] = typer.Option(None, "--note", "-m", help="Handoff note."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    try:
        store = _get_store()
        sess = store.update_session(
            session_id=session_id,
            title=title,
            external_id=external_id,
            status=status,
            handoff_note=note,
        )
        if _is_json(json_out):
            _emit_json(sess.model_dump(mode="json"))
        else:
            console.print(f"[bold green]Updated session[/] [bold cyan]{sess.id}[/] \\[{sess.status.value}] {sess.title}")
    except MindTrailError as e:
        _fail(str(e), json_out)


@session_app.command("list")
def session_list(
    task_id: Optional[str] = typer.Option(None, "--task", "-t", help="Filter by task ID."),
    status: Optional[SessionStatus] = typer.Option(None, "--status", "-s", help="Filter by status."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    store = _get_store()
    sessions = store.list_sessions(task_id=task_id, status=status)
    if _is_json(json_out):
        _emit_json([s.model_dump(mode="json") for s in sessions])
        return
    if not sessions:
        console.print("[dim]No sessions found.[/]")
        return
    table = Table(title="Sessions")
    table.add_column("ID", style="bold cyan")
    table.add_column("Task", style="magenta")
    table.add_column("Status")
    table.add_column("Agent")
    table.add_column("Title")
    table.add_column("Focus")
    table.add_column("From")
    table.add_column("Conv ID", style="dim")
    for s in sessions:
        table.add_row(
            s.id,
            s.task_id,
            s.status.value,
            s.agent_name or "-",
            s.title or "-",
            s.focus_node_id or "-",
            s.parent_session_id or "-",
            (s.external_id[:12] + "…") if len(s.external_id) > 13 else (s.external_id or "-"),
        )
    console.print(table)


@session_app.command("focus")
def session_focus(
    session_id: str = typer.Argument(..., help="Session ID, e.g. s-01."),
    node_id: str = typer.Argument(..., help="Node ID to focus on."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    try:
        store = _get_store()
        sess = store.focus_session(session_id, node_id)
        if _is_json(json_out):
            _emit_json(sess.model_dump(mode="json"))
        else:
            console.print(f"[bold green]Session {sess.id}[/] now focused on [bold]{node_id}[/]")
    except MindTrailError as e:
        _fail(str(e), json_out)


@session_app.command("handoff")
def session_handoff(
    session_id: str = typer.Argument(..., help="Session ID, e.g. s-01."),
    summary: str = typer.Option(..., "--summary", "-m", help="Handoff summary for the next agent/human."),
    status: SessionStatus = typer.Option(SessionStatus.closed, "--status", "-s", help="paused or closed."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    try:
        store = _get_store()
        sess = store.handoff_session(session_id, summary=summary, status=status)
        if _is_json(json_out):
            _emit_json(sess.model_dump(mode="json"))
        else:
            console.print(f"[bold green]Handoff saved[/] for {sess.id} \\[{sess.status.value}]")
    except MindTrailError as e:
        _fail(str(e), json_out)


# ======================================================================
# node commands
# ======================================================================
@node_app.command("add")
def node_add(
    task_id: str = typer.Argument(..., help="Task ID, e.g. T-01."),
    title: str = typer.Argument(..., help="Short node title."),
    parent: Optional[list[str]] = typer.Option(
        None,
        "--parent",
        "-p",
        help="Parent node ID(s). Repeat -p or comma-separate for multi-parent DAG merge.",
    ),
    node_type: NodeType = typer.Option(NodeType.explore, "--type", "-t", help="Node type."),
    status: NodeStatus = typer.Option(NodeStatus.todo, "--status", "-s", help="Node status."),
    summary: str = typer.Option("", "--summary", "-m", help="Reasoning, findings, or failure reason."),
    session: Optional[str] = typer.Option(None, "--session", help="Session ID."),
    tags: Optional[str] = typer.Option(None, "--tags", help="Comma-separated tags."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    try:
        store = _get_store()
        parent_ids = _flatten_id_list(parent)
        primary_parent = parent_ids[0] if parent_ids else None
        extra_parents = parent_ids[1:] if len(parent_ids) > 1 else []
        for ep in extra_parents:
            ep_node = store.get_node(ep)
            if ep_node.task_id != task_id:
                raise MindTrailError(
                    f"Parent node '{ep}' belongs to task '{ep_node.task_id}', not '{task_id}'."
                )

        resolved_session = _resolve_session_arg(store, session, task_id=task_id)
        node = store.add_node(
            task_id=task_id,
            title=title,
            parent_id=primary_parent,
            node_type=node_type,
            status=status,
            summary=summary,
            session_id=resolved_session,
            tags=_parse_tags(tags),
        )
        for ep in extra_parents:
            store.link_nodes(
                from_node=node.id,
                to_node=ep,
                relation=EdgeRelation.depends_on,
                note="multi-parent merge",
                session_id=resolved_session,
            )
        if _is_json(json_out):
            payload = node.model_dump(mode="json")
            if extra_parents:
                payload["depends_on"] = extra_parents
            _emit_json(payload)
        else:
            extra_str = f" [dim](+depends_on: {', '.join(extra_parents)})[/]" if extra_parents else ""
            console.print(
                f"[bold green]Added node[/] [bold]{node.id}[/] \\[{node.status.value}/{node.type.value}] {node.title}{extra_str}"
            )
    except MindTrailError as e:
        _fail(str(e), json_out)


@node_app.command("branch")
def node_branch(
    parent_node_id: str = typer.Argument(..., help="Existing node ID to branch from."),
    title: str = typer.Argument(..., help="Short title for the new branch node."),
    depends_on: Optional[list[str]] = typer.Option(
        None,
        "--depends-on",
        help="Additional upstream node ID(s) this branch also builds upon.",
    ),
    node_type: NodeType = typer.Option(NodeType.explore, "--type", "-t", help="Node type."),
    status: NodeStatus = typer.Option(NodeStatus.active, "--status", "-s", help="Initial status."),
    summary: str = typer.Option("", "--summary", "-m", help="Initial reasoning or goal."),
    session: Optional[str] = typer.Option(None, "--session", help="Session ID."),
    tags: Optional[str] = typer.Option(None, "--tags", help="Comma-separated tags."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    try:
        store = _get_store()
        parent_node = store.get_node(parent_node_id)
        extra_deps = [d for d in _flatten_id_list(depends_on) if d != parent_node_id]
        for dep in extra_deps:
            dep_node = store.get_node(dep)
            if dep_node.task_id != parent_node.task_id:
                raise MindTrailError(
                    f"Dependency node '{dep}' belongs to task '{dep_node.task_id}', not '{parent_node.task_id}'."
                )

        resolved_session = _resolve_session_arg(store, session, task_id=parent_node.task_id)
        node = store.branch_node(
            parent_node_id=parent_node_id,
            title=title,
            node_type=node_type,
            status=status,
            summary=summary,
            session_id=resolved_session,
            tags=_parse_tags(tags),
        )
        for dep in extra_deps:
            store.link_nodes(
                from_node=node.id,
                to_node=dep,
                relation=EdgeRelation.depends_on,
                note="multi-parent merge",
                session_id=resolved_session,
            )
        if _is_json(json_out):
            payload = node.model_dump(mode="json")
            if extra_deps:
                payload["depends_on"] = extra_deps
            _emit_json(payload)
        else:
            extra_str = f" [dim](+depends_on: {', '.join(extra_deps)})[/]" if extra_deps else ""
            console.print(
                f"[bold green]Branched[/] [bold]{node.id}[/] from [cyan]{parent_node_id}[/]: {node.title}{extra_str}"
            )
    except MindTrailError as e:
        _fail(str(e), json_out)


@node_app.command("update")
def node_update(
    node_id: str = typer.Argument(..., help="Node ID, e.g. n-01."),
    title: Optional[str] = typer.Option(None, "--title", help="New title."),
    node_type: Optional[NodeType] = typer.Option(None, "--type", "-t", help="New node type."),
    status: Optional[NodeStatus] = typer.Option(None, "--status", "-s", help="New status."),
    summary: Optional[str] = typer.Option(None, "--summary", "-m", help="Replace summary."),
    append_summary: Optional[str] = typer.Option(None, "--append", help="Append a line to summary."),
    session: Optional[str] = typer.Option(None, "--session", help="Session ID."),
    tags: Optional[str] = typer.Option(None, "--tags", help="Comma-separated tags."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    try:
        store = _get_store()
        existing = store.get_node(node_id)
        resolved_session = _resolve_session_arg(store, session, task_id=existing.task_id)
        node = store.update_node(
            node_id=node_id,
            title=title,
            node_type=node_type,
            status=status,
            summary=summary,
            append_summary=append_summary,
            session_id=resolved_session,
            tags=_parse_tags(tags) if tags is not None else None,
        )
        if _is_json(json_out):
            _emit_json(node.model_dump(mode="json"))
        else:
            console.print(
                f"[bold green]Updated[/] [bold]{node.id}[/] \\[{node.status.value}/{node.type.value}] {node.title}"
            )
    except MindTrailError as e:
        _fail(str(e), json_out)


@node_app.command("link")
def node_link(
    from_node: str = typer.Argument(..., help="Source node ID."),
    to_node: str = typer.Argument(..., help="Target node ID."),
    rel: EdgeRelation = typer.Option(EdgeRelation.relates_to, "--rel", "-r", help="Edge relation."),
    note: str = typer.Option("", "--note", "-m", help="Explanation of the relationship."),
    session: Optional[str] = typer.Option(None, "--session", help="Session ID."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    try:
        store = _get_store()
        src_node = store.get_node(from_node)
        resolved_session = _resolve_session_arg(store, session, task_id=src_node.task_id)
        edge = store.link_nodes(
            from_node=from_node,
            to_node=to_node,
            relation=rel,
            note=note,
            session_id=resolved_session,
        )
        if _is_json(json_out):
            _emit_json(edge.model_dump(mode="json"))
        else:
            console.print(
                f"[bold green]Linked[/] {edge.from_node} --\\[{edge.relation.value}]--> {edge.to_node}"
            )
    except MindTrailError as e:
        _fail(str(e), json_out)


@node_app.command("list")
def node_list(
    task_id: str = typer.Argument(..., help="Task ID."),
    status: Optional[NodeStatus] = typer.Option(None, "--status", "-s", help="Filter by status."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    try:
        store = _get_store()
        store.get_task(task_id)
        nodes = store.list_nodes(task_id=task_id, status=status)
        if _is_json(json_out):
            _emit_json([n.model_dump(mode="json") for n in nodes])
            return
        if not nodes:
            console.print("[dim]No nodes found.[/]")
            return
        table = Table(title=f"Nodes in {task_id}")
        table.add_column("ID", style="bold")
        table.add_column("Parent", style="dim")
        table.add_column("Status")
        table.add_column("Type")
        table.add_column("Session", style="cyan")
        table.add_column("Title")
        for n in nodes:
            table.add_row(
                n.id,
                n.parent_id or "-",
                n.status.value,
                n.type.value,
                n.session_id or "-",
                n.title,
            )
        console.print(table)
    except MindTrailError as e:
        _fail(str(e), json_out)


# ======================================================================
# artifact commands
# ======================================================================
@artifact_app.command("add")
def artifact_add(
    node_id: str = typer.Argument(..., help="Node ID to attach artifact to."),
    uri: str = typer.Option(..., "--uri", "-u", help="File path (with optional :lines), commit SHA, URL, or snippet label."),
    kind: ArtifactKind = typer.Option(ArtifactKind.file, "--kind", "-k", help="Artifact kind."),
    desc: str = typer.Option("", "--desc", "-m", help="Short description of this artifact."),
    preview: str = typer.Option("", "--preview", help="Optional inline snippet/benchmark/log preview."),
    session: Optional[str] = typer.Option(None, "--session", help="Session ID."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    try:
        store = _get_store()
        target_node = store.get_node(node_id)
        resolved_session = _resolve_session_arg(store, session, task_id=target_node.task_id)
        art = store.add_artifact(
            node_id=node_id,
            uri=uri,
            kind=kind,
            description=desc,
            content_preview=preview,
            session_id=resolved_session,
        )
        if _is_json(json_out):
            _emit_json(art.model_dump(mode="json"))
        else:
            console.print(
                f"[bold green]Attached[/] [blue]{art.id}[/] ({art.kind.value}) to [bold]{art.node_id}[/]: {art.uri}"
            )
    except MindTrailError as e:
        _fail(str(e), json_out)


@artifact_app.command("list")
def artifact_list(
    node_id: Optional[str] = typer.Option(None, "--node", "-n", help="Filter by node ID."),
    task_id: Optional[str] = typer.Option(None, "--task", "-t", help="Filter by task ID."),
    json_out: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    store = _get_store()
    arts = store.list_artifacts(node_id=node_id, task_id=task_id)
    if _is_json(json_out):
        _emit_json([a.model_dump(mode="json") for a in arts])
        return
    if not arts:
        console.print("[dim]No artifacts found.[/]")
        return
    table = Table(title="Artifacts")
    table.add_column("ID", style="blue")
    table.add_column("Node", style="bold")
    table.add_column("Kind")
    table.add_column("URI")
    table.add_column("Description")
    for a in arts:
        table.add_row(a.id, a.node_id, a.kind.value, a.uri, a.description or "-")
    console.print(table)


# ======================================================================
# context, show, export, ui, skill
# ======================================================================
@app.command("context")
def cmd_context(
    task_id: str = typer.Argument(..., help="Task ID to build context briefing for."),
    focus: Optional[str] = typer.Option(None, "--focus", "-f", help="Optional focus node ID."),
    budget: int = typer.Option(8000, "--budget", "-b", help="Max character budget for Markdown output."),
    json_out: bool = typer.Option(False, "--json", help="Output structured JSON briefing."),
) -> None:
    """Generate a compact anti-pitfall context briefing for AI agents."""
    try:
        store = _get_store()
        snapshot = store.get_task_snapshot(task_id)
        ctx = build_context_data(snapshot, focus_node_id=focus)
        if _is_json(json_out):
            _emit_json(ctx)
        else:
            typer.echo(render_context_markdown(ctx, max_chars=budget))
    except MindTrailError as e:
        _fail(str(e), json_out)


@app.command("show")
def cmd_show(
    task_id: str = typer.Argument(..., help="Task ID to visualize in terminal."),
) -> None:
    """Render a color-coded exploration tree in the terminal."""
    try:
        store = _get_store()
        snapshot = store.get_task_snapshot(task_id)
        console.print(build_rich_tree(snapshot))
    except MindTrailError as e:
        _fail(str(e))


@app.command("export")
def cmd_export(
    task_id: Optional[str] = typer.Argument(
        None, help="Task ID to export (omit with --format html/json to export all tasks)."
    ),
    fmt: str = typer.Option(
        "html", "--format", "-f", help="Export format: html | mermaid | md | json."
    ),
    output: Optional[Path] = typer.Option(
        None, "--output", "-o", help="Output file path (prints to stdout if omitted)."
    ),
) -> None:
    """Export a task (or all tasks) to standalone single-file HTML, Mermaid, Markdown, or JSON."""
    try:
        store = _get_store()
        fmt_lower = fmt.lower()
        if fmt_lower == "html":
            snaps = [store.get_task_snapshot(task_id)] if task_id else store.get_all_snapshots()
            content = render_single_file_html(snaps, initial_task_id=task_id, live_mode=False)
        elif fmt_lower == "json":
            if task_id:
                content = json.dumps(
                    store.get_task_snapshot(task_id).model_dump(mode="json"),
                    ensure_ascii=False,
                    indent=2,
                )
            else:
                content = json.dumps(
                    [s.model_dump(mode="json") for s in store.get_all_snapshots()],
                    ensure_ascii=False,
                    indent=2,
                )
        elif fmt_lower == "mermaid":
            if not task_id:
                _fail("task_id is required for mermaid export.")
                return
            content = export_mermaid(store.get_task_snapshot(task_id))
        elif fmt_lower in ("md", "markdown"):
            if not task_id:
                _fail("task_id is required for markdown export.")
                return
            content = export_markdown(store.get_task_snapshot(task_id))
        else:
            _fail(f"Unsupported format '{fmt}'. Choose from: html, mermaid, md, json.")
            return

        if output is not None:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(content, encoding="utf-8")
            console.print(f"[bold green]Exported {fmt_lower}[/] to [cyan]{output}[/]")
        else:
            typer.echo(content)
    except MindTrailError as e:
        _fail(str(e))


@app.command("ui")
def cmd_ui(
    task_id: Optional[str] = typer.Option(None, "--task", "-t", help="Initial task ID to focus."),
    host: str = typer.Option("127.0.0.1", "--host", help="Bind host."),
    port: int = typer.Option(8765, "--port", "-p", help="Preferred bind port (auto-increments if busy)."),
    no_browser: bool = typer.Option(False, "--no-browser", help="Do not auto-open browser."),
) -> None:
    """Launch a zero-dependency local web server with live-refreshing interactive DAG."""
    store = _get_store()

    def _on_ready(url: str, actual_port: int, fell_back: bool) -> None:
        if fell_back:
            console.print(
                f"[yellow]Port {port} is already in use; switched to {actual_port}.[/]"
            )
        console.print(
            f"[bold green]MindTrail UI running[/] at [link={url}]{url}[/] "
            f"[dim](store: {store.data_dir}, Ctrl+C to stop)[/]"
        )

    try:
        serve_ui(
            store=store,
            task_id=task_id,
            host=host,
            port=port,
            open_browser=not no_browser,
            on_ready=_on_ready,
        )
    except (MindTrailError, OSError) as e:
        _fail(str(e))


@app.command("skill")
def cmd_skill(
    output: Optional[Path] = typer.Option(
        None,
        "--output",
        "-o",
        help="Write SKILL.md to this path (e.g. ~/.agents/skills/mindtrail/SKILL.md). Prints to stdout if omitted.",
    ),
) -> None:
    """Generate the SKILL.md guide for AI agents."""
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(SKILL_MD_CONTENT, encoding="utf-8")
        console.print(f"[bold green]Wrote SKILL.md[/] to [cyan]{output}[/]")
    else:
        typer.echo(SKILL_MD_CONTENT)


if __name__ == "__main__":
    app()
