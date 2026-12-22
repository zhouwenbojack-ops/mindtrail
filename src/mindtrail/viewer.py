"""Read-only transport for the native MindTrail UI inside a sandboxed host panel."""
from pathlib import Path

from .storage import MindTrailError
from .visualizer import _serialize_snapshots, parse_file_uri, read_artifact_file, render_single_file_html


def revision(store):
    def stamp(path):
        try:
            info = path.stat()
            return f"{info.st_mtime_ns}-{info.st_size}"
        except FileNotFoundError:
            return "-"
    return ":".join(stamp(p) for p in (store.db_path, store.db_path.with_suffix(".db-wal"), store.events_path))


def preview(store, params):
    art = store.get_artifact(params["artifact"])
    node = store.get_node(art.node_id)
    owner = store.get_session(node.session_id) if node.session_id else None
    # The browser can only request an artifact ID. The host resolves live DSH workspaces.
    workspace = store.get_task(art.task_id).workspace
    if owner and owner.external_id.startswith("dsh:"):
        if "resolved" not in params:
            return {"resolve": owner.external_id}
        if params["resolved"] != owner.external_id:
            raise MindTrailError("来源会话已改变")
        workspace = params.get("cwd") or workspace
    error = {"ok": False, "error": "只可预览已打开工作区内的普通项目文件，请在原会话查看此产物。"}
    if not workspace or not Path(workspace).is_absolute():
        return error
    root = Path(workspace).resolve()
    rel = Path(parse_file_uri(art.uri)[0])
    path = (root / rel).resolve()
    if (root in (Path.home(), Path(root.anchor)) or rel.is_absolute() or not path.is_relative_to(root)
            or any(part.startswith(".") for part in path.relative_to(root).parts + rel.parts)
            or path.name.lower().startswith(("credentials", "id_rsa", "id_ed25519"))
            or path.suffix.lower() in {".key", ".pem", ".p12", ".db", ".sqlite"}
            or not path.is_file() or path.stat().st_size > 2_000_000):
        return error
    result = read_artifact_file(art, workspace=str(root))
    if not result.get("ok"):
        return error
    result["path"] = str(rel)
    return result


def viewer_request(store, params):
    if params["op"] == "preview":
        return preview(store, params)
    stamp = revision(store)
    if params["op"] == "sync" and params.get("revision") == stamp:
        return {"revision": stamp}
    current = store.session_by_external(params.get("external", ""))
    snaps = store.get_all_snapshots()
    for snap in snaps:
        snap.task.workspace = ""
        for s in snap.sessions:
            s.external_id = ""
        for e in snap.events:
            e.payload = {"id": e.payload.get("id", e.payload.get("node_id", ""))}
    task = current.task_id if current else next((s.task.id for s in snaps if s.task.status.value == "active"), None)
    result = {"revision": stamp, "task": task}
    if params["op"] == "viewer":
        result["html"] = render_single_file_html(snaps, initial_task_id=task, live_mode=True,
                                                  embed_files=False, host_panel=True,
                                                  allow_delete=params.get("allowDelete") is True)
    else:
        result["snapshots"] = _serialize_snapshots(snaps)
    return result
