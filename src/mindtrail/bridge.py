"""Local single-request JSON bridge. The host supplies identity, never the model."""
from __future__ import annotations

import json
import re
import sys

from .context import build_context_data, render_context_markdown
from .models import ArtifactKind, NodeStatus, NodeType, SessionStatus, TaskStatus
from .storage import MindTrailError, MindTrailStore


def field(params, name, limit=180, *, required=False):
    value = params.get(name, "")
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise MindTrailError(f"Invalid {name} (maximum {limit} characters)")
    value = value.strip()
    if required and not value:
        raise MindTrailError(f"Missing {name}")
    return value


def key(params, name="external"):
    value = field(params, name, 256, required=True)
    if not re.fullmatch(r"[a-z][a-z0-9_-]*:[^\s]+", value):
        raise MindTrailError("Expected a namespaced conversation ID")
    return value


# Best-effort masking for imported CLI notes before they leave this computer.
_PRIVATE = re.compile(
    r"(?i)(?:/(?:users|home)/[^\s]+|[a-z]:[\\/]users[\\/][^\s]+|https?://[^\s]+|"
    r"[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?:sk-|gh[pousr]_|github_pat_)[\w-]{12,}|"
    r"(?:bearer\s+|(?:password|token|api[_-]?key|secret)\s*[:=]\s*)[^\s]+)"
)


def brief(snapshot, session):
    """Only send curated task facts. No external IDs, local paths or attachment bytes."""
    safe = snapshot.model_copy(update={
        "task": snapshot.task.model_copy(update={"workspace": ""}),
        "artifacts": [],
        "sessions": [s.model_copy(update={"external_id": "", "title": ""}) for s in snapshot.sessions],
    })
    ctx = build_context_data(safe, focus_node_id=session.focus_node_id)
    recent = sorted((s for s in safe.sessions if s.handoff_note),
                    key=lambda s: (s.updated_at, s.id), reverse=True)[:3]
    handoffs = [f"{s.id} ({s.agent_name}): {s.handoff_note[:350]}" for s in recent]
    ctx["sessions"] = [s for s in ctx["sessions"] if s["status"] == "active"]
    for row in ctx["sessions"]:
        row["handoff_note"] = ""
    text = "\n".join([f"Session {session.id}", *handoffs, render_context_markdown(ctx, max_chars=3100)])
    return _PRIVATE.sub("[redacted]", text)[:4400]


def panel(store, task_id):
    snap = store.get_task_snapshot(task_id, include_events=False)
    result = snap.model_dump(mode="json", exclude={"events", "artifacts"})
    result["task"].pop("workspace", None)
    result["artifacts"] = [
        {"id": a.id, "node_id": a.node_id, "kind": a.kind.value, "uri": a.uri, "description": a.description}
        for a in snap.artifacts
    ]
    return result


def assign(store, params):
    """Resolve a spoken task reference without exposing a catalog to unrelated chats."""
    external = key(params)
    current = store.session_by_external(external)
    action = field(params, "action", required=True)
    if action == "current":
        return {"task": current.task_id, "session": current.id} if current else {"task": None}
    if action == "unbind":
        if not current:
            return {"task": None}
        return handle(store, {"op": "unbind", "external": external, "task": current.task_id})
    if action == "create":
        title = field(params, "title", required=True)
        if current and store.get_task(current.task_id).title == title:
            return {"task": current.task_id, "session": current.id, "existing": True}
        if current:
            raise MindTrailError(f"本会话已关联 {current.task_id}，切换前请先明确解除关联")
        task = store.create_task(title, goal=field(params, "goal", 1200))
    elif action == "bind":
        ref = field(params, "task", required=True)
        if re.fullmatch(r"[Tt]-\d+", ref):
            task = store.get_task(ref.upper())
        else:
            matches = [t for t in store.list_tasks() if t.title.casefold() == ref.casefold()]
            if len(matches) != 1:
                raise MindTrailError("未找到唯一匹配的任务，请向用户确认任务 ID")
            task = matches[0]
        if current and current.task_id != task.id:
            raise MindTrailError(f"本会话已关联 {current.task_id}，切换前请先明确解除关联")
    else:
        raise MindTrailError("未知任务操作")
    if task.status != TaskStatus.active:
        raise MindTrailError("任务已完成或归档")
    session = store.start_session(task.id, external_id=external, agent_name="DSH")
    return {"task": task.id, "session": session.id, "focus": session.focus_node_id,
            "text": brief(store.get_task_snapshot(task.id, include_events=False), session)}


def attach(store, session, node, params):
    uri = field(params, "uri", 400, required=True)
    kind = ArtifactKind(params.get("kind", "file"))
    if kind == ArtifactKind.commit:
        if not re.fullmatch("[a-fA-F0-9]{7,64}", uri):
            raise MindTrailError("请使用 Git 提交号")
    elif kind in {ArtifactKind.file, ArtifactKind.doc}:
        if ("\\" in uri or uri.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", uri)
                or "://" in uri or ".." in uri.split("/") or _PRIVATE.search(uri)
                or re.search(r"(?i)(?:^|/)(?:\.env(?:\.|$)|\.ssh/|\.git/|id_rsa|id_ed25519|credentials(?:\.|$))", uri)
                or re.search(r"(?i)\.(pem|p12|key)$", uri)):
            raise MindTrailError("请使用不含敏感信息的仓库相对路径")
    else:
        raise MindTrailError("仅支持相对文件、文档路径或提交号")
    description = field(params, "description", 400) or field(params, "summary", 400)
    art_id = field(params, "artifact")
    if art_id:
        return store.revise_artifact(art_id, node, session.id, kind, uri, description).id
    for art in store.list_artifacts(node_id=node):
        if art.uri == uri and art.kind == kind:
            return art.id
    return store.add_artifact(node, uri, kind, description, session_id=session.id).id


def handle(store: MindTrailStore, params: dict) -> dict:
    op = field(params, "op", required=True)
    if op in {"viewer", "sync", "preview"}:
        from .viewer import viewer_request
        return viewer_request(store, params)
    if op in {"list", "panel", "context"}:
        return dispatch(store, params)
    with store.transaction():
        if op == "task":
            return assign(store, params)
        return dispatch(store, params)


def dispatch(store: MindTrailStore, params: dict) -> dict:
    op = field(params, "op", required=True)
    if op == "list":
        return {"tasks": [t.model_dump(mode="json", exclude={"workspace"}) for t in store.list_tasks()],
                "bindings": {s.external_id: s.task_id for s in store.list_sessions() if s.external_id.startswith("dsh:")}}
    if op == "create":
        task = store.create_task(title=field(params, "title", required=True), goal=field(params, "goal", 1200))
        return {"task": task.id}
    if op == "delete":
        task_id = field(params, "task", required=True)
        if params.get("confirm") != task_id:
            raise MindTrailError("请确认要删除的任务编号")
        store.delete_task(task_id)
        return {"deleted": task_id}
    if op in {"panel", "status", "bind"}:
        task_id = field(params, "task", required=True)
        task = store.get_task(task_id)
        if op == "panel":
            return panel(store, task_id)
        if op == "status":
            store.update_task(task_id, status=TaskStatus(field(params, "status", required=True)))
            return {"task": task_id}
        if task.status != TaskStatus.active:
            raise MindTrailError("请先恢复任务")
        parent = field(params, "parent") or None
        focus = store.get_session(parent).focus_node_id if parent else None
        session = store.start_session(task_id, external_id=key(params), agent_name=field(params, "agent", 80),
                                      title=field(params, "title"), parent_session_id=parent, focus_node_id=focus)
        return {"task": task_id, "session": session.id}

    external = key(params)
    session = store.session_by_external(external)
    if op == "inherit" and not session:
        parent = store.session_by_external(key(params, "source"))
        if not parent or store.get_task(parent.task_id).status != TaskStatus.active:
            return {}
        session = store.start_session(parent.task_id, external_id=external, agent_name=field(params, "agent", 80),
                                      title=field(params, "title"), parent_session_id=parent.id,
                                      focus_node_id=parent.focus_node_id, inherited=True)
    if not session:
        if op == "context":
            return {}
        raise MindTrailError("请先关联 MindTrail 任务")
    task_id = session.task_id
    if params.get("task") and params["task"] != task_id:
        raise MindTrailError("会话与任务不匹配")
    identity = {"task": task_id, "session": session.id}
    if op == "inherit":
        return identity
    if op == "unbind":
        store.update_session(session.id, external_id="", status=SessionStatus.closed)
        return identity
    if store.get_task(task_id).status != TaskStatus.active:
        if op == "context":
            return {}
        raise MindTrailError("任务已结束或归档")
    if op == "context":
        node_id = field(params, "node")
        if node_id:
            node = store.get_node(node_id)
            if node.task_id != task_id:
                raise MindTrailError("节点不属于当前任务")
            info = {"node": node.model_dump(mode="json"),
                    "artifacts": [{"id": a.id, "kind": a.kind.value, "uri": a.uri, "description": a.description}
                                  for a in store.list_artifacts(node_id=node_id)]}
            return {**identity, "text": _PRIVATE.sub("[redacted]", json.dumps(info, ensure_ascii=False))[:6000]}
        return {**identity, "focus": session.focus_node_id,
                "text": brief(store.get_task_snapshot(task_id, include_events=False), session)}
    if op == "handoff":
        store.handoff_session(session.id, field(params, "summary", 1600, required=True), status=SessionStatus.paused)
        return identity
    if op not in {"add", "update", "revise", "focus", "artifact", "checkpoint"}:
        raise MindTrailError("Unsupported operation")
    node_id = field(params, "node")
    if node_id and store.get_node(node_id).task_id != task_id:
        raise MindTrailError("节点不属于当前任务")
    if op == "checkpoint":
        # Only the host can submit a fallback. A late result must never follow a rebind.
        if params.get("session") != session.id:
            return {}
        if not node_id:
            node_id = session.focus_node_id
            if node_id and store.get_node(node_id).status != NodeStatus.active:
                node_id = store.get_node(node_id).parent_id
            op = "add"
        else:
            op = "attach_only"
    if op == "add":
        node = store.add_node(task_id, field(params, "title", required=True), parent_id=node_id or None,
                              node_type=NodeType(params.get("kind", "explore")),
                              status=NodeStatus(params.get("status", "active")),
                              summary=field(params, "summary", 1600), session_id=session.id)
        node_id = node.id
    elif not node_id:
        raise MindTrailError("请先选择节点")
    elif op == "focus":
        store.focus_session(session.id, node_id)
    elif op in {"update", "revise"}:
        if "parent" in params:
            parent = field(params, "parent", required=True)
            store.move_node(node_id, None if parent == "root" else parent, session.id)
        summary = field(params, "summary", 1600) if "summary" in params else None
        store.update_node(node_id,
                          title=field(params, "title", required=True) if "title" in params else None,
                          node_type=NodeType(params["kind"]) if params.get("kind") else None,
                          status=NodeStatus(params["status"]) if params.get("status") else None,
                          summary=summary if op == "revise" else None,
                          append_summary=summary if op == "update" else None)
    artifact_ids = []
    if op == "artifact":
        artifact_ids.append(attach(store, session, node_id, params))
    files = params.get("files", [])
    if not isinstance(files, list) or len(files) > 24:
        raise MindTrailError("每次最多关联 24 个文件")
    for path in files:
        artifact_ids.append(attach(store, session, node_id, {"uri": path}))
    if session.status != SessionStatus.active and op != "attach_only" and params.get("op") != "checkpoint":
        store.update_session(session.id, status=SessionStatus.active)
    return {**identity, "node": node_id, "artifacts": artifact_ids}


def main():
    try:
        raw = sys.stdin.buffer.read(32769)
        if len(raw) > 32768:
            raise ValueError
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
        result = {"ok": True, "data": handle(MindTrailStore(), data)}
    except MindTrailError as exc:
        result = {"ok": False, "error": str(exc)[:200]}
    except (ValueError, TypeError, KeyError):
        result = {"ok": False, "error": "请求参数无效"}
    except Exception:
        result = {"ok": False, "error": "无法访问 MindTrail，请检查数据目录和版本"}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
