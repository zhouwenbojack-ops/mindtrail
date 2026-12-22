"""Pure single-file offline HTML interactive DAG visualizer & lightweight stdlib server."""

from __future__ import annotations

import errno
import json
import re
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse

from markdown_it import MarkdownIt

from mindtrail.models import Artifact, ArtifactKind, TaskSnapshot
from mindtrail.storage import MindTrailError, MindTrailStore

MAX_PREVIEW_BYTES = 128 * 1024  # 128 KB per file preview
LINE_RANGE_RE = re.compile(r"^(.*):(\d+)(?:-(\d+))?$")
_MD_ENGINE = MarkdownIt("commonmark", {"html": False, "breaks": True}).enable(
    ["table", "strikethrough"]
)
_BARE_URL_RE = re.compile(r"(^|[\s(（:：])(https?://[^\s<)）\]]+)")
_SECTION_LEAD_RE = re.compile(
    r"([。；;])\s*((?:核心结论|结论|根因明确|根因|规律|拆解|同时)[^：:\n]{0,8}[：:])"
)


def _normalize_legacy_summary(text: str) -> str:
    """Turn dense single-line legacy summaries into clean Markdown blocks before rendering."""
    s = text.strip()
    if not s or "\n" in s:
        return s

    # 1. Parenthesized numbering: (1) ... (2) ... or （1）...（2）...
    if re.search(r"(?:^|[。；;：:\s])[(（]1[)）]\s*", s) and re.search(
        r"[。；;\s][(（]2[)）]\s*", s
    ):
        s = re.sub(r"([。；;：:])\s*(?=[(（]\d+[)）]\s*)", r"\1\n", s)
        s = re.sub(r"(?m)^[(（](\d+)[)）]\s*", r"\1. ", s)
        s = re.sub(r"\s+[(（](\d+)[)）]\s*", r"\n\1. ", s)
        return s

    # 2. Half-parenthesis numbering: 1) ... 2) ... (including after Chinese colon ：)
    if re.search(r"(?:^|[。；;：:\s])1\)\s*", s) and re.search(
        r"[。；;\s]2\)\s*", s
    ):
        s = re.sub(r"([。；;：:])\s*(?=\d+\)\s*)", r"\1\n", s)
        s = re.sub(r"(?m)^(\d+)\)\s*", r"\1. ", s)
        return s

    # 3. Multi-clause Chinese summaries separated by >=2 Chinese semicolons
    if s.count("；") >= 2:
        parts = [p.strip() for p in s.split("；") if p.strip()]
        return "\n".join(f"- {p}" for p in parts)

    # 4. Break long paragraphs on explicit conclusion / root-cause / breakdown lead-ins
    if len(s) >= 80 and _SECTION_LEAD_RE.search(s):
        s = _SECTION_LEAD_RE.sub(r"\1\n\n**\2** ", s)

    return s


def render_markdown_html(text: str, normalize_legacy: bool = False) -> str:
    """Render Markdown to safe HTML via markdown-it-py (GFM tables + strikethrough)."""
    if not text or not text.strip():
        return ""
    src = _normalize_legacy_summary(text) if normalize_legacy else text

    # Convert bare http(s) URLs outside fenced/inline code into CommonMark autolinks
    def _autolink_outside_code(md_text: str) -> str:
        segments = re.split(r"(```[\s\S]*?```|`[^`\n]+`)", md_text)
        for i in range(0, len(segments), 2):
            segments[i] = _BARE_URL_RE.sub(r"\1<\2>", segments[i])
        return "".join(segments)

    html = _MD_ENGINE.render(_autolink_outside_code(src))
    html = html.replace("<a href=", '<a target="_blank" rel="noopener noreferrer" href=')
    return html


def _serialize_snapshots(snapshots: list[TaskSnapshot]) -> list[dict[str, Any]]:
    """Serialize TaskSnapshots with pre-rendered Markdown HTML for node summaries."""
    result: list[dict[str, Any]] = []
    for snap in snapshots:
        d = snap.model_dump(mode="json")
        for node in d.get("nodes", []):
            node["summary_html"] = render_markdown_html(
                node.get("summary", ""), normalize_legacy=True
            )
        result.append(d)
    return result


def parse_file_uri(uri: str) -> tuple[str, Optional[int], Optional[int]]:
    """Parse 'path/to/file.py:10-40' into (path, start_line, end_line)."""
    m = LINE_RANGE_RE.match(uri.strip())
    if m:
        path_str = m.group(1)
        start = int(m.group(2))
        end = int(m.group(3)) if m.group(3) else start
        return path_str, start, end
    return uri.strip(), None, None


def read_artifact_file(
    artifact: Artifact,
    workspace: str = "",
    max_bytes: int = MAX_PREVIEW_BYTES,
) -> dict[str, Any]:
    """Safely read a local file referenced by a registered artifact."""
    if artifact.kind not in (ArtifactKind.file, ArtifactKind.doc):
        return {
            "ok": False,
            "error": f"Artifact kind '{artifact.kind.value}' is not a local file.",
        }
    raw_path, start_line, end_line = parse_file_uri(artifact.uri)
    p = Path(raw_path).expanduser()
    if not p.is_absolute() and workspace:
        p = Path(workspace).expanduser() / p
    try:
        resolved = p.resolve()
    except Exception as e:
        return {"ok": False, "error": f"Invalid path: {e}"}

    if not resolved.exists() or not resolved.is_file():
        return {"ok": False, "error": f"File not found: {resolved}"}

    try:
        raw_bytes = resolved.read_bytes()
    except Exception as e:
        return {"ok": False, "error": f"Cannot read file: {e}"}

    truncated = False
    if len(raw_bytes) > max_bytes:
        raw_bytes = raw_bytes[:max_bytes]
        truncated = True

    if b"\x00" in raw_bytes[:1024]:
        return {"ok": False, "error": "Binary file preview is not supported."}

    content = raw_bytes.decode("utf-8", errors="replace")
    ext = resolved.suffix.lower()
    result: dict[str, Any] = {
        "ok": True,
        "artifact_id": artifact.id,
        "path": str(resolved),
        "name": resolved.name,
        "ext": ext,
        "start_line": start_line,
        "end_line": end_line,
        "truncated": truncated,
        "content": content,
    }
    if ext in (".md", ".markdown"):
        result["rendered_html"] = render_markdown_html(content, normalize_legacy=False)
    return result


def _collect_embedded_files(snapshots: list[TaskSnapshot]) -> dict[str, dict[str, Any]]:
    embedded: dict[str, dict[str, Any]] = {}
    for snap in snapshots:
        ws = snap.task.workspace
        for art in snap.artifacts:
            if art.kind in (ArtifactKind.file, ArtifactKind.doc):
                res = read_artifact_file(art, workspace=ws)
                if res.get("ok"):
                    embedded[art.id] = res
    return embedded


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>MindTrail — Exploration DAG</title>
<style>
  :root {
    --bg: #f8fafc;
    --surface: #ffffff;
    --surface-2: #f1f5f9;
    --border: #e2e8f0;
    --border-strong: #cbd5e1;
    --text: #0f172a;
    --text-2: #475569;
    --muted: #64748b;
    --accent: #3b82f6;

    --done-bar: #22c55e;
    --done-bg: #f0fdf4;
    --done-fg: #15803d;

    --active-bar: #2563eb;
    --active-bg: #eff6ff;
    --active-fg: #1d4ed8;

    --dead-bar: #ef4444;
    --dead-bg: #fef2f2;
    --dead-fg: #b91c1c;

    --todo-bar: #94a3b8;
    --todo-bg: #f1f5f9;
    --todo-fg: #475569;

    --blocked-bar: #f59e0b;
    --blocked-bg: #fffbeb;
    --blocked-fg: #b45309;
  }

  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0; height: 100%; width: 100%;
    background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
    overflow: hidden;
    -webkit-font-smoothing: antialiased;
  }

  .app { display: flex; flex-direction: column; height: 100vh; width: 100vw; }

  header {
    display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
    padding: 10px 16px; background: var(--surface); border-bottom: 1px solid var(--border);
    z-index: 10;
  }
  .brand {
    font-weight: 700; font-size: 14px; color: var(--text);
    display: flex; align-items: center; gap: 7px; margin-right: 4px;
  }
  .brand .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--text); }

  select, input[type="text"], button {
    background: var(--surface); color: var(--text); border: 1px solid var(--border-strong);
    border-radius: 6px; padding: 5px 10px; font-size: 12.5px; outline: none;
    transition: background 0.15s, border-color 0.15s, color 0.15s;
  }
  input[type="text"]:focus, select:focus { border-color: var(--accent); }
  button { cursor: pointer; }
  button:hover { background: var(--surface-2); border-color: #94a3b8; }
  #taskSelect { max-width: min(360px, 65vw); }
  #deleteTask, #taskNotice.error { color: #b42318; }
  #deleteTask:hover { background: #fff1f0; border-color: #fda29b; }
  #taskNotice { font-size: 12px; color: var(--muted); }
  #taskNotice:empty { display: none; }
  button.toggled { background: #eff6ff; border-color: #93c5fd; color: #1d4ed8; font-weight: 500; }

  .spacer { flex: 1; }
  .pill-stats { display: flex; gap: 6px; font-size: 11.5px; align-items: center; }
  .pill { padding: 2px 8px; border-radius: 999px; font-weight: 600; border: 1px solid transparent; }
  .pill.done { background: var(--done-bg); color: var(--done-fg); border-color: #bbf7d0; }
  .pill.active { background: var(--active-bg); color: var(--active-fg); border-color: #bfdbfe; }
  .pill.dead { background: var(--dead-bg); color: var(--dead-fg); border-color: #fecaca; }
  .pill.todo { background: var(--todo-bg); color: var(--todo-fg); border-color: #e2e8f0; }

  .main { display: flex; flex: 1; min-height: 0; position: relative; }
  .canvas-wrap {
    flex: 1; position: relative; overflow: hidden; cursor: grab;
    background-color: var(--bg);
    background-image: radial-gradient(#cbd5e1 1px, transparent 1px);
    background-size: 24px 24px;
  }
  .canvas-wrap.grabbing { cursor: grabbing; }
  svg#dag { width: 100%; height: 100%; display: block; user-select: none; }

  .task-banner {
    position: absolute; top: 14px; left: 16px; max-width: 440px;
    background: rgba(255, 255, 255, 0.92); backdrop-filter: blur(8px);
    border: 1px solid var(--border); border-radius: 10px; padding: 10px 14px;
    box-shadow: 0 2px 8px rgba(15, 23, 42, 0.04);
  }
  .task-banner h2 { margin: 0 0 3px 0; font-size: 13.5px; font-weight: 600; color: var(--text); }
  .task-banner p { margin: 0; font-size: 12px; color: var(--text-2); line-height: 1.45; }
  .task-banner .meta { margin-top: 5px; font-size: 11px; color: var(--muted); word-break: break-all; }

  .zoom-controls {
    position: absolute; bottom: 16px; left: 16px; display: flex; gap: 4px;
    background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 4px;
    box-shadow: 0 2px 8px rgba(15, 23, 42, 0.06);
  }
  .zoom-controls button { border: none; padding: 4px 9px; font-weight: 500; }

  /* Node card inside SVG foreignObject */
  .node-card {
    width: 100%; height: 100%;
    background: var(--surface);
    border: 1px solid var(--border);
    border-left: 3.5px solid var(--todo-bar);
    border-radius: 8px;
    padding: 9px 11px;
    box-shadow: 0 1px 3px rgba(15, 23, 42, 0.05);
    display: flex; flex-direction: column; justify-content: space-between;
    overflow: hidden;
    cursor: pointer;
    transition: box-shadow 0.15s, border-color 0.15s, opacity 0.2s;
  }
  .node-card:hover { box-shadow: 0 4px 12px rgba(15, 23, 42, 0.09); border-color: #94a3b8; }
  .node-card.selected {
    box-shadow: 0 0 0 2px #3b82f6, 0 6px 16px rgba(59, 130, 246, 0.14);
    border-color: #3b82f6;
  }
  .node-card.ancestor-hl {
    box-shadow: 0 0 0 1.5px #93c5fd, 0 4px 12px rgba(37, 99, 235, 0.10);
    border-color: #60a5fa;
  }
  .node-card.path-dimmed { opacity: 0.38; }
  .node-card.path-dimmed:hover { opacity: 0.9; }
  .node-card.dimmed { opacity: 0.22; }

  .node-card.st-done { border-left-color: var(--done-bar); }
  .node-card.st-active { border-left-color: var(--active-bar); background: #fcfdff; }
  .node-card.st-dead_end {
    border-left-color: var(--dead-bar);
    border-style: dashed; border-left-style: solid;
    border-color: #fca5a5; border-left-color: var(--dead-bar);
    background: #fffafa;
  }
  .node-card.st-todo { border-left-color: var(--todo-bar); }
  .node-card.st-blocked { border-left-color: var(--blocked-bar); }

  .nc-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 10.5px; }
  .nc-status {
    display: inline-flex; align-items: center; gap: 4px;
    padding: 1px 6px; border-radius: 4px; font-weight: 600; white-space: nowrap;
  }
  .st-done .nc-status { background: var(--done-bg); color: var(--done-fg); }
  .st-active .nc-status { background: var(--active-bg); color: var(--active-fg); }
  .st-dead_end .nc-status { background: var(--dead-bg); color: var(--dead-fg); }
  .st-todo .nc-status { background: var(--todo-bg); color: var(--todo-fg); }
  .st-blocked .nc-status { background: var(--blocked-bg); color: var(--blocked-fg); }

  .nc-meta { display: inline-flex; align-items: center; gap: 4px; color: var(--muted); white-space: nowrap; font-size: 10.5px; }
  .sess-tag {
    display: inline-flex; align-items: center; gap: 2px;
    padding: 0 5px; border-radius: 4px; font-size: 10px; font-weight: 600;
    border: 1px solid transparent; line-height: 16px;
  }
  .sess-dot { width: 7px; height: 7px; border-radius: 50%; display: inline-block; flex-shrink: 0; }
  .nc-title {
    font-size: 12.5px; font-weight: 600; color: var(--text);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    margin-top: 3px;
  }
  .st-dead_end .nc-title { color: #7f1d1d; }
  .nc-summary {
    font-size: 11px; color: var(--muted);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    margin-top: 2px;
  }

  /* SVG Edges */
  .edge-tree { fill: none; stroke: #cbd5e1; stroke-width: 1.6; transition: opacity 0.15s; }
  .edge-tree.highlight { stroke: #64748b; stroke-width: 2; }
  .edge-tree.ancestor { stroke: #2563eb; stroke-width: 2.4; }
  .edge-merge { fill: none; stroke: #64748b; stroke-width: 1.7; stroke-dasharray: 5 3; transition: opacity 0.15s; }
  .edge-merge.ancestor { stroke: #2563eb; stroke-width: 2.4; stroke-dasharray: none; }
  .edge-tree.path-dimmed, .edge-merge.path-dimmed, .edge-branch.path-dimmed, .edge-cross.path-dimmed { opacity: 0.2; }
  .edge-branch { fill: none; stroke-width: 2; stroke-dasharray: 6 3; transition: opacity 0.15s; }
  .edge-cross { fill: none; stroke: #a855f7; stroke-width: 1.6; stroke-dasharray: 5 4; transition: opacity 0.15s; }
  .edge-pill-bg { fill: #ffffff; stroke: #d8b4fe; stroke-width: 1; rx: 9; ry: 9; }
  .edge-pill-text { font-size: 10px; fill: #7e22ce; font-weight: 600; }
  .branch-pill-text { font-size: 10px; font-weight: 600; }
  .collapse-toggle { cursor: pointer; }
  .collapse-toggle rect { fill: #ffffff; stroke: #94a3b8; stroke-width: 1.2; transition: fill 0.15s, stroke 0.15s; }
  .collapse-toggle:hover rect { fill: #eff6ff; stroke: #3b82f6; }
  .collapse-toggle.is-collapsed rect { fill: #eff6ff; stroke: #3b82f6; }
  .collapse-toggle text { font-size: 10.5px; font-weight: 700; fill: #475569; pointer-events: none; }
  .collapse-toggle.is-collapsed text { fill: #1d4ed8; }

  /* Right Drawer */
  .drawer {
    width: 410px; max-width: 46vw; background: var(--surface); border-left: 1px solid var(--border);
    display: flex; flex-direction: column; overflow: hidden;
    box-shadow: -4px 0 16px rgba(15, 23, 42, 0.04);
    z-index: 5;
  }
  .drawer.hidden { display: none; }

  /* Left Sessions Panel */
  .sessions-panel {
    width: 300px; max-width: 36vw; background: var(--surface); border-right: 1px solid var(--border);
    display: flex; flex-direction: column; overflow: hidden;
    box-shadow: 4px 0 16px rgba(15, 23, 42, 0.03);
    z-index: 5;
  }
  .sessions-panel.hidden { display: none; }
  .sp-header {
    padding: 11px 14px; border-bottom: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
  }
  .sp-header h3 { margin: 0; font-size: 13px; font-weight: 600; color: var(--text); }
  .sp-body { padding: 10px 12px; overflow-y: auto; flex: 1; }
  .sess-card {
    background: var(--bg); border: 1px solid var(--border); border-radius: 8px;
    padding: 8px 10px; margin-bottom: 8px; cursor: pointer;
    transition: border-color 0.15s, background 0.15s;
  }
  .sess-card:hover { border-color: #94a3b8; background: #ffffff; }
  .sess-card.active-filter { border-color: #3b82f6; background: #eff6ff; box-shadow: 0 0 0 1px #93c5fd; }
  .sess-row { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 11.5px; }
  .sess-id { font-weight: 700; color: var(--text); }
  .sess-pill { font-size: 10.5px; padding: 1px 6px; border-radius: 999px; font-weight: 600; }
  .sess-pill.st-active { background: var(--active-bg); color: var(--active-fg); }
  .sess-pill.st-paused { background: var(--blocked-bg); color: var(--blocked-fg); }
  .sess-pill.st-closed { background: var(--todo-bg); color: var(--todo-fg); }
  .sess-title { font-size: 12px; font-weight: 600; color: var(--text); margin-top: 4px; }
  .sess-meta { font-size: 11px; color: var(--muted); margin-top: 3px; display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }
  .sess-note { font-size: 11.5px; color: var(--text-2); margin-top: 5px; line-height: 1.45; border-top: 1px dashed var(--border); padding-top: 4px; }
  .sess-focus-link { color: #2563eb; text-decoration: underline; cursor: pointer; }
  .drawer-header {
    padding: 13px 16px; border-bottom: 1px solid var(--border);
    display: flex; align-items: flex-start; justify-content: space-between; gap: 10px;
  }
  .drawer-header h3 { margin: 0; font-size: 14px; font-weight: 600; line-height: 1.4; color: var(--text); }
  .drawer-body { padding: 16px; overflow-y: auto; flex: 1; font-size: 13px; line-height: 1.6; }

  .section { margin-bottom: 18px; }
  .section-title {
    font-size: 11px; text-transform: uppercase; letter-spacing: 0.6px;
    color: var(--muted); margin-bottom: 8px; font-weight: 600;
  }
  .kv { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 6px; }
  .badge {
    font-size: 11.5px; padding: 2px 8px; border-radius: 5px;
    background: var(--surface-2); border: 1px solid var(--border); color: var(--text-2);
  }
  .summary-box {
    background: var(--bg); border: 1px solid var(--border); border-radius: 8px;
    padding: 11px 13px; word-break: break-word; color: var(--text);
    font-size: 12.5px; line-height: 1.65;
  }
  .summary-box p { margin: 0 0 6px 0; }
  .summary-box p:last-child { margin-bottom: 0; }
  .summary-box ul, .summary-box ol { margin: 4px 0 6px 0; padding-left: 18px; }
  .summary-box li { margin: 3px 0; }
  .summary-box code {
    background: var(--surface-2); border: 1px solid var(--border);
    padding: 0 4px; border-radius: 4px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px;
    color: #0f172a;
  }
  .summary-box pre {
    background: var(--surface); border: 1px solid var(--border); border-radius: 6px;
    padding: 8px 10px; overflow-x: auto; margin: 6px 0; font-size: 11.5px;
  }
  .summary-box pre code { background: none; border: none; padding: 0; }
  .summary-box blockquote {
    margin: 6px 0; padding: 3px 10px; border-left: 3px solid var(--border-strong);
    color: var(--text-2);
  }
  .summary-box h1, .summary-box h2, .summary-box h3 {
    margin: 8px 0 4px 0; font-size: 13px; font-weight: 600; color: var(--text);
  }
  .summary-box a { color: #2563eb; text-decoration: underline; text-underline-offset: 2px; }
  .summary-box table, .md-view table {
    border-collapse: collapse; width: 100%; margin: 8px 0; font-size: 12px;
  }
  .summary-box th, .summary-box td, .md-view th, .md-view td {
    border: 1px solid var(--border); padding: 5px 8px; text-align: left;
  }
  .summary-box th, .md-view th { background: var(--surface-2); font-weight: 600; }

  .art-card {
    background: var(--bg); border: 1px solid var(--border); border-radius: 8px;
    padding: 10px 12px; margin-bottom: 8px;
  }
  .art-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 5px; }
  .art-actions { display: inline-flex; align-items: center; gap: 4px; flex-shrink: 0; }
  .art-link-btn {
    display: inline-flex; align-items: center; gap: 3px; text-decoration: none;
    background: #eff6ff; color: #1d4ed8; border: 1px solid #bfdbfe;
    padding: 2px 8px; font-size: 11.5px; border-radius: 5px; font-weight: 500;
  }
  .art-link-btn:hover { background: #dbeafe; border-color: #93c5fd; }
  .art-uri {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px;
    color: #2563eb; overflow-wrap: anywhere; word-break: normal; line-height: 1.45;
  }
  .art-uri a { color: #2563eb; text-decoration: underline; text-underline-offset: 2px; }
  .art-uri a:hover { color: #1d4ed8; }
  .art-desc { font-size: 12px; color: var(--text-2); margin-top: 4px; }
  .art-preview {
    margin-top: 8px; padding: 8px 10px; background: var(--surface); border: 1px solid var(--border);
    border-radius: 6px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px;
    color: var(--text); white-space: pre-wrap; max-height: 160px; overflow-y: auto;
  }
  .btn-xs { padding: 3px 8px; font-size: 11.5px; border-radius: 5px; }

  /* Fixed Cross-Branch Link Card (no broken wrapping!) */
  .link-card {
    background: var(--bg); border: 1px solid var(--border); border-radius: 8px;
    padding: 9px 11px; margin-bottom: 8px; cursor: pointer;
    transition: border-color 0.15s, background 0.15s;
  }
  .link-card:hover { border-color: #a855f7; background: #faf5ff; }
  .link-row-top {
    display: flex; align-items: center; gap: 6px; flex-wrap: nowrap;
    font-size: 12px; white-space: nowrap;
  }
  .link-node-id { font-weight: 700; color: var(--text); flex-shrink: 0; }
  .link-rel-pill {
    font-size: 11px; font-weight: 600; color: #7e22ce; background: #f3e8ff;
    border: 1px solid #e9d5ff; padding: 1px 7px; border-radius: 999px; flex-shrink: 0;
  }
  .link-note { margin-top: 5px; font-size: 12px; color: var(--text-2); line-height: 1.45; }

  /* File Viewer Modal */
  .modal-backdrop {
    position: fixed; inset: 0; background: rgba(15, 23, 42, 0.45); backdrop-filter: blur(2px);
    display: none; align-items: center; justify-content: center; z-index: 50; padding: 24px;
  }
  .modal-backdrop.open { display: flex; }
  .modal {
    background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
    width: min(960px, 92vw); height: min(82vh, 820px);
    display: flex; flex-direction: column; overflow: hidden;
    box-shadow: 0 20px 50px rgba(15, 23, 42, 0.2);
  }
  .modal-head {
    padding: 12px 16px; border-bottom: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    background: var(--bg);
  }
  .modal-title { font-weight: 600; font-size: 13.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .modal-path { font-size: 11.5px; color: var(--muted); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  .modal-actions { display: flex; gap: 6px; flex-shrink: 0; }
  .modal-body { flex: 1; overflow: auto; padding: 0; background: var(--surface); }

  .code-table { width: 100%; border-collapse: collapse; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; line-height: 1.55; }
  .code-table td { padding: 0 12px; vertical-align: top; }
  .code-table td.ln {
    width: 1%; white-space: nowrap; text-align: right; color: #94a3b8;
    user-select: none; border-right: 1px solid var(--border); background: var(--bg);
  }
  .code-table td.code { white-space: pre; color: var(--text); }
  .code-table tr.hl td { background: #fef9c3; }
  .code-table tr.hl td.ln { background: #fef08a; color: #854d0e; font-weight: 600; }

  .md-view { padding: 20px 26px; max-width: 820px; font-size: 13.5px; line-height: 1.7; color: var(--text); }
  .md-view h1, .md-view h2, .md-view h3 { margin-top: 1.2em; margin-bottom: 0.5em; line-height: 1.3; }
  .md-view h1 { font-size: 20px; border-bottom: 1px solid var(--border); padding-bottom: 6px; }
  .md-view h2 { font-size: 16px; }
  .md-view h3 { font-size: 14px; }
  .md-view pre { background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 12px; overflow-x: auto; font-size: 12px; }
  .md-view code { background: var(--surface-2); padding: 1px 5px; border-radius: 4px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
  .md-view pre code { background: none; padding: 0; }
  .md-view blockquote { margin: 8px 0; padding: 4px 12px; border-left: 3px solid var(--border-strong); color: var(--text-2); }

  footer.timeline {
    background: var(--surface); border-top: 1px solid var(--border);
    padding: 7px 16px; display: flex; align-items: center; gap: 10px; font-size: 12px;
  }
  footer.timeline input[type="range"] { flex: 1; accent-color: #475569; }
  .event-label { min-width: 220px; max-width: 420px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; color: var(--muted); }

  /* Search & Jump Dropdown */
  .search-wrap { position: relative; display: inline-flex; align-items: center; gap: 4px; }
  .search-count { font-size: 11px; color: var(--muted); min-width: 34px; text-align: center; display: none; }
  .search-dropdown {
    position: absolute; top: calc(100% + 4px); left: 0; width: 300px; max-height: 280px;
    overflow-y: auto; background: var(--surface); border: 1px solid var(--border-strong);
    border-radius: 8px; box-shadow: 0 10px 28px rgba(15, 23, 42, 0.14); z-index: 40;
    display: none; padding: 4px;
  }
  .search-dropdown.open { display: block; }
  .search-item {
    padding: 6px 8px; border-radius: 6px; cursor: pointer;
    display: flex; flex-direction: column; gap: 2px;
  }
  .search-item:hover, .search-item.active { background: #eff6ff; }
  .search-item-head { display: flex; align-items: center; gap: 6px; font-size: 11px; color: var(--muted); }
  .search-item-title { font-size: 12px; font-weight: 600; color: var(--text); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .search-item-sum { font-size: 11px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
</style>
</head>
<body>
<div class="app">
  <header>
    <div class="brand"><span class="dot"></span> MindTrail</div>
    <select id="taskSelect" title="Select Task"></select>
    __DELETE_CONTROL__
    <select id="sessionFilter" title="Filter by Session"><option value="">All Sessions</option></select>
    <button id="sessionsBtn" title="展开/收起会话分支面板">会话分支</button>
    <div class="search-wrap" id="searchWrap">
      <input type="text" id="searchInput" placeholder="搜索节点 (Enter 定位)..." style="width:168px" />
      <span class="search-count" id="searchCount"></span>
      <button id="searchPrevBtn" class="btn-xs" style="display:none" title="上一个匹配">▲</button>
      <button id="searchNextBtn" class="btn-xs" style="display:none" title="下一个匹配">▼</button>
      <div class="search-dropdown" id="searchDropdown"></div>
    </div>
    <button id="layoutBtn">布局: 左 → 右</button>
    <button id="hideDeadBtn">隐藏死胡同</button>
    <button id="exportSvgBtn" title="导出当前视图为 SVG 矢量图">导出 SVG</button>
    <button id="exportPngBtn" title="导出当前视图为高分 PNG 图片">导出 PNG</button>
    <button id="liveBtn" style="display:none" class="toggled">Live: ON</button>
    <div class="spacer"></div>
    <div class="pill-stats" id="statsBar"></div>
  </header>

  <div class="main">
    <aside class="sessions-panel hidden" id="sessionsPanel">
      <div class="sp-header">
        <h3>会话分支树</h3>
        <div style="display:flex;gap:4px">
          <button id="clearSessFilterBtn" class="btn-xs" style="display:none">显示全部</button>
          <button id="closeSessionsBtn" class="btn-xs">✕</button>
        </div>
      </div>
      <div class="sp-body" id="sessionsPanelBody"></div>
    </aside>

    <div class="canvas-wrap" id="canvasWrap">
      <svg id="dag">
        <defs>
          <marker id="arrow-tree" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="#cbd5e1" />
          </marker>
          <marker id="arrow-tree-hl" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="#64748b" />
          </marker>
          <marker id="arrow-ancestor" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="#2563eb" />
          </marker>
          <marker id="arrow-cross" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="#a855f7" />
          </marker>
        </defs>
        <g id="viewport"></g>
      </svg>

      <div class="task-banner" id="taskBanner"></div>

      <div class="zoom-controls">
        <button id="zoomInBtn" title="放大">+</button>
        <button id="zoomOutBtn" title="缩小">−</button>
        <button id="fitBtn" title="自适应视图">Fit</button>
        <button id="expandAllBtn" style="display:none" title="展开所有已折叠子树">全部展开</button>
      </div>
    </div>

    <aside class="drawer hidden" id="drawer">
      <div class="drawer-header">
        <h3 id="drawerTitle">Node Details</h3>
        <button id="closeDrawerBtn" class="btn-xs">✕</button>
      </div>
      <div class="drawer-body" id="drawerBody"></div>
    </aside>
  </div>

  <footer class="timeline" id="timelineBar" style="display:none">
    <strong style="color:#475569">时间轴</strong>
    <button id="tlPrev" class="btn-xs">◀</button>
    <input type="range" id="tlSlider" min="0" max="0" value="0" />
    <button id="tlNext" class="btn-xs">▶</button>
    <span id="tlCounter" style="min-width:52px;text-align:center;color:#475569">0/0</span>
    <span class="event-label" id="tlEventLabel"></span>
  </footer>
</div>

<!-- File Viewer Modal -->
<div class="modal-backdrop" id="fileModal">
  <div class="modal">
    <div class="modal-head">
      <div style="min-width:0">
        <div class="modal-title" id="modalTitle">File</div>
        <div class="modal-path" id="modalPath"></div>
      </div>
      <div class="modal-actions">
        <button id="modalToggleMdBtn" class="btn-xs" style="display:none">源码 / 渲染</button>
        <button id="modalCloseBtn" class="btn-xs">关闭</button>
      </div>
    </div>
    <div class="modal-body" id="modalBody"></div>
  </div>
</div>

<script id="mindtrail-data" type="application/json">__EMBEDDED_DATA__</script>
<script id="mindtrail-files" type="application/json">__EMBEDDED_FILES__</script>
<script>
(function() {
  const LIVE_MODE = __LIVE_MODE__;
  const HOST_PANEL = __HOST_PANEL__;
  let requestId = 0;
  function hostRequest(op, fields = {}) {
    const id = ++requestId;
    return new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {
        window.removeEventListener("message", receive);
        reject(new Error("MindTrail 请求超时，请刷新核对任务状态"));
      }, 15000);
      function receive(e) {
        if (e.source !== parent || e.data?.channel !== "mindtrail.response" || e.data.id !== id) return;
        clearTimeout(timeout);
        window.removeEventListener("message", receive);
        if (e.data.error) reject(new Error(e.data.error));
        else resolve(e.data.result);
      }
      window.addEventListener("message", receive);
      parent.postMessage({ channel:"mindtrail.request", id, op, ...fields }, "*");
    });
  }
  const INITIAL_TASK_ID = __INITIAL_TASK_ID__;

  let snapshots = [];
  let embeddedFiles = {};
  let currentTaskId = INITIAL_TASK_ID || null;
  let selectedNodeId = null;
  let layoutDir = "LR";
  let hideDead = false;
  let sessionFilter = "";
  let searchQuery = "";
  let liveEnabled = LIVE_MODE;
  let timelineIndex = null;

  let scale = 1, tx = 60, ty = 100;
  let isPanning = false, startX = 0, startY = 0;
  let lastCoords = new Map();
  let lastVisibleNodes = [];
  let searchMatches = [];
  let searchMatchIdx = -1;
  let collapsedNodes = new Set();

  let currentModalFile = null;
  let modalRenderMd = true;

  const STATUS_ICON = { done: "✓", active: "●", dead_end: "✗", todo: "○", blocked: "!" };
  // Understated pastel palette for distinguishing main vs branched sessions
  const SESSION_PALETTE = [
    { bg: "#f1f5f9", border: "#cbd5e1", fg: "#475569", stroke: "#94a3b8" }, // root / primary
    { bg: "#eef2ff", border: "#c7d2fe", fg: "#4338ca", stroke: "#6366f1" }, // branch 1 (soft indigo)
    { bg: "#f0fdfa", border: "#99f6e4", fg: "#0f766e", stroke: "#14b8a6" }, // branch 2 (soft teal)
    { bg: "#fffbeb", border: "#fde68a", fg: "#b45309", stroke: "#d97706" }, // branch 3 (soft amber)
    { bg: "#fdf2f8", border: "#fbcfe8", fg: "#be185d", stroke: "#db2777" }, // branch 4 (soft rose)
    { bg: "#f5f3ff", border: "#ddd6fe", fg: "#6d28d9", stroke: "#8b5cf6" }, // branch 5 (soft violet)
  ];

  function buildSessionColorMap(sessions) {
    const map = new Map();
    const sorted = [...(sessions || [])].sort((a, b) => a.id.localeCompare(b.id));
    sorted.forEach((s, idx) => {
      const pal = SESSION_PALETTE[idx % SESSION_PALETTE.length];
      map.set(s.id, { ...pal, isBranch: !!s.parent_session_id });
    });
    return map;
  }

  const el = id => document.getElementById(id);

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function loadEmbedded() {
    try { snapshots = JSON.parse(el("mindtrail-data").textContent.trim()); } catch (_) { snapshots = []; }
    try { embeddedFiles = JSON.parse(el("mindtrail-files").textContent.trim()); } catch (_) { embeddedFiles = {}; }
    currentTaskId = getCurrentSnapshot()?.task.id || null;
    populateTaskSelect();
    renderAll(true);
  }

  let reading = false;
  let manualTask = false;
  let deleting = false;
  async function fetchLive(force) {
    if (reading || deleting || !LIVE_MODE || (!liveEnabled && !force) || document.hidden) return;
    reading = true;
    const previous = snapshots;
    try {
      let data, bound;
      if (HOST_PANEL) {
        const reply = await hostRequest("sync");
        el("liveBtn").textContent = liveEnabled ? "Live: ON" : "Live: OFF";
        data = reply.snapshots;
        bound = reply.task;
        if (!data) return;
      } else {
        const res = await fetch("/api/snapshots", { cache: "no-store" });
        if (!res.ok) return;
        data = await res.json();
      }
      // Ignore a poll started before a successful deletion.
      if (previous !== snapshots || deleting) return;
      if (force || JSON.stringify(data) !== JSON.stringify(snapshots)) {
        const old = getCurrentSnapshot();
        const following = timelineIndex === null || timelineIndex === (old?.events.length || 0) - 1;
        snapshots = data;
        if (!manualTask && bound) currentTaskId = bound;
        if (!snapshots.some(s => s.task.id === currentTaskId)) currentTaskId = snapshots[0]?.task.id || null;
        const changed = currentTaskId !== old?.task.id;
        if (changed) resetTaskView();
        if (following || changed) timelineIndex = null;
        populateTaskSelect();
        renderAll(changed || !old?.nodes.length);
      }
    } catch (_) {
      if (HOST_PANEL) el("liveBtn").textContent = "Live: 重连中";
    } finally { reading = false; }
  }

  function getCurrentSnapshot() {
    return snapshots.find(s => s.task.id === currentTaskId) || snapshots[0] || null;
  }

  function resetTaskView() {
    selectedNodeId = timelineIndex = currentModalFile = null;
    sessionFilter = searchQuery = el("searchInput").value = "";
    collapsedNodes.clear();
    lastVisibleNodes = [];
    lastCoords.clear();
    el("drawer").classList.add("hidden");
    el("drawerBody").replaceChildren();
    el("fileModal").classList.remove("open");
    el("modalBody").replaceChildren();
    updateSearchResults(null, []);
  }

  async function deleteCurrentTask() {
    const task = getCurrentSnapshot()?.task;
    if (!task || deleting) return;
    const {id, title} = task;
    const notice = el("taskNotice");
    notice.textContent = "";
    notice.classList.remove("error");
    deleting = true;
    el("taskSelect").disabled = el("deleteTask").disabled = true;
    try {
      let result;
      if (HOST_PANEL) {
        // Only the DSH parent can ask for confirmation outside the sandbox.
        result = await hostRequest("delete", {task:id, title});
        if (result.cancelled) return;
      } else {
        if (!window.confirm(`永久删除 ${id}「${title}」？\n将删除该任务的所有节点、会话绑定和产物引用，无法撤销。原文件、原对话和事件日志会保留。`)) return;
        const res = await fetch("/api/tasks/" + encodeURIComponent(id), {
          method:"DELETE", headers:{"X-MindTrail-Confirm":id}
        });
        result = await res.json();
        if (!res.ok) throw new Error(result.error || "删除失败");
      }
      if (result.deleted !== id) throw new Error("未确认删除结果，请刷新核对");
      snapshots = snapshots.filter(s => s.task.id !== id);
      currentTaskId = snapshots[0]?.task.id || null;
      manualTask = false;
      resetTaskView();
      populateTaskSelect();
      renderAll(true);
      notice.textContent = `已删除 ${id}`;
    } catch (error) {
      notice.classList.add("error");
      notice.textContent = error.message;
    } finally {
      deleting = false;
      el("taskSelect").disabled = !snapshots.length;
      el("deleteTask").disabled = false;
    }
  }

  function populateTaskSelect() {
    const sel = el("taskSelect");
    sel.innerHTML = "";
    sel.disabled = deleting || !snapshots.length;
    if (el("deleteTask")) el("deleteTask").hidden = !snapshots.length;
    if (snapshots.length === 0) {
      const opt = document.createElement("option");
      opt.textContent = "(暂无任务)";
      sel.appendChild(opt);
      return;
    }
    for (const s of snapshots) {
      const opt = document.createElement("option");
      opt.value = s.task.id;
      opt.textContent = `${s.task.id}: ${s.task.title}`;
      if (s.task.id === currentTaskId) opt.selected = true;
      sel.appendChild(opt);
    }
  }

  function populateSessionFilter(snap) {
    const sel = el("sessionFilter");
    const prev = sessionFilter;
    const sessions = snap.sessions || [];
    const unassignedCount = (snap.nodes || []).filter(n => !n.session_id).length;
    sel.innerHTML = '<option value="">全部会话</option>';
    for (const s of sessions) {
      const opt = document.createElement("option");
      opt.value = s.id;
      const prefix = s.parent_session_id ? "⑂ " : "";
      const lbl = s.title ? ` · ${s.title}` : "";
      opt.textContent = `${prefix}${s.id}${s.agent_name ? " (" + s.agent_name + ")" : ""}${lbl} [${s.status}]`;
      if (s.id === prev) opt.selected = true;
      sel.appendChild(opt);
    }
    if (unassignedCount > 0) {
      const opt = document.createElement("option");
      opt.value = "__unassigned__";
      opt.textContent = `未归属会话 (${unassignedCount})`;
      if (prev === "__unassigned__") opt.selected = true;
      sel.appendChild(opt);
    }
    el("sessionsBtn").textContent = `会话分支 (${sessions.length})`;
    renderSessionsPanel(snap);
  }

  function renderSessionsPanel(snap) {
    const body = el("sessionsPanelBody");
    const sessions = snap.sessions || [];
    el("clearSessFilterBtn").style.display = sessionFilter ? "inline-block" : "none";
    if (sessions.length === 0) {
      body.innerHTML = '<div style="color:#94a3b8;font-size:12px">暂无关联会话</div>';
      return;
    }
    const byId = new Map(sessions.map(s => [s.id, s]));
    const children = new Map();
    const roots = [];
    for (const s of sessions) {
      if (s.parent_session_id && byId.has(s.parent_session_id)) {
        if (!children.has(s.parent_session_id)) children.set(s.parent_session_id, []);
        children.get(s.parent_session_id).push(s);
      } else {
        roots.push(s);
      }
    }
    const nodeCountBySess = new Map();
    for (const n of (snap.nodes || [])) {
      if (n.session_id) nodeCountBySess.set(n.session_id, (nodeCountBySess.get(n.session_id) || 0) + 1);
    }

    const ordered = [];
    const visited = new Set();
    function dfs(s, depth) {
      if (visited.has(s.id)) return;
      visited.add(s.id);
      ordered.push({ s, depth });
      for (const k of (children.get(s.id) || [])) dfs(k, depth + 1);
    }
    for (const r of roots) dfs(r, 0);
    for (const s of sessions) dfs(s, 0);

    let html = "";
    const colorMap = buildSessionColorMap(sessions);
    for (const { s, depth } of ordered) {
      const indent = Math.min(depth, 4) * 16;
      const isSelected = sessionFilter === s.id;
      const cnt = nodeCountBySess.get(s.id) || 0;
      const col = colorMap.get(s.id) || SESSION_PALETTE[0];
      const branchTag = depth > 0 ? `<span style="color:${col.fg}">⑂ </span>` : "";
      html += `
        <div class="sess-card${isSelected ? " active-filter" : ""}" style="margin-left:${indent}px;border-left:3px solid ${col.stroke}" data-sess-id="${escapeHtml(s.id)}">
          <div class="sess-row">
            <span class="sess-id" style="display:inline-flex;align-items:center;gap:5px"><span class="sess-dot" style="background:${col.stroke}"></span>${branchTag}${escapeHtml(s.id)}${s.agent_name ? ` <span style="font-weight:400;color:var(--muted)">· ${escapeHtml(s.agent_name)}</span>` : ""}</span>
            <span class="sess-pill st-${escapeHtml(s.status)}">${escapeHtml(s.status)}</span>
          </div>
          ${s.title ? `<div class="sess-title">${escapeHtml(s.title)}</div>` : ""}
          <div class="sess-meta">
            <span>节点: ${cnt}</span>
            ${s.parent_session_id ? `<span>派生自: ${escapeHtml(s.parent_session_id)}</span>` : ""}
            ${s.focus_node_id ? `<span>焦点: <span class="sess-focus-link" data-focus-node="${escapeHtml(s.focus_node_id)}">${escapeHtml(s.focus_node_id)}</span></span>` : ""}
          </div>
          ${s.external_id ? `<div class="sess-meta" style="font-family:ui-monospace,monospace;font-size:10.5px">conv: ${escapeHtml(s.external_id)}</div>` : ""}
          ${s.handoff_note ? `<div class="sess-note">${escapeHtml(s.handoff_note)}</div>` : ""}
        </div>
      `;
    }
    const unassignedNodes = (snap.nodes || []).filter(n => !n.session_id);
    if (unassignedNodes.length > 0) {
      const isUnSel = sessionFilter === "__unassigned__";
      html += `
        <div class="sess-card${isUnSel ? " active-filter" : ""}" data-sess-id="__unassigned__">
          <div class="sess-row">
            <span class="sess-id" style="color:var(--muted)">未归属会话</span>
            <span class="sess-pill st-closed">${unassignedNodes.length} 节点</span>
          </div>
        </div>
      `;
    }
    body.innerHTML = html;
    body.querySelectorAll("[data-sess-id]").forEach(card => {
      card.addEventListener("click", (ev) => {
        if (ev.target.closest("[data-focus-node]")) return;
        const sid = card.getAttribute("data-sess-id");
        sessionFilter = sessionFilter === sid ? "" : sid;
        el("sessionFilter").value = sessionFilter;
        renderAll(false);
      });
    });
    body.querySelectorAll("[data-focus-node]").forEach(link => {
      link.addEventListener("click", (ev) => {
        ev.stopPropagation();
        const nid = link.getAttribute("data-focus-node");
        focusAndCenterNode(nid);
      });
    });
  }

  function updateTimeline(snap) {
    const events = snap.events || [];
    const bar = el("timelineBar");
    if (events.length <= 1) {
      bar.style.display = "none";
      timelineIndex = null;
      return;
    }
    bar.style.display = "flex";
    const slider = el("tlSlider");
    slider.max = String(events.length - 1);
    if (timelineIndex === null || timelineIndex >= events.length) timelineIndex = events.length - 1;
    slider.value = String(timelineIndex);
    el("tlCounter").textContent = `${timelineIndex + 1}/${events.length}`;
    const ev = events[timelineIndex];
    const target = (ev.payload && (ev.payload.id || ev.payload.node_id || ev.payload.title)) || "";
    el("tlEventLabel").textContent = `${ev.ts.slice(11, 19)} · ${ev.event} ${target}`;
  }

  function applyTimelineCutoff(snap) {
    const events = snap.events || [];
    if (timelineIndex === null || events.length === 0 || timelineIndex >= events.length - 1) return snap;
    const cutoffTs = events[timelineIndex].ts;
    return {
      ...snap,
      nodes: snap.nodes.filter(n => n.created_at <= cutoffTs),
      edges: snap.edges.filter(e => e.created_at <= cutoffTs),
      artifacts: snap.artifacts.filter(a => a.created_at <= cutoffTs),
    };
  }

  function computeLayout(nodes, edges) {
    const NODE_W = 264, NODE_H = 84;
    const GAP_X = layoutDir === "LR" ? 84 : 38;
    const GAP_Y = layoutDir === "LR" ? 26 : 68;

    const byId = new Map(nodes.map(n => [n.id, n]));
    const children = new Map();
    const roots = [];
    for (const n of nodes) {
      if (n.parent_id && byId.has(n.parent_id)) {
        if (!children.has(n.parent_id)) children.set(n.parent_id, []);
        children.get(n.parent_id).push(n);
      } else {
        roots.push(n);
      }
    }

    const pos = new Map();
    const visited = new Set();
    let leafCursor = 0;

    function layoutTree(node, depth) {
      visited.add(node.id);
      const kids = (children.get(node.id) || []).filter(k => !visited.has(k.id));
      if (kids.length === 0) {
        const slot = leafCursor++;
        pos.set(node.id, { depth, slot });
        return slot;
      }
      const kidSlots = kids.map(k => layoutTree(k, depth + 1));
      const mid = (kidSlots[0] + kidSlots[kidSlots.length - 1]) / 2;
      pos.set(node.id, { depth, slot: mid });
      return mid;
    }

    for (const r of roots) {
      if (!visited.has(r.id)) { layoutTree(r, 0); leafCursor += 0.4; }
    }
    for (const n of nodes) {
      if (!visited.has(n.id)) layoutTree(n, 0);
    }

    // Relax DAG depths over depends_on edges (merge node sits after ALL upstream parents/deps)
    const depEdges = (edges || []).filter(e => e.relation === "depends_on" && pos.has(e.from_node) && pos.has(e.to_node));
    if (depEdges.length > 0) {
      const maxPasses = Math.min(nodes.length + 2, 64);
      for (let pass = 0; pass < maxPasses; pass++) {
        let changed = false;
        for (const e of depEdges) {
          const pDep = pos.get(e.to_node);
          const pCur = pos.get(e.from_node);
          if (pCur.depth <= pDep.depth) {
            pCur.depth = pDep.depth + 1;
            changed = true;
          }
        }
        for (const n of nodes) {
          if (n.parent_id && pos.has(n.parent_id)) {
            const pPar = pos.get(n.parent_id);
            const pCur = pos.get(n.id);
            if (pCur.depth <= pPar.depth) {
              pCur.depth = pPar.depth + 1;
              changed = true;
            }
          }
        }
        if (!changed) break;
      }
    }

    const coords = new Map();
    for (const [id, { depth, slot }] of pos.entries()) {
      const x = layoutDir === "LR" ? depth * (NODE_W + GAP_X) : slot * (NODE_W + GAP_X);
      const y = layoutDir === "LR" ? slot * (NODE_H + GAP_Y) : depth * (NODE_H + GAP_Y);
      coords.set(id, { x, y, w: NODE_W, h: NODE_H });
    }
    return coords;
  }

  function renderAll(shouldFit) {
    const rawSnap = getCurrentSnapshot();
    const vp = el("viewport");
    vp.innerHTML = "";
    if (!rawSnap) {
      el("taskBanner").innerHTML = "<h2>暂无任务</h2><p>使用 <code>mindtrail task create</code> 创建探索任务。</p>";
      if (HOST_PANEL) el("taskBanner").innerHTML = "<h2>暂无任务</h2><p>在 DSH 对话里说「用 MindTrail 创建任务并绑定当前会话」，然后告诉它任务目标。</p>";
      el("statsBar").innerHTML = "";
      populateSessionFilter({});
      updateTimeline({});
      return;
    }
    populateSessionFilter(rawSnap);
    updateTimeline(rawSnap);
    const snap = applyTimelineCutoff(rawSnap);

    const t = snap.task;
    el("taskBanner").innerHTML = `
      <h2>${escapeHtml(t.id)} · ${escapeHtml(t.title)}</h2>
      ${t.goal ? `<p>${escapeHtml(t.goal)}</p>` : ""}
      <div class="meta">状态: <strong>${escapeHtml(t.status)}</strong>${t.workspace ? " · 目录: " + escapeHtml(t.workspace) : ""}</div>
    `;

    if (HOST_PANEL && !snap.nodes.length) {
      el("taskBanner").insertAdjacentHTML("beforeend", "<p>等待首个节点。可在对话里说「回顾已完成的工作，把结论和产物补到当前任务」。</p>");
    }
    const counts = { done: 0, active: 0, dead_end: 0, todo: 0, blocked: 0 };
    for (const n of snap.nodes) counts[n.status] = (counts[n.status] || 0) + 1;
    el("statsBar").innerHTML = `
      <span class="pill done">✓ ${counts.done}</span>
      <span class="pill active">● ${counts.active}</span>
      <span class="pill dead">✗ ${counts.dead_end}</span>
      <span class="pill todo">○ ${counts.todo}</span>
    `;

    let nodes = snap.nodes;
    if (hideDead) {
      const deadIds = new Set(nodes.filter(n => n.status === "dead_end").map(n => n.id));
      let changed = true;
      while (changed) {
        changed = false;
        for (const n of nodes) {
          if (n.parent_id && deadIds.has(n.parent_id) && !deadIds.has(n.id)) {
            deadIds.add(n.id);
            changed = true;
          }
        }
      }
      nodes = nodes.filter(n => !deadIds.has(n.id));
    }

    // Compute full children map & descendant counts before applying collapse filter
    const fullChildren = new Map();
    const fullNodeMap = new Map(nodes.map(n => [n.id, n]));
    for (const n of nodes) {
      if (n.parent_id && fullNodeMap.has(n.parent_id)) {
        if (!fullChildren.has(n.parent_id)) fullChildren.set(n.parent_id, []);
        fullChildren.get(n.parent_id).push(n.id);
      }
    }
    const descCount = new Map();
    function countDesc(nid, seen) {
      if (descCount.has(nid)) return descCount.get(nid);
      if (seen.has(nid)) return 0;
      seen.add(nid);
      let total = 0;
      for (const cid of (fullChildren.get(nid) || [])) {
        total += 1 + countDesc(cid, seen);
      }
      descCount.set(nid, total);
      return total;
    }
    for (const n of nodes) countDesc(n.id, new Set());

    // Filter out descendants of collapsed nodes
    const hiddenByCollapse = new Set();
    function markHidden(nid) {
      for (const cid of (fullChildren.get(nid) || [])) {
        if (!hiddenByCollapse.has(cid)) {
          hiddenByCollapse.add(cid);
          markHidden(cid);
        }
      }
    }
    for (const cid of collapsedNodes) {
      if (fullNodeMap.has(cid)) markHidden(cid);
    }
    nodes = nodes.filter(n => !hiddenByCollapse.has(n.id));
    el("expandAllBtn").style.display = hiddenByCollapse.size > 0 ? "inline-block" : "none";

    // Compute Root -> selectedNodeId ancestor DAG (following both parent_id and depends_on edges)
    const depsByNode = new Map();
    for (const e of snap.edges) {
      if (e.relation === "depends_on" && fullNodeMap.has(e.from_node) && fullNodeMap.has(e.to_node)) {
        if (!depsByNode.has(e.from_node)) depsByNode.set(e.from_node, []);
        depsByNode.get(e.from_node).push(e);
      }
    }
    const ancestorIds = new Set();
    const ancestorEdgeSet = new Set();
    const ancestorDepEdges = new Set();
    if (selectedNodeId && fullNodeMap.has(selectedNodeId)) {
      const walkAnc = (nid) => {
        if (ancestorIds.has(nid) || !fullNodeMap.has(nid)) return;
        ancestorIds.add(nid);
        const cur = fullNodeMap.get(nid);
        if (cur.parent_id && fullNodeMap.has(cur.parent_id)) {
          ancestorEdgeSet.add(`${cur.parent_id}->${cur.id}`);
          walkAnc(cur.parent_id);
        }
        for (const depEdge of (depsByNode.get(nid) || [])) {
          ancestorDepEdges.add(depEdge.id);
          walkAnc(depEdge.to_node);
        }
      };
      walkAnc(selectedNodeId);
    }
    const hasPathHighlight = ancestorIds.size > 0;

    const visibleIds = new Set(nodes.map(n => n.id));
    const coords = computeLayout(nodes, snap.edges);

    const artCount = new Map();
    for (const a of snap.artifacts) artCount.set(a.node_id, (artCount.get(a.node_id) || 0) + 1);

    const activeSessByNode = new Map();
    for (const s of snap.sessions) {
      if (s.status === "active" && s.focus_node_id) {
        if (!activeSessByNode.has(s.focus_node_id)) activeSessByNode.set(s.focus_node_id, []);
        activeSessByNode.get(s.focus_node_id).push(s.id);
      }
    }

    const ns = "http://www.w3.org/2000/svg";
    const gTreeEdges = document.createElementNS(ns, "g");
    const gNodes = document.createElementNS(ns, "g");
    const gCrossEdges = document.createElementNS(ns, "g");
    vp.appendChild(gTreeEdges);
    vp.appendChild(gNodes);
    vp.appendChild(gCrossEdges);

    const sessionColors = buildSessionColorMap(snap.sessions);
    const nodeById = new Map(nodes.map(n => [n.id, n]));

    // 1. Tree edges (with distinct marker pill when a child branches into a different session)
    for (const n of nodes) {
      if (!n.parent_id || !visibleIds.has(n.parent_id)) continue;
      const parentNode = nodeById.get(n.parent_id);
      const p = coords.get(n.parent_id);
      const c = coords.get(n.id);
      const path = document.createElementNS(ns, "path");
      let d, mx, my;
      if (layoutDir === "LR") {
        const x1 = p.x + p.w, y1 = p.y + p.h / 2;
        const x2 = c.x, y2 = c.y + c.h / 2;
        mx = (x1 + x2) / 2;
        my = (y1 + y2) / 2;
        d = `M ${x1} ${y1} C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}`;
      } else {
        const x1 = p.x + p.w / 2, y1 = p.y + p.h;
        const x2 = c.x + c.w / 2, y2 = c.y;
        mx = (x1 + x2) / 2;
        my = (y1 + y2) / 2;
        d = `M ${x1} ${y1} C ${x1} ${my}, ${x2} ${my}, ${x2} ${y2}`;
      }
      const isSessionSwitch = n.session_id && parentNode && parentNode.session_id && n.session_id !== parentNode.session_id;
      const isAncestorEdge = ancestorEdgeSet.has(`${n.parent_id}->${n.id}`);
      const isHl = n.id === selectedNodeId || n.parent_id === selectedNodeId;
      const dimEdge = hasPathHighlight && !isAncestorEdge && !isHl;
      path.setAttribute("d", d);
      if (isSessionSwitch) {
        const sc = sessionColors.get(n.session_id) || SESSION_PALETTE[1];
        path.setAttribute("class", "edge-branch" + (dimEdge ? " path-dimmed" : ""));
        path.setAttribute("stroke", isAncestorEdge ? "#2563eb" : sc.stroke);
        path.setAttribute("marker-end", isAncestorEdge ? "url(#arrow-ancestor)" : "url(#arrow-tree-hl)");
        gTreeEdges.appendChild(path);

        // Render clean branch split pill right on the edge
        const bText = `⑂ ${n.session_id}`;
        const pw = Math.max(46, bText.length * 6.8 + 12);
        const ph = 17;
        const rect = document.createElementNS(ns, "rect");
        rect.setAttribute("x", String(mx - pw / 2));
        rect.setAttribute("y", String(my - ph / 2));
        rect.setAttribute("width", String(pw));
        rect.setAttribute("height", String(ph));
        rect.setAttribute("rx", "8");
        rect.setAttribute("ry", "8");
        rect.setAttribute("fill", sc.bg);
        rect.setAttribute("stroke", sc.border);
        rect.setAttribute("stroke-width", "1");
        gCrossEdges.appendChild(rect);

        const txt = document.createElementNS(ns, "text");
        txt.setAttribute("x", String(mx));
        txt.setAttribute("y", String(my + 3.5));
        txt.setAttribute("text-anchor", "middle");
        txt.setAttribute("fill", sc.fg);
        txt.setAttribute("class", "branch-pill-text");
        txt.textContent = bText;
        gCrossEdges.appendChild(txt);
      } else {
        const edgeCls = isAncestorEdge
          ? "edge-tree ancestor"
          : (isHl ? "edge-tree highlight" : "edge-tree") + (dimEdge ? " path-dimmed" : "");
        path.setAttribute("class", edgeCls);
        path.setAttribute(
          "marker-end",
          isAncestorEdge ? "url(#arrow-ancestor)" : (isHl ? "url(#arrow-tree-hl)" : "url(#arrow-tree)")
        );
        gTreeEdges.appendChild(path);
      }
    }

    // 1b. Multi-parent merge edges (depends_on: flow from upstream dependency -> merge node)
    for (const e of snap.edges) {
      if (e.relation !== "depends_on") continue;
      if (!visibleIds.has(e.from_node) || !visibleIds.has(e.to_node)) continue;
      const up = coords.get(e.to_node);
      const dst = coords.get(e.from_node);
      let d;
      if (layoutDir === "LR") {
        const x1 = up.x + up.w, y1 = up.y + up.h / 2;
        const x2 = dst.x, y2 = dst.y + dst.h / 2;
        const mx = (x1 + x2) / 2;
        d = `M ${x1} ${y1} C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}`;
      } else {
        const x1 = up.x + up.w / 2, y1 = up.y + up.h;
        const x2 = dst.x + dst.w / 2, y2 = dst.y;
        const my = (y1 + y2) / 2;
        d = `M ${x1} ${y1} C ${x1} ${my}, ${x2} ${my}, ${x2} ${y2}`;
      }
      const isAncDep = ancestorDepEdges.has(e.id);
      const dimDep = hasPathHighlight && !isAncDep && e.from_node !== selectedNodeId && e.to_node !== selectedNodeId;
      const path = document.createElementNS(ns, "path");
      path.setAttribute("d", d);
      path.setAttribute("class", "edge-merge" + (isAncDep ? " ancestor" : "") + (dimDep ? " path-dimmed" : ""));
      path.setAttribute("marker-end", isAncDep ? "url(#arrow-ancestor)" : "url(#arrow-tree-hl)");
      gTreeEdges.appendChild(path);
    }

    // 2. Nodes (using foreignObject for crisp CJK typography & zero overflow)
    const q = searchQuery.trim().toLowerCase();
    for (const n of nodes) {
      const box = coords.get(n.id);
      const fo = document.createElementNS(ns, "foreignObject");
      fo.setAttribute("x", String(box.x));
      fo.setAttribute("y", String(box.y));
      fo.setAttribute("width", String(box.w));
      fo.setAttribute("height", String(box.h));

      let matches = true;
      if (sessionFilter === "__unassigned__") {
        if (n.session_id) matches = false;
      } else if (sessionFilter && n.session_id !== sessionFilter) {
        matches = false;
      }
      if (q && !(n.title.toLowerCase().includes(q) || (n.summary || "").toLowerCase().includes(q) || n.id.toLowerCase().includes(q))) {
        matches = false;
      }

      const arts = artCount.get(n.id) || 0;
      const activeSess = activeSessByNode.get(n.id) || [];
      let metaHtml = "";
      if (arts > 0) metaHtml += `<span>📎${arts}</span>`;
      if (activeSess.length > 0) {
        for (const asid of activeSess) {
          const sc = sessionColors.get(asid) || SESSION_PALETTE[1];
          metaHtml += `<span class="sess-tag" style="background:${sc.bg};border-color:${sc.border};color:${sc.fg}">⚡${escapeHtml(asid)}</span>`;
        }
      } else if (n.session_id) {
        const sc = sessionColors.get(n.session_id) || SESSION_PALETTE[0];
        const bIcon = sc.isBranch ? "⑂ " : "";
        metaHtml += `<span class="sess-tag" style="background:${sc.bg};border-color:${sc.border};color:${sc.fg}">${bIcon}${escapeHtml(n.session_id)}</span>`;
      }

      const isSelected = n.id === selectedNodeId;
      const isAncestor = !isSelected && ancestorIds.has(n.id);
      const isPathDimmed = hasPathHighlight && matches && !isSelected && !isAncestor;

      const card = document.createElement("div");
      card.className = `node-card st-${n.status}`
        + (isSelected ? " selected" : "")
        + (isAncestor ? " ancestor-hl" : "")
        + (!matches ? " dimmed" : (isPathDimmed ? " path-dimmed" : ""));
      card.innerHTML = `
        <div class="nc-top">
          <span class="nc-status">${STATUS_ICON[n.status] || "?"} ${escapeHtml(n.id)} · ${escapeHtml(n.type)}</span>
          <span class="nc-meta">${metaHtml}</span>
        </div>
        <div class="nc-title" title="${escapeHtml(n.title)}">${escapeHtml(n.title)}</div>
        <div class="nc-summary">${n.summary ? escapeHtml(n.summary.replace(/\n/g, " ")) : "&nbsp;"}</div>
      `;
      card.addEventListener("click", (ev) => {
        ev.stopPropagation();
        selectedNodeId = n.id;
        renderAll(false);
        openDrawer(snap, n);
      });

      fo.appendChild(card);
      gNodes.appendChild(fo);

      // Subtree collapse / expand pill for parent nodes
      const totalDesc = descCount.get(n.id) || 0;
      if (totalDesc > 0) {
        const isCol = collapsedNodes.has(n.id);
        const lbl = isCol ? `+${totalDesc}` : "−";
        const pw = isCol ? Math.max(24, lbl.length * 7 + 10) : 18;
        const ph = 18;
        const cx = layoutDir === "LR" ? (box.x + box.w + 2) : (box.x + box.w / 2);
        const cy = layoutDir === "LR" ? (box.y + box.h / 2) : (box.y + box.h + 2);

        const gBtn = document.createElementNS(ns, "g");
        gBtn.setAttribute("class", "collapse-toggle" + (isCol ? " is-collapsed" : ""));
        const r = document.createElementNS(ns, "rect");
        r.setAttribute("x", String(cx - pw / 2));
        r.setAttribute("y", String(cy - ph / 2));
        r.setAttribute("width", String(pw));
        r.setAttribute("height", String(ph));
        r.setAttribute("rx", "9");
        r.setAttribute("ry", "9");
        const tEl = document.createElementNS(ns, "text");
        tEl.setAttribute("x", String(cx));
        tEl.setAttribute("y", String(cy + 3.5));
        tEl.setAttribute("text-anchor", "middle");
        tEl.textContent = lbl;
        gBtn.appendChild(r);
        gBtn.appendChild(tEl);
        gBtn.addEventListener("click", (ev) => {
          ev.stopPropagation();
          if (collapsedNodes.has(n.id)) collapsedNodes.delete(n.id);
          else collapsedNodes.add(n.id);
          renderAll(false);
        });
        gCrossEdges.appendChild(gBtn);
      }
    }

    // 3. Cross-branch edges (non-depends_on relations routed cleanly outside cards on top layer)
    for (const e of snap.edges) {
      if (e.relation === "depends_on") continue;
      if (!visibleIds.has(e.from_node) || !visibleIds.has(e.to_node)) continue;
      const a = coords.get(e.from_node);
      const b = coords.get(e.to_node);
      let d, lx, ly;

      if (Math.abs(a.x - b.x) < 10) {
        // Same column: arc cleanly around the RIGHT side of both cards
        const x1 = a.x + a.w, y1 = a.y + a.h / 2;
        const x2 = b.x + b.w, y2 = b.y + b.h / 2;
        const bulge = 64 + Math.min(80, Math.abs(y2 - y1) * 0.25);
        const cx = Math.max(x1, x2) + bulge;
        d = `M ${x1} ${y1} C ${cx} ${y1}, ${cx} ${y2}, ${x2} ${y2}`;
        lx = x1 + bulge * 0.76;
        ly = (y1 + y2) / 2;
      } else if (Math.abs(a.y - b.y) < 10) {
        // Same row: arc cleanly BELOW both cards
        const x1 = a.x + a.w / 2, y1 = a.y + a.h;
        const x2 = b.x + b.w / 2, y2 = b.y + b.h;
        const bulge = 52;
        const cy = Math.max(y1, y2) + bulge;
        d = `M ${x1} ${y1} C ${x1} ${cy}, ${x2} ${cy}, ${x2} ${y2}`;
        lx = (x1 + x2) / 2;
        ly = y1 + bulge * 0.76;
      } else {
        // Different column & row: connect nearest horizontal edges with gentle curve
        const goRight = b.x > a.x;
        const x1 = goRight ? a.x + a.w : a.x;
        const y1 = a.y + a.h / 2;
        const x2 = goRight ? b.x : b.x + b.w;
        const y2 = b.y + b.h / 2;
        const mx = (x1 + x2) / 2;
        const my = (y1 + y2) / 2 - 24;
        d = `M ${x1} ${y1} Q ${mx} ${my} ${x2} ${y2}`;
        lx = 0.25 * x1 + 0.5 * mx + 0.25 * x2;
        ly = 0.25 * y1 + 0.5 * my + 0.25 * y2;
      }

      const path = document.createElementNS(ns, "path");
      path.setAttribute("d", d);
      path.setAttribute("class", "edge-cross");
      path.setAttribute("marker-end", "url(#arrow-cross)");
      gCrossEdges.appendChild(path);

      // Pill label
      const lblText = e.relation;
      const pillW = Math.max(60, lblText.length * 6.8 + 16);
      const pillH = 18;
      const rect = document.createElementNS(ns, "rect");
      rect.setAttribute("x", String(lx - pillW / 2));
      rect.setAttribute("y", String(ly - pillH / 2));
      rect.setAttribute("width", String(pillW));
      rect.setAttribute("height", String(pillH));
      rect.setAttribute("class", "edge-pill-bg");
      gCrossEdges.appendChild(rect);

      const txt = document.createElementNS(ns, "text");
      txt.setAttribute("x", String(lx));
      txt.setAttribute("y", String(ly + 3.5));
      txt.setAttribute("text-anchor", "middle");
      txt.setAttribute("class", "edge-pill-text");
      txt.textContent = lblText;
      gCrossEdges.appendChild(txt);
    }

    lastCoords = coords;
    lastVisibleNodes = nodes;
    updateSearchResults(snap, nodes);

    if (shouldFit) fitView(coords);
    else applyTransform();

    if (selectedNodeId) {
      const selNode = snap.nodes.find(n => n.id === selectedNodeId);
      if (selNode) openDrawer(snap, selNode);
    }
  }

  function copyTextWithFeedback(text, btn) {
    const done = () => {
      if (!btn) return;
      const orig = btn.textContent;
      btn.textContent = "已复制";
      setTimeout(() => { btn.textContent = orig; }, 1200);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done).catch(() => {});
    } else {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand("copy"); done(); } catch (_) {}
      ta.remove();
    }
  }

  function openDrawer(snap, node) {
    el("drawer").classList.remove("hidden");
    el("drawerTitle").textContent = `${node.id} · ${node.title}`;
    const arts = snap.artifacts.filter(a => a.node_id === node.id);
    const links = snap.edges.filter(e => e.from_node === node.id || e.to_node === node.id);
    const depParents = snap.edges.filter(e => e.from_node === node.id && e.relation === "depends_on").map(e => e.to_node);
    const sess = snap.sessions.find(s => s.id === node.session_id);
    const nodeMap = new Map(snap.nodes.map(n => [n.id, n]));
    const handoffCmd = `mindtrail context ${snap.task.id} --focus ${node.id}`;

    let html = `
      <div class="section">
        <div class="kv">
          <span class="badge">状态: <strong>${escapeHtml(node.status)}</strong></span>
          <span class="badge">类型: ${escapeHtml(node.type)}</span>
          ${node.parent_id ? `<span class="badge">父节点: ${escapeHtml(node.parent_id)}</span>` : `<span class="badge">根节点</span>`}
          ${depParents.length > 0 ? `<span class="badge">依赖基座: ${escapeHtml(depParents.join(", "))}</span>` : ""}
          ${node.session_id ? `<span class="badge">会话: ${escapeHtml(node.session_id)}${sess && sess.agent_name ? " (" + escapeHtml(sess.agent_name) + ")" : ""}</span>` : ""}
        </div>
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-top:6px">
          <span style="font-size:11.5px;color:var(--muted)">更新时间: ${escapeHtml(node.updated_at.replace("T", " ").slice(0, 19))}</span>
          <button class="btn-xs" id="copyHandoffBtn" title="${escapeHtml(handoffCmd)}">复制交接指令</button>
        </div>
      </div>

      <div class="section">
        <div class="section-title">摘要与决策说明</div>
        <div class="summary-box">${node.summary_html ? node.summary_html : (node.summary ? escapeHtml(node.summary) : '<span style="color:#94a3b8">（暂无说明）</span>')}</div>
      </div>
    `;

    html += `<div class="section"><div class="section-title">关联产物 (${arts.length})</div>`;
    if (arts.length === 0) {
      html += `<div style="color:#94a3b8;font-size:12px">暂无绑定产物</div>`;
    } else {
      for (const a of arts) {
        const uriTrim = (a.uri || "").trim();
        const isHttpUrl = /^https?:\/\//i.test(uriTrim);
        const canPreview = !isHttpUrl && (a.kind === "file" || a.kind === "doc") && (LIVE_MODE || !!embeddedFiles[a.id]);
        html += `
          <div class="art-card">
            <div class="art-head">
              <span class="badge">${escapeHtml(a.id)} · ${escapeHtml(a.kind)}</span>
              <span class="art-actions">
                ${isHttpUrl ? `<a class="art-link-btn" href="${escapeHtml(uriTrim)}" target="_blank" rel="noopener noreferrer">打开链接 ↗</a>` : ""}
                ${canPreview ? `<button class="btn-xs" data-open-art="${escapeHtml(a.id)}">查看文件</button>` : ""}
                <button class="btn-xs" data-copy-uri="${escapeHtml(uriTrim)}">复制</button>
              </span>
            </div>
            <div class="art-uri">${isHttpUrl ? `<a href="${escapeHtml(uriTrim)}" target="_blank" rel="noopener noreferrer">${escapeHtml(uriTrim)}</a>` : escapeHtml(uriTrim)}</div>
            ${a.description ? `<div class="art-desc">${escapeHtml(a.description)}</div>` : ""}
            ${a.content_preview ? `<div class="art-preview">${escapeHtml(a.content_preview)}</div>` : ""}
          </div>
        `;
      }
    }
    html += `</div>`;

    if (links.length > 0) {
      html += `<div class="section"><div class="section-title">跨分支关联 (${links.length})</div>`;
      for (const e of links) {
        const isOut = e.from_node === node.id;
        const otherId = isOut ? e.to_node : e.from_node;
        const otherNode = nodeMap.get(otherId);
        html += `
          <div class="link-card" data-jump="${escapeHtml(otherId)}">
            <div class="link-row-top">
              <span class="link-node-id">${escapeHtml(e.from_node)}</span>
              <span class="link-rel-pill">→ ${escapeHtml(e.relation)} →</span>
              <span class="link-node-id">${escapeHtml(e.to_node)}</span>
            </div>
            ${otherNode ? `<div class="link-note" style="color:var(--text);font-weight:500">${escapeHtml(otherId)}: ${escapeHtml(otherNode.title)}</div>` : ""}
            ${e.note ? `<div class="link-note">${escapeHtml(e.note)}</div>` : ""}
          </div>
        `;
      }
      html += `</div>`;
    }

    el("drawerBody").innerHTML = html;
    const copyHandoffBtn = el("copyHandoffBtn");
    if (copyHandoffBtn) {
      copyHandoffBtn.addEventListener("click", () => copyTextWithFeedback(handoffCmd, copyHandoffBtn));
    }
    el("drawerBody").querySelectorAll("[data-copy-uri]").forEach(btn => {
      btn.addEventListener("click", () => copyTextWithFeedback(btn.getAttribute("data-copy-uri"), btn));
    });
    el("drawerBody").querySelectorAll("[data-jump]").forEach(item => {
      item.addEventListener("click", () => {
        focusAndCenterNode(item.getAttribute("data-jump"));
      });
    });
    el("drawerBody").querySelectorAll("[data-open-art]").forEach(btn => {
      btn.addEventListener("click", () => openArtifactFile(btn.getAttribute("data-open-art")));
    });
  }

  async function openArtifactFile(artId) {
    const ownerTask = currentTaskId;
    let data = embeddedFiles[artId];
    if (LIVE_MODE) {
      try {
        if (HOST_PANEL) data = await hostRequest("preview", {artifact:artId});
        else {
          const res = await fetch(`/api/artifact?id=${encodeURIComponent(artId)}`, { cache: "no-store" });
          data = await res.json();
        }
      } catch (e) {
        data = { ok: false, error: "请求本地文件接口失败: " + e };
      }
    }
    if (ownerTask !== currentTaskId) return;
    if (!data || !data.ok) {
      const reason = data?.error || "无法加载该文件内容";
      if (HOST_PANEL) {
        const hint = document.createElement("p");
        hint.className = "art-preview";
        hint.textContent = reason;
        el("drawerBody").querySelector("[data-open-art='" + artId + "']")?.closest(".art-card")?.append(hint);
      } else alert(reason);
      return;
    }
    currentModalFile = data;
    modalRenderMd = data.ext === ".md" || data.ext === ".markdown";
    el("modalToggleMdBtn").style.display = modalRenderMd ? "inline-block" : "none";
    renderFileModal();
    el("fileModal").classList.add("open");
  }

  function renderFileModal() {
    const f = currentModalFile;
    if (!f) return;
    const rangeTxt = f.start_line ? ` (L${f.start_line}${f.end_line && f.end_line !== f.start_line ? "-L" + f.end_line : ""})` : "";
    el("modalTitle").textContent = `${f.name}${rangeTxt}${f.truncated ? " [已截断前 128KB]" : ""}`;
    el("modalPath").textContent = f.path;

    const body = el("modalBody");
    if ((f.ext === ".md" || f.ext === ".markdown") && modalRenderMd) {
      el("modalToggleMdBtn").textContent = "查看源码";
      body.innerHTML = `<div class="md-view">${f.rendered_html || escapeHtml(f.content)}</div>`;
      return;
    }
    if (f.ext === ".md" || f.ext === ".markdown") {
      el("modalToggleMdBtn").textContent = "渲染预览";
    }
    const lines = f.content.split(/\r?\n/);
    let rows = "";
    for (let i = 0; i < lines.length; i++) {
      const ln = i + 1;
      const hl = f.start_line && ln >= f.start_line && ln <= (f.end_line || f.start_line);
      rows += `<tr${hl ? ' class="hl" id="hl-first"' : ""}><td class="ln">${ln}</td><td class="code">${escapeHtml(lines[i])}</td></tr>`;
    }
    body.innerHTML = `<table class="code-table">${rows}</table>`;
    const firstHl = body.querySelector("tr.hl");
    if (firstHl) firstHl.scrollIntoView({ block: "center" });
  }

  function applyTransform() {
    el("viewport").setAttribute("transform", `translate(${tx}, ${ty}) scale(${scale})`);
  }

  function centerOnNode(nodeId) {
    const box = lastCoords.get(nodeId);
    if (!box) return;
    const wrap = el("canvasWrap");
    const ww = wrap.clientWidth || 900;
    const wh = wrap.clientHeight || 600;
    scale = Math.max(0.85, Math.min(1.15, scale));
    tx = ww / 2 - (box.x + box.w / 2) * scale;
    ty = wh / 2 - (box.y + box.h / 2) * scale;
    applyTransform();
  }

  function focusAndCenterNode(nodeId) {
    if (!nodeId) return;
    // Auto-expand any collapsed ancestor so the target node is visible
    const snap = getCurrentSnapshot();
    if (snap && collapsedNodes.size > 0) {
      const byId = new Map(snap.nodes.map(n => [n.id, n]));
      let cur = byId.get(nodeId);
      const seen = new Set();
      while (cur && cur.parent_id && !seen.has(cur.id)) {
        seen.add(cur.id);
        collapsedNodes.delete(cur.parent_id);
        cur = byId.get(cur.parent_id);
      }
    }
    selectedNodeId = nodeId;
    renderAll(false);
    centerOnNode(nodeId);
  }

  function updateSearchResults(snap, visibleNodes) {
    const q = searchQuery.trim().toLowerCase();
    const dd = el("searchDropdown");
    const cntEl = el("searchCount");
    const prevBtn = el("searchPrevBtn");
    const nextBtn = el("searchNextBtn");

    if (!q) {
      searchMatches = [];
      searchMatchIdx = -1;
      dd.classList.remove("open");
      dd.innerHTML = "";
      cntEl.style.display = "none";
      prevBtn.style.display = "none";
      nextBtn.style.display = "none";
      return;
    }

    searchMatches = visibleNodes.filter(
      n => n.title.toLowerCase().includes(q) || (n.summary || "").toLowerCase().includes(q) || n.id.toLowerCase().includes(q)
    );
    if (searchMatches.length === 0) {
      searchMatchIdx = -1;
      cntEl.textContent = "0/0";
      cntEl.style.display = "inline-block";
      prevBtn.style.display = "none";
      nextBtn.style.display = "none";
      dd.innerHTML = '<div style="padding:8px;font-size:12px;color:#94a3b8">无匹配节点</div>';
      dd.classList.add("open");
      return;
    }

    if (searchMatchIdx < 0 || searchMatchIdx >= searchMatches.length) {
      const selIdx = searchMatches.findIndex(n => n.id === selectedNodeId);
      searchMatchIdx = selIdx >= 0 ? selIdx : 0;
    }
    cntEl.textContent = `${searchMatchIdx + 1}/${searchMatches.length}`;
    cntEl.style.display = "inline-block";
    prevBtn.style.display = "inline-block";
    nextBtn.style.display = "inline-block";

    dd.innerHTML = searchMatches.map((n, i) => `
      <div class="search-item${i === searchMatchIdx ? " active" : ""}" data-search-idx="${i}">
        <div class="search-item-head">
          <span>${STATUS_ICON[n.status] || "?"} ${escapeHtml(n.id)}</span>
          <span>· ${escapeHtml(n.type)}</span>
          ${n.session_id ? `<span>· ${escapeHtml(n.session_id)}</span>` : ""}
        </div>
        <div class="search-item-title">${escapeHtml(n.title)}</div>
        ${n.summary ? `<div class="search-item-sum">${escapeHtml(n.summary.replace(/\n/g, " "))}</div>` : ""}
      </div>
    `).join("");
    dd.querySelectorAll("[data-search-idx]").forEach(item => {
      item.addEventListener("click", () => {
        const idx = parseInt(item.getAttribute("data-search-idx"), 10);
        jumpToSearchMatch(idx);
        dd.classList.remove("open");
      });
    });
  }

  function jumpToSearchMatch(idx) {
    if (searchMatches.length === 0) return;
    searchMatchIdx = ((idx % searchMatches.length) + searchMatches.length) % searchMatches.length;
    const target = searchMatches[searchMatchIdx];
    focusAndCenterNode(target.id);
  }

  function computeGraphBounds(coords) {
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const c of coords.values()) {
      minX = Math.min(minX, c.x);
      minY = Math.min(minY, c.y);
      maxX = Math.max(maxX, c.x + c.w + 110);
      maxY = Math.max(maxY, c.y + c.h + 48);
    }
    if (!isFinite(minX)) return { minX: 0, minY: 0, width: 640, height: 360 };
    const pad = 40;
    return {
      minX: minX - pad,
      minY: minY - pad,
      width: Math.max(320, maxX - minX + pad * 2),
      height: Math.max(200, maxY - minY + pad * 2),
    };
  }

  function buildExportSvg(pureSvgCards) {
    const bounds = computeGraphBounds(lastCoords);
    const svgEl = el("dag");
    const defsHtml = svgEl.querySelector("defs").outerHTML;
    const vpClone = el("viewport").cloneNode(true);
    vpClone.removeAttribute("transform");

    if (pureSvgCards) {
      // Fallback: replace foreignObject HTML cards with pure SVG rects/text for strict canvas security
      const stColors = {
        done: { bar: "#22c55e", bg: "#ffffff", border: "#e2e8f0", badgeBg: "#f0fdf4", badgeFg: "#15803d" },
        active: { bar: "#2563eb", bg: "#fcfdff", border: "#cbd5e1", badgeBg: "#eff6ff", badgeFg: "#1d4ed8" },
        dead_end: { bar: "#ef4444", bg: "#fffafa", border: "#fca5a5", badgeBg: "#fef2f2", badgeFg: "#b91c1c" },
        todo: { bar: "#94a3b8", bg: "#ffffff", border: "#e2e8f0", badgeBg: "#f1f5f9", badgeFg: "#475569" },
        blocked: { bar: "#f59e0b", bg: "#ffffff", border: "#fde68a", badgeBg: "#fffbeb", badgeFg: "#b45309" },
      };
      const ns = "http://www.w3.org/2000/svg";
      const nodeLayer = vpClone.children[1];
      if (nodeLayer) {
        nodeLayer.innerHTML = "";
        for (const n of lastVisibleNodes) {
          const box = lastCoords.get(n.id);
          if (!box) continue;
          const col = stColors[n.status] || stColors.todo;
          const g = document.createElementNS(ns, "g");
          g.setAttribute("transform", `translate(${box.x}, ${box.y})`);
          const trunc = (s, max) => (s && s.length > max ? s.slice(0, max - 1) + "…" : (s || ""));
          g.innerHTML = `
            <rect width="${box.w}" height="${box.h}" rx="8" ry="8" fill="${col.bg}" stroke="${col.border}" stroke-width="1" />
            <rect width="4" height="${box.h}" rx="2" fill="${col.bar}" />
            <text x="12" y="21" font-size="10.5" font-weight="600" fill="${col.badgeFg}">${escapeHtml((STATUS_ICON[n.status] || "?") + " " + n.id + " · " + n.type)}</text>
            <text x="12" y="42" font-size="12.5" font-weight="600" fill="#0f172a">${escapeHtml(trunc(n.title, 22))}</text>
            <text x="12" y="61" font-size="10.5" fill="#64748b">${escapeHtml(trunc((n.summary || "").replace(/\n/g, " "), 30))}</text>
          `;
          nodeLayer.appendChild(g);
        }
      }
    }

    const styleTag = document.querySelector("style").textContent;
    const svgText = [
      `<?xml version="1.0" encoding="UTF-8"?>`,
      `<svg xmlns="http://www.w3.org/2000/svg" xmlns:xhtml="http://www.w3.org/1999/xhtml" width="${Math.ceil(bounds.width)}" height="${Math.ceil(bounds.height)}" viewBox="${bounds.minX} ${bounds.minY} ${bounds.width} ${bounds.height}">`,
      `<style><![CDATA[${styleTag}]]></style>`,
      defsHtml,
      `<rect x="${bounds.minX}" y="${bounds.minY}" width="${bounds.width}" height="${bounds.height}" fill="#f8fafc" />`,
      vpClone.outerHTML,
      `</svg>`,
    ].join("\n");
    return { svgText, bounds };
  }

  function triggerDownload(blob, filename) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function exportSvg() {
    const snap = getCurrentSnapshot();
    const prefix = snap ? snap.task.id : "mindtrail";
    const { svgText } = buildExportSvg(false);
    const blob = new Blob([svgText], { type: "image/svg+xml;charset=utf-8" });
    triggerDownload(blob, `${prefix}-roadmap.svg`);
  }

  function exportPng() {
    const snap = getCurrentSnapshot();
    const prefix = snap ? snap.task.id : "mindtrail";

    function renderToPng(pureSvgCards) {
      const { svgText, bounds } = buildExportSvg(pureSvgCards);
      const dpr = 2;
      const canvas = document.createElement("canvas");
      canvas.width = Math.ceil(bounds.width * dpr);
      canvas.height = Math.ceil(bounds.height * dpr);
      const ctx = canvas.getContext("2d");
      ctx.scale(dpr, dpr);

      const img = new Image();
      img.onload = () => {
        try {
          ctx.drawImage(img, 0, 0, bounds.width, bounds.height);
          canvas.toBlob((blob) => {
            if (blob) {
              triggerDownload(blob, `${prefix}-roadmap.png`);
            } else if (!pureSvgCards) {
              renderToPng(true);
            }
          }, "image/png");
        } catch (_) {
          if (!pureSvgCards) renderToPng(true);
        }
      };
      img.onerror = () => {
        if (!pureSvgCards) renderToPng(true);
      };
      img.src = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svgText);
    }

    renderToPng(false);
  }

  function fitView(coords) {
    if (!coords || coords.size === 0) {
      scale = 1; tx = 60; ty = 100; applyTransform(); return;
    }
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const c of coords.values()) {
      minX = Math.min(minX, c.x);
      minY = Math.min(minY, c.y);
      maxX = Math.max(maxX, c.x + c.w + 90); // room for right-routed cross edges
      maxY = Math.max(maxY, c.y + c.h);
    }
    const wrap = el("canvasWrap");
    const ww = wrap.clientWidth || 900;
    const wh = wrap.clientHeight || 600;
    const gw = Math.max(maxX - minX, 240);
    const gh = Math.max(maxY - minY, 160);
    scale = Math.min(1.08, Math.min((ww - 100) / gw, (wh - 160) / gh));
    tx = (ww - gw * scale) / 2 - minX * scale;
    ty = Math.max(100, (wh - gh * scale) / 2 - minY * scale + 20);
    applyTransform();
  }

  // Controls
  el("deleteTask")?.addEventListener("click", deleteCurrentTask);
  el("taskSelect").addEventListener("change", (e) => {
    manualTask = true;
    currentTaskId = e.target.value;
    if (el("taskNotice")) el("taskNotice").textContent = "";
    resetTaskView();
    renderAll(true);
  });
  el("sessionFilter").addEventListener("change", (e) => { sessionFilter = e.target.value; renderAll(false); });
  el("sessionsBtn").addEventListener("click", () => {
    const p = el("sessionsPanel");
    p.classList.toggle("hidden");
    el("sessionsBtn").classList.toggle("toggled", !p.classList.contains("hidden"));
  });
  el("closeSessionsBtn").addEventListener("click", () => {
    el("sessionsPanel").classList.add("hidden");
    el("sessionsBtn").classList.remove("toggled");
  });
  el("clearSessFilterBtn").addEventListener("click", () => {
    sessionFilter = "";
    el("sessionFilter").value = "";
    renderAll(false);
  });
  el("searchInput").addEventListener("input", (e) => {
    searchQuery = e.target.value;
    searchMatchIdx = 0;
    renderAll(false);
    if (searchQuery.trim()) el("searchDropdown").classList.add("open");
  });
  el("searchInput").addEventListener("focus", () => {
    if (searchQuery.trim() && searchMatches.length > 0) el("searchDropdown").classList.add("open");
  });
  el("searchInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      if (searchMatches.length > 0) {
        jumpToSearchMatch(e.shiftKey ? searchMatchIdx - 1 : searchMatchIdx + 1);
        el("searchDropdown").classList.remove("open");
      }
    } else if (e.key === "Escape") {
      el("searchDropdown").classList.remove("open");
    }
  });
  el("searchPrevBtn").addEventListener("click", () => jumpToSearchMatch(searchMatchIdx - 1));
  el("searchNextBtn").addEventListener("click", () => jumpToSearchMatch(searchMatchIdx + 1));
  document.addEventListener("click", (e) => {
    if (!e.target.closest("#searchWrap")) el("searchDropdown").classList.remove("open");
  });
  el("exportSvgBtn").addEventListener("click", exportSvg);
  el("exportPngBtn").addEventListener("click", exportPng);
  el("layoutBtn").addEventListener("click", () => {
    layoutDir = layoutDir === "LR" ? "TB" : "LR";
    el("layoutBtn").textContent = layoutDir === "LR" ? "布局: 左 → 右" : "布局: 上 ↓ 下";
    renderAll(true);
  });
  el("hideDeadBtn").addEventListener("click", () => {
    hideDead = !hideDead;
    el("hideDeadBtn").classList.toggle("toggled", hideDead);
    renderAll(false);
  });
  el("closeDrawerBtn").addEventListener("click", () => {
    selectedNodeId = null;
    el("drawer").classList.add("hidden");
    renderAll(false);
  });
  el("zoomInBtn").addEventListener("click", () => { scale = Math.min(2.4, scale * 1.16); applyTransform(); });
  el("zoomOutBtn").addEventListener("click", () => { scale = Math.max(0.25, scale / 1.16); applyTransform(); });
  el("fitBtn").addEventListener("click", () => renderAll(true));
  el("expandAllBtn").addEventListener("click", () => {
    collapsedNodes.clear();
    renderAll(true);
  });

  // Modal controls
  el("modalCloseBtn").addEventListener("click", () => el("fileModal").classList.remove("open"));
  el("fileModal").addEventListener("click", (e) => {
    if (e.target === el("fileModal")) el("fileModal").classList.remove("open");
  });
  el("modalToggleMdBtn").addEventListener("click", () => {
    modalRenderMd = !modalRenderMd;
    renderFileModal();
  });
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape") el("fileModal").classList.remove("open");
  });

  // Timeline
  el("tlSlider").addEventListener("input", (e) => { timelineIndex = parseInt(e.target.value, 10); renderAll(false); });
  el("tlPrev").addEventListener("click", () => { if (timelineIndex !== null && timelineIndex > 0) { timelineIndex--; renderAll(false); } });
  el("tlNext").addEventListener("click", () => {
    const snap = getCurrentSnapshot();
    if (snap && timelineIndex !== null && timelineIndex < snap.events.length - 1) { timelineIndex++; renderAll(false); }
  });

  // Pan & wheel zoom
  const wrap = el("canvasWrap");
  let didDrag = false;
  wrap.addEventListener("mousedown", (e) => {
    if (e.target.closest(".task-banner") || e.target.closest(".zoom-controls") || e.target.closest(".node-card") || e.target.closest(".collapse-toggle")) return;
    isPanning = true;
    didDrag = false;
    wrap.classList.add("grabbing");
    startX = e.clientX - tx;
    startY = e.clientY - ty;
  });
  window.addEventListener("mousemove", (e) => {
    if (!isPanning) return;
    const nx = e.clientX - startX;
    const ny = e.clientY - startY;
    if (Math.abs(nx - tx) > 3 || Math.abs(ny - ty) > 3) didDrag = true;
    tx = nx;
    ty = ny;
    applyTransform();
  });
  window.addEventListener("mouseup", () => { isPanning = false; wrap.classList.remove("grabbing"); });
  wrap.addEventListener("click", (e) => {
    if (didDrag) return;
    if (e.target.closest(".task-banner") || e.target.closest(".zoom-controls") || e.target.closest(".node-card") || e.target.closest(".collapse-toggle")) return;
    if (selectedNodeId) {
      selectedNodeId = null;
      el("drawer").classList.add("hidden");
      renderAll(false);
    }
  });
  wrap.addEventListener("wheel", (e) => {
    e.preventDefault();
    const factor = e.deltaY < 0 ? 1.1 : 0.91;
    const rect = wrap.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    const my = e.clientY - rect.top;
    const newScale = Math.min(2.4, Math.max(0.25, scale * factor));
    tx = mx - (mx - tx) * (newScale / scale);
    ty = my - (my - ty) * (newScale / scale);
    scale = newScale;
    applyTransform();
  }, { passive: false });

  if (LIVE_MODE) {
    const btn = el("liveBtn");
    btn.style.display = "inline-block";
    btn.addEventListener("click", () => {
      liveEnabled = !liveEnabled;
      btn.textContent = liveEnabled ? "Live: ON" : "Live: OFF";
      btn.classList.toggle("toggled", liveEnabled);
      if (liveEnabled) fetchLive(true);
    });
    setInterval(fetchLive, 2500);
  }

  loadEmbedded();
})();
</script>
</body>
</html>
"""


def render_single_file_html(
    snapshots: list[TaskSnapshot],
    initial_task_id: Optional[str] = None,
    live_mode: bool = False,
    embed_files: bool = True,
    host_panel: bool = False,
    allow_delete: bool = False,
) -> str:
    """Render a completely self-contained, offline-ready single-file HTML DAG."""
    payload = _serialize_snapshots(snapshots)
    json_str = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    files_map = {} if (live_mode or not embed_files) else _collect_embedded_files(snapshots)
    files_str = json.dumps(files_map, ensure_ascii=False).replace("</", "<\\/")
    # Insert values in one pass so placeholders in user notes cannot alter the template.
    slots = {
        "__DELETE_CONTROL__": (
            '<button id="deleteTask" hidden>删除任务</button><span id="taskNotice" role="status"></span>'
            if live_mode and allow_delete else ""
        ),
        "__EMBEDDED_DATA__": json_str,
        "__EMBEDDED_FILES__": files_str,
        "__LIVE_MODE__": json.dumps(live_mode),
        "__HOST_PANEL__": json.dumps(host_panel),
        "__INITIAL_TASK_ID__": json.dumps(initial_task_id).replace("<", "\\u003c"),
    }
    html = re.sub("|".join(slots), lambda m: slots[m.group()], HTML_TEMPLATE)
    if host_panel:
        policy = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                  "img-src data: blob:; connect-src 'none'; base-uri 'none'; form-action 'none'")
        html = html.replace("<head>", '<head><meta http-equiv="Content-Security-Policy" content="' + policy + '">', 1)
    return html


def bind_ui_server(
    host: str,
    port: int,
    handler_cls: type[BaseHTTPRequestHandler],
    max_attempts: int = 20,
) -> tuple[ThreadingHTTPServer, int]:
    """Bind ThreadingHTTPServer, auto-incrementing port on EADDRINUSE."""
    if port == 0:
        server = ThreadingHTTPServer((host, 0), handler_cls)
        return server, int(server.server_address[1])

    attempts = max(1, max_attempts)
    last_err: Optional[OSError] = None
    for candidate in range(port, port + attempts):
        if candidate > 65535:
            break
        try:
            server = ThreadingHTTPServer((host, candidate), handler_cls)
            return server, int(server.server_address[1])
        except OSError as e:
            if e.errno == errno.EADDRINUSE:
                last_err = e
                continue
            raise
    end_port = min(65535, port + attempts - 1)
    raise MindTrailError(
        f"Failed to bind MindTrail UI on {host}:{port}-{end_port} (ports in use)."
    ) from last_err


def create_ui_handler(
    store: MindTrailStore,
    task_id: Optional[str] = None,
) -> type[BaseHTTPRequestHandler]:
    """Build the HTTP request handler class for MindTrail Live UI."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _send_json(self, obj: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _local_ui(self) -> bool:
            address, port = self.server.server_address[:2]
            return address == "127.0.0.1" and self.headers.get("Host") in {
                f"127.0.0.1:{port}", f"localhost:{port}",
            }

        def do_DELETE(self) -> None:
            match = re.fullmatch(r"/api/tasks/(T-[0-9]+)", self.path)
            if not match:
                return self._send_json({"error": "无效的任务地址"}, HTTPStatus.NOT_FOUND)
            task = match[1]
            if (not self._local_ui()
                    or self.headers.get("Origin") != f"http://{self.headers['Host']}"
                    or self.headers.get("X-MindTrail-Confirm") != task):
                return self._send_json({"error": "请在本机页面确认删除"}, HTTPStatus.FORBIDDEN)
            try:
                store.delete_task(task)
            except MindTrailError:
                return self._send_json({"error": "任务已不存在"}, HTTPStatus.NOT_FOUND)
            self._send_json({"deleted": task})

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                snaps = store.get_all_snapshots()
                body = render_single_file_html(
                    snaps, initial_task_id=task_id, live_mode=True, allow_delete=self._local_ui()
                ).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif parsed.path == "/api/snapshots":
                snaps = _serialize_snapshots(store.get_all_snapshots())
                self._send_json(snaps)
            elif parsed.path == "/api/artifact":
                qs = parse_qs(parsed.query)
                art_id = (qs.get("id") or [""])[0]
                try:
                    art = store.get_artifact(art_id)
                except MindTrailError:
                    self._send_json({"ok": False, "error": f"Artifact '{art_id}' not found."}, HTTPStatus.NOT_FOUND)
                    return
                task = store.get_task(art.task_id)
                self._send_json(read_artifact_file(art, workspace=task.workspace))
            else:
                self.send_error(HTTPStatus.NOT_FOUND)

    return Handler


def serve_ui(
    store: MindTrailStore,
    task_id: Optional[str] = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    max_port_attempts: int = 20,
    on_ready: Optional[Callable[[str, int, bool], None]] = None,
) -> None:
    """Start a zero-dependency stdlib HTTP server serving the live interactive DAG & artifact files."""
    handler_cls = create_ui_handler(store=store, task_id=task_id)
    server, actual_port = bind_ui_server(
        host=host, port=port, handler_cls=handler_cls, max_attempts=max_port_attempts
    )
    url = f"http://{host}:{actual_port}/"
    if on_ready is not None:
        on_ready(url, actual_port, port != 0 and actual_port != port)
    if open_browser:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
