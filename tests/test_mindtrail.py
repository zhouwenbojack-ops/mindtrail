"""Unit and end-to-end CLI tests for MindTrail."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

from typer.testing import CliRunner

from mindtrail.cli import app
from mindtrail.context import build_context_data, render_context_markdown
from mindtrail.exporters import export_markdown, export_mermaid
from mindtrail.models import (
    ArtifactKind,
    EdgeRelation,
    NodeStatus,
    NodeType,
    SessionStatus,
    TaskStatus,
)
from mindtrail.storage import (
    SESSION_MARKER_FILENAME,
    MindTrailError,
    MindTrailStore,
    resolve_data_dir,
    resolve_default_session,
)
from mindtrail.visualizer import (
    bind_ui_server,
    create_ui_handler,
    parse_file_uri,
    read_artifact_file,
    render_markdown_html,
    render_single_file_html,
)


class TestMindTrailStorageAndCore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "custom_mindtrail"
        self.store = MindTrailStore(data_dir=self.data_dir)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_resolve_data_dir_priority(self) -> None:
        old = os.environ.get("MINDTRAIL_DIR")
        try:
            os.environ["MINDTRAIL_DIR"] = str(self.data_dir)
            self.assertEqual(resolve_data_dir(None), self.data_dir.resolve())
            explicit = Path(self.tmp.name) / "override"
            self.assertEqual(resolve_data_dir(explicit), explicit.resolve())
        finally:
            if old is None:
                os.environ.pop("MINDTRAIL_DIR", None)
            else:
                os.environ["MINDTRAIL_DIR"] = old

    def test_full_exploration_lifecycle_and_context(self) -> None:
        task = self.store.create_task(
            title="Optimize KV Cache",
            goal="Reduce VRAM by 30% with <0.5% accuracy drop",
            workspace="/repo/llm-engine",
            tags=["perf", "vram"],
        )
        self.assertEqual(task.id, "T-01")

        s1 = self.store.start_session(task.id, agent_name="antigravity")
        self.assertEqual(s1.id, "T01-s01")

        n1 = self.store.add_node(
            task_id=task.id,
            title="Profile memory usage",
            node_type=NodeType.explore,
            status=NodeStatus.done,
            summary="KV Cache takes 68% VRAM at 32k context",
            session_id=s1.id,
        )
        self.assertEqual(n1.id, "T01-n01")

        n2 = self.store.branch_node(
            parent_node_id=n1.id,
            title="Try FP8 quantization",
            node_type=NodeType.hypothesis,
            status=NodeStatus.active,
            session_id=s1.id,
        )
        self.store.update_node(
            n2.id,
            status=NodeStatus.dead_end,
            summary="Accuracy dropped 4.2% on GSM8K, rejected",
            session_id=s1.id,
        )
        art = self.store.add_artifact(
            node_id=n2.id,
            kind=ArtifactKind.file,
            uri="src/kv_cache.py:45-120",
            description="FP8 prototype",
            content_preview="GSM8K: 78.1% -> 73.9%",
        )
        self.assertEqual(art.id, "T01-a01")

        # Second session branches from s1 onto a new direction
        n3 = self.store.branch_node(
            parent_node_id=n1.id,
            title="Tune PagedAttention block_size",
            node_type=NodeType.explore,
            status=NodeStatus.active,
        )
        s2 = self.store.start_session(
            task.id,
            focus_node_id=n3.id,
            parent_session_id=s1.id,
            agent_name="claude-code",
        )
        self.store.handoff_session(
            s1.id, summary="Ruled out FP8; focus on block_size", status=SessionStatus.closed
        )

        # Cross-branch link
        edge = self.store.link_nodes(
            n3.id, n2.id, relation=EdgeRelation.supersedes, note="Better accuracy/VRAM tradeoff"
        )
        self.assertEqual(edge.id, "T01-e01")

        # Context briefing should surface pitfalls, focus path, and handoff
        snap = self.store.get_task_snapshot(task.id)
        ctx = build_context_data(snap, focus_node_id=n3.id)
        self.assertEqual(len(ctx["pitfalls_and_dead_ends"]), 1)
        self.assertEqual(ctx["pitfalls_and_dead_ends"][0]["id"], n2.id)
        self.assertEqual([n["id"] for n in ctx["focus_path"]], [n1.id, n3.id])

        md = render_context_markdown(ctx)
        self.assertIn("DO NOT RETRY", md)
        self.assertIn("Accuracy dropped 4.2%", md)
        self.assertIn("Ruled out FP8", md)
        self.assertIn("supersedes", md)

        # Exporters
        mmd = export_mermaid(snap)
        self.assertIn("flowchart TD", mmd)
        self.assertIn("st_dead_end", mmd)
        self.assertIn("supersedes", mmd)

        report_md = export_markdown(snap)
        self.assertIn("# T-01: Optimize KV Cache", report_md)

        html = render_single_file_html([snap], initial_task_id=task.id, live_mode=False)
        self.assertIn("<!DOCTYPE html>", html)
        self.assertIn("Optimize KV Cache", html)
        self.assertIn("Accuracy dropped 4.2%", html)
        self.assertIn("src/kv_cache.py:45-120", html)

        # Events log recorded
        self.assertGreaterEqual(len(snap.events), 7)

    def test_validation_errors(self) -> None:
        t1 = self.store.create_task("Task 1")
        t2 = self.store.create_task("Task 2")
        n1 = self.store.add_node(t1.id, "N1")
        n2 = self.store.add_node(t2.id, "N2")

        with self.assertRaises(MindTrailError):
            self.store.link_nodes(n1.id, n1.id)
        with self.assertRaises(MindTrailError):
            self.store.link_nodes(n1.id, n2.id)
        with self.assertRaises(MindTrailError):
            self.store.get_node("n-999")

    def test_artifact_file_preview_and_embedding(self) -> None:
        sample = Path(self.tmp.name) / "demo.py"
        sample.write_text("line1\nline2\nline3\n", encoding="utf-8")
        path_str, s_line, e_line = parse_file_uri(f"{sample}:2-3")
        self.assertEqual(path_str, str(sample))
        self.assertEqual((s_line, e_line), (2, 3))

        task = self.store.create_task("Preview Task", workspace=self.tmp.name)
        node = self.store.add_node(task.id, "Check file")
        art = self.store.add_artifact(node.id, uri="demo.py:2-3", kind=ArtifactKind.file)
        loaded = read_artifact_file(art, workspace=task.workspace)
        self.assertTrue(loaded["ok"])
        self.assertEqual(loaded["start_line"], 2)
        self.assertEqual(loaded["end_line"], 3)
        self.assertIn("line2", loaded["content"])

        html = render_single_file_html([self.store.get_task_snapshot(task.id)], embed_files=True)
        self.assertIn("line2", html)

    def test_concurrent_writes(self) -> None:
        task = self.store.create_task("Concurrent Task")
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                local_store = MindTrailStore(data_dir=self.data_dir)
                for j in range(5):
                    local_store.add_node(task.id, f"Worker-{idx}-Node-{j}")
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(self.store.list_nodes(task.id)), 20)

    def test_task_scoped_ids_start_at_01_per_task(self) -> None:
        t1 = self.store.create_task("Task One")
        s1 = self.store.start_session(t1.id)
        n1 = self.store.add_node(t1.id, "T1 N1", session_id=s1.id)
        n1b = self.store.add_node(t1.id, "T1 N2", parent_id=n1.id, session_id=s1.id)
        a1 = self.store.add_artifact(n1.id, uri="a.py")
        e1 = self.store.link_nodes(n1b.id, n1.id)

        self.assertEqual((s1.id, n1.id, n1b.id, a1.id, e1.id), ("T01-s01", "T01-n01", "T01-n02", "T01-a01", "T01-e01"))

        t2 = self.store.create_task("Task Two")
        s2 = self.store.start_session(t2.id)
        n2 = self.store.add_node(t2.id, "T2 N1", session_id=s2.id)
        n2b = self.store.add_node(t2.id, "T2 N2", parent_id=n2.id, session_id=s2.id)
        a2 = self.store.add_artifact(n2.id, uri="b.py")
        e2 = self.store.link_nodes(n2b.id, n2.id)

        self.assertEqual((s2.id, n2.id, n2b.id, a2.id, e2.id), ("T02-s01", "T02-n01", "T02-n02", "T02-a01", "T02-e01"))

    def test_delete_is_atomic_and_scoped(self) -> None:
        store = self.store
        keep = store.create_task("Same title")
        store.start_session(keep.id, external_id="dsh:keep")
        before = store.get_task_snapshot(keep.id)
        target = store.create_task("Same title")
        first = store.start_session(target.id, external_id="dsh:first")
        store.start_session(target.id, external_id="dsh:second", parent_session_id=first.id)
        root = store.add_node(target.id, "Root", session_id=first.id)
        child = store.add_node(target.id, "Child", parent_id=root.id, session_id=first.id)
        store.link_nodes(child.id, root.id)
        file = self.data_dir / "example.txt"
        file.write_text("keep me", encoding="utf-8")
        store.add_artifact(root.id, uri=str(file))
        store.update_task(target.id, status=TaskStatus.archived)
        snapshot = store.get_task_snapshot(target.id)
        with self.assertRaises(RuntimeError), store.transaction():
            store.delete_task(target.id)
            raise RuntimeError("rollback")
        self.assertEqual(store.get_task_snapshot(target.id), snapshot)
        store.delete_task(target.id)
        self.assertRaises(MindTrailError, store.delete_task, target.id)
        self.assertEqual(store.get_all_snapshots(), [before])
        self.assertIsNone(store.session_by_external("dsh:first"))
        self.assertIsNone(store.session_by_external("dsh:second"))
        self.assertEqual(file.read_text(encoding="utf-8"), "keep me")
        with store._conn() as conn:
            for table in ("nodes", "edges", "sessions", "artifacts"):
                self.assertIsNone(conn.execute(f"SELECT 1 FROM {table} WHERE task_id=?", (target.id,)).fetchone())
            self.assertIsNone(conn.execute("SELECT 1 FROM counters WHERE name LIKE ?", ("%:" + target.id,)).fetchone())
        events = [e.event for e in store.list_events(target.id)]
        self.assertEqual(events.count("task.deleted"), 1)
        self.assertEqual(events[-1], "task.deleted")
        new = store.create_task("New")
        self.assertNotEqual(new.id, target.id)
        self.assertRaises(MindTrailError, store.start_session, new.id, external_id="dsh:first", inherited=True)
        self.assertEqual(store.start_session(new.id, external_id="dsh:first").task_id, new.id)

    def test_delete_http_requires_local_confirmation(self) -> None:
        from http.client import HTTPConnection

        target = self.store.create_task("Web")
        offline = render_single_file_html(self.store.get_all_snapshots())
        self.assertNotIn('<button id="deleteTask"', offline)
        server, port = bind_ui_server("127.0.0.1", 0, create_ui_handler(self.store))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = f"http://127.0.0.1:{port}"

        def delete(source, confirm, host=None):
            conn = HTTPConnection("127.0.0.1", port, timeout=3)
            headers = {"Origin": source, "X-MindTrail-Confirm": confirm}
            if host:
                headers["Host"] = host
            conn.request("DELETE", "/api/tasks/" + target.id, headers=headers)
            response = conn.getresponse()
            body = json.loads(response.read())
            conn.close()
            return response.status, body

        self.assertEqual(delete("null", target.id)[0], 403)
        self.assertEqual(delete("http://example.org", target.id, "example.org")[0], 403)
        self.assertEqual(delete(origin, "T-99")[0], 403)
        self.assertEqual(delete(origin, target.id), (200, {"deleted": target.id}))
        self.assertEqual(delete(origin, target.id)[0], 404)

    def test_live_ui_html_features(self) -> None:
        from urllib.request import urlopen

        task = self.store.create_task("Live UI Task")
        sess = self.store.start_session(task.id, agent_name="web-test")
        root = self.store.add_node(task.id, "Root Node", status=NodeStatus.active, session_id=sess.id)
        self.store.add_artifact(
            root.id,
            uri="https://example.org/docs/sample",
            kind=ArtifactKind.doc,
            description="Example document",
        )

        handler_cls = create_ui_handler(self.store, task_id=task.id)
        server, port = bind_ui_server("127.0.0.1", 0, handler_cls)
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/") as resp:
                html = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertIn("ancestor-hl", html)
                self.assertIn('<button id="deleteTask"', html)
                self.assertIn("collapsedNodes", html)
                self.assertIn("打开链接", html)
                self.assertNotIn("快捷操作", html)
        finally:
            server.shutdown()
            server.server_close()
            th.join(timeout=2.0)

    def test_markdown_it_rendering_and_legacy_normalization(self) -> None:
        # 1. Standard Markdown with GFM table, bold, inline code, link, and XSS escape
        md_src = (
            "- **结果**: `p99` 下降 30%\n"
            "- 详见 https://example.com/doc\n"
            "- <script>alert(1)</script>\n\n"
            "| 方案 | 耗时 |\n"
            "|---|---|\n"
            "| A | 10ms |\n"
        )
        rendered = render_markdown_html(md_src, normalize_legacy=True)
        self.assertIn("<strong>结果</strong>", rendered)
        self.assertIn("<code>p99</code>", rendered)
        self.assertIn('target="_blank"', rendered)
        self.assertIn("<table>", rendered)
        self.assertNotIn("<script>", rendered)

        # 2. Legacy single-line summary with Chinese colon + 1) / 2)
        legacy_1 = "核心结论：1) GPU Pooling 更快；2) PSFetch 稳定。"
        r1 = render_markdown_html(legacy_1, normalize_legacy=True)
        self.assertIn("<ol>", r1)
        self.assertIn("<li>GPU Pooling 更快；</li>", r1)

        # 3. Legacy single-line summary with (1) / (2)
        legacy_2 = "实测对比。(1) 方向A证伪；(2) 方向B大胜。"
        r2 = render_markdown_html(legacy_2, normalize_legacy=True)
        self.assertIn("<ol>", r2)
        self.assertIn("方向A证伪", r2)
        self.assertIn("方向B大胜", r2)

        # 4. Legacy single-line summary with >=2 Chinese semicolons
        legacy_3 = "指标A 10ms；指标B 20ms；指标C 30ms。"
        r3 = render_markdown_html(legacy_3, normalize_legacy=True)
        self.assertIn("<ul>", r3)
        self.assertEqual(r3.count("<li>"), 3)

        # 5. Markdown artifact file pre-renders GFM table via markdown-it-py
        md_file = Path(self.tmp.name) / "report.md"
        md_file.write_text("# 报告\n\n| K | V |\n|---|---|\n| qps | 907 |\n", encoding="utf-8")
        task = self.store.create_task("MD Art Task", workspace=self.tmp.name)
        node = self.store.add_node(task.id, "Check MD")
        art = self.store.add_artifact(node.id, uri="report.md", kind=ArtifactKind.doc)
        loaded = read_artifact_file(art, workspace=task.workspace)
        self.assertTrue(loaded["ok"])
        self.assertIn("<table>", loaded["rendered_html"])
        self.assertIn("<h1>报告</h1>", loaded["rendered_html"])

    def test_multi_parent_merge_cli_context_and_html(self) -> None:
        runner = CliRunner()
        res = runner.invoke(app, ["--data-dir", str(self.data_dir), "task", "create", "Merge DAG", "--json"])
        self.assertEqual(res.exit_code, 0, res.output)
        tid = json.loads(res.output)["id"]

        r_root = runner.invoke(app, ["--data-dir", str(self.data_dir), "node", "add", tid, "Baseline", "--json"])
        root_id = json.loads(r_root.output)["id"]

        r_a = runner.invoke(
            app, ["--data-dir", str(self.data_dir), "node", "add", tid, "Opt A", "-p", root_id, "--status", "done", "--json"]
        )
        opt_a = json.loads(r_a.output)["id"]

        r_b = runner.invoke(
            app, ["--data-dir", str(self.data_dir), "node", "add", tid, "Opt B", "-p", root_id, "--status", "done", "--json"]
        )
        opt_b = json.loads(r_b.output)["id"]

        # Multi-parent merge node built on BOTH Opt A and Opt B
        r_c = runner.invoke(
            app,
            ["--data-dir", str(self.data_dir), "node", "add", tid, "Combined Opt C", "-p", opt_a, "-p", opt_b, "--status", "active", "--json"],
        )
        self.assertEqual(r_c.exit_code, 0, r_c.output)
        c_data = json.loads(r_c.output)
        opt_c = c_data["id"]
        self.assertEqual(c_data["parent_id"], opt_a)
        self.assertEqual(c_data["depends_on"], [opt_b])

        snap = self.store.get_task_snapshot(tid)
        dep_edges = [e for e in snap.edges if e.relation == EdgeRelation.depends_on]
        self.assertEqual(len(dep_edges), 1)
        self.assertEqual((dep_edges[0].from_node, dep_edges[0].to_node), (opt_c, opt_b))

        # Context focus path on Opt C must include BOTH Opt A and Opt B in topological order
        ctx = build_context_data(snap, focus_node_id=opt_c)
        focus_ids = [n["id"] for n in ctx["focus_path"]]
        self.assertIn(root_id, focus_ids)
        self.assertIn(opt_a, focus_ids)
        self.assertIn(opt_b, focus_ids)
        self.assertEqual(focus_ids[-1], opt_c)
        md = render_context_markdown(ctx)
        self.assertIn(f"depends_on: {opt_b}", md)

        html = render_single_file_html([snap], initial_task_id=tid, live_mode=False)
        self.assertIn("edge-merge", html)
        self.assertIn("ancestorDepEdges", html)
        self.assertIn("依赖基座", html)

    def test_get_artifact_and_port_fallback(self) -> None:
        from http.server import BaseHTTPRequestHandler

        task = self.store.create_task("Artifact Lookup Task")
        node = self.store.add_node(task.id, "Node 1")
        art = self.store.add_artifact(node.id, uri="README.md", kind=ArtifactKind.doc)
        fetched = self.store.get_artifact(art.id)
        self.assertEqual(fetched.id, art.id)
        self.assertEqual(fetched.uri, "README.md")
        with self.assertRaises(MindTrailError):
            self.store.get_artifact("a-999")

        class DummyHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

        srv1, port1 = bind_ui_server("127.0.0.1", 0, DummyHandler)
        try:
            srv2, port2 = bind_ui_server("127.0.0.1", port1, DummyHandler, max_attempts=5)
            try:
                self.assertGreater(port2, port1)
            finally:
                srv2.server_close()

            with self.assertRaises(MindTrailError):
                bind_ui_server("127.0.0.1", port1, DummyHandler, max_attempts=1)
        finally:
            srv1.server_close()

    def test_default_session_resolution_priority(self) -> None:
        ws_dir = Path(self.tmp.name) / "ws_project"
        sub_dir = ws_dir / "nested" / "sub"
        sub_dir.mkdir(parents=True)

        task = self.store.create_task("Session Infer Task", workspace=str(ws_dir))
        s1 = self.store.start_session(task.id, agent_name="a1")

        # 1. Workspace unique active session fallback
        old_env = os.environ.pop("MINDTRAIL_SESSION", None)
        try:
            sid, src = resolve_default_session(self.store, task_id=task.id, cwd=sub_dir)
            self.assertEqual(sid, s1.id)
            self.assertTrue(src.startswith("workspace:"))

            # 2. Directory-level .mindtrail-session marker overrides workspace fallback
            s2 = self.store.start_session(task.id, agent_name="a2")
            (ws_dir / SESSION_MARKER_FILENAME).write_text(f"{s2.id}\n", encoding="utf-8")
            sid, src = resolve_default_session(self.store, task_id=task.id, cwd=sub_dir)
            self.assertEqual(sid, s2.id)
            self.assertTrue(src.startswith("file:"))

            # 3. MINDTRAIL_SESSION env var has highest priority
            os.environ["MINDTRAIL_SESSION"] = s1.id
            sid, src = resolve_default_session(self.store, task_id=task.id, cwd=sub_dir)
            self.assertEqual(sid, s1.id)
            self.assertEqual(src, "env:MINDTRAIL_SESSION")
        finally:
            if old_env is None:
                os.environ.pop("MINDTRAIL_SESSION", None)
            else:
                os.environ["MINDTRAIL_SESSION"] = old_env


class TestMindTrailCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "cli_store"
        self.runner = CliRunner()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run(self, *args: str) -> tuple[int, str]:
        result = self.runner.invoke(app, ["--data-dir", str(self.data_dir), *args])
        return result.exit_code, result.output

    def test_task_delete_confirmation(self) -> None:
        store = MindTrailStore(self.data_dir)
        task = store.create_task("Demo")
        args = ["--data-dir", str(self.data_dir), "task", "delete", task.id]
        cancelled = self.runner.invoke(app, args, input="n\n")
        self.assertNotEqual(cancelled.exit_code, 0)
        self.assertIn(task.title, cancelled.output)
        refused = self.runner.invoke(app, [*args, "--json"])
        self.assertNotEqual(refused.exit_code, 0)
        self.assertIn("--yes", json.loads(refused.output)["error"])
        self.assertEqual(store.list_tasks(), [task])
        accepted = self.runner.invoke(app, args, input="y\n")
        self.assertEqual(accepted.exit_code, 0, accepted.output)
        self.assertEqual(store.list_tasks(), [])
        missing = self.runner.invoke(app, [*args, "--yes", "--json"])
        self.assertNotEqual(missing.exit_code, 0)
        self.assertIn("not found", json.loads(missing.output)["error"])
        other = store.create_task("Other")
        code, out = self._run("--json", "task", "delete", other.id, "-y")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out), {"deleted": other.id})

    def test_cli_end_to_end(self) -> None:
        code, out = self._run("task", "create", "Design MindTrail", "--goal", "Build MVP", "--json")
        self.assertEqual(code, 0, out)
        task = json.loads(out)
        self.assertEqual(task["id"], "T-01")

        code, out = self._run(
            "session", "start", "T-01", "--agent", "antigravity",
            "--title", "Main design session", "--conv-id", "conv-abc-123", "--json"
        )
        self.assertEqual(code, 0, out)
        sess = json.loads(out)
        self.assertEqual(sess["id"], "T01-s01")
        self.assertEqual(sess["title"], "Main design session")
        self.assertEqual(sess["external_id"], "conv-abc-123")

        code, out = self._run(
            "session", "update", "T01-s01", "--title", "Updated title", "--json"
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["title"], "Updated title")

        code, out = self._run(
            "node", "add", "T-01", "Root exploration", "--type", "goal", "--status", "active", "--session", "T01-s01", "--json"
        )
        self.assertEqual(code, 0, out)
        n1 = json.loads(out)
        self.assertEqual(n1["id"], "T01-n01")

        code, out = self._run(
            "node", "branch", "T01-n01", "Dead end idea", "--type", "hypothesis", "--status", "dead_end",
            "--summary", "Too slow", "--session", "T01-s01", "--json"
        )
        self.assertEqual(code, 0, out)
        n2 = json.loads(out)
        self.assertEqual(n2["parent_id"], "T01-n01")

        code, out = self._run(
            "artifact", "add", "T01-n02", "--kind", "snippet", "--uri", "bench-1",
            "--desc", "Latency log", "--preview", "p99=500ms", "--json"
        )
        self.assertEqual(code, 0, out)

        code, out = self._run("context", "T-01", "--focus", "T01-n01")
        self.assertEqual(code, 0, out)
        self.assertIn("Dead end idea", out)
        self.assertIn("Too slow", out)

        code, out = self._run("show", "T-01")
        self.assertEqual(code, 0, out)
        self.assertIn("Design MindTrail", out)

        html_out = Path(self.tmp.name) / "roadmap.html"
        code, out = self._run("export", "T-01", "--format", "html", "-o", str(html_out))
        self.assertEqual(code, 0, out)
        self.assertTrue(html_out.exists())
        html_text = html_out.read_text(encoding="utf-8")
        self.assertIn("Dead end idea", html_text)
        self.assertIn("exportSvgBtn", html_text)
        self.assertIn("exportPngBtn", html_text)
        self.assertIn("searchDropdown", html_text)
        self.assertIn("centerOnNode", html_text)

        # CLI session current & --save-local
        old_cwd = os.getcwd()
        old_env = os.environ.pop("MINDTRAIL_SESSION", None)
        try:
            os.chdir(self.tmp.name)
            code, out = self._run(
                "session", "start", "T-01", "--agent", "cli-test", "--save-local", "--json"
            )
            self.assertEqual(code, 0, out)
            s_local = json.loads(out)
            self.assertTrue((Path(self.tmp.name) / SESSION_MARKER_FILENAME).exists())

            code, out = self._run("session", "current", "--task", "T-01", "--json")
            self.assertEqual(code, 0, out)
            cur = json.loads(out)
            self.assertEqual(cur["session"]["id"], s_local["id"])
            self.assertTrue(cur["source"].startswith("file:"))
        finally:
            os.chdir(old_cwd)
            if old_env is None:
                os.environ.pop("MINDTRAIL_SESSION", None)
            else:
                os.environ["MINDTRAIL_SESSION"] = old_env

        skill_out = Path(self.tmp.name) / "SKILL.md"
        code, out = self._run("skill", "-o", str(skill_out))
        self.assertEqual(code, 0, out)
        self.assertTrue(skill_out.exists())
        self.assertIn("name: mindtrail", skill_out.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
