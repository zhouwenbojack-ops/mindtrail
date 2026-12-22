"""Offline integration tests. All stores, sessions and examples are synthetic."""
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from unittest import TestCase

from mindtrail.bridge import handle
from mindtrail.models import EdgeRelation
from mindtrail.storage import MindTrailError, MindTrailStore


class BridgeTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = MindTrailStore(folder.name)
        self.task = handle(self.store, dict(op="create", title="Sample", goal="Verify"))["task"]
        self.a = "dsh:demo-a"

    def call(self, op, **kw):
        return handle(self.store, {"op": op, "external": self.a, "task": self.task, **kw})

    def test_atomic_binding_and_writes(self):
        with ThreadPoolExecutor(6) as pool:
            ids = list(pool.map(lambda _: self.call("bind")["session"], range(12)))
            self.assertEqual(len(set(ids)), 1)
            node = self.call("add", title="Shared")["node"]
            list(pool.map(lambda i: self.call("update", node=node, summary=str(i)), range(12)))
        self.assertEqual(set(self.store.get_node(node).summary.splitlines()), set(map(str, range(12))))
        self.assertEqual(self.call("list")["bindings"], {self.a: self.task})

    def test_isolation(self):
        self.assertEqual(self.call("context"), {})
        self.assertRaises(MindTrailError, self.call, "add", title="Not linked")
        self.call("bind")
        other = self.store.create_task("Other")
        foreign = self.store.add_node(other.id, "Private")
        peer = self.store.start_session(other.id, external_id="codex:demo-a")
        self.assertRaises(MindTrailError, self.call, "bind", task=other.id)
        self.assertRaises(MindTrailError, self.call, "focus", node=foreign.id)
        self.assertRaises(MindTrailError, self.call, "bind", external="dsh:b", parent=peer.id)
        self.assertRaises(MindTrailError, self.store.update_session, peer.id, external_id=self.a)
        self.assertNotIn("Private", self.call("context")["text"])

    def test_handoff_and_inheritance(self):
        sid = self.call("bind", agent="DSH")["session"]
        node = self.call("add", title="Option A", status="dead_end", summary="Too slow")["node"]
        self.call("handoff", summary="Try option B")
        child = self.call("inherit", external="dsh:b", source=self.a)["session"]
        self.assertEqual(self.store.get_session(child).parent_session_id, sid)
        self.assertEqual(self.store.get_session(child).focus_node_id, node)
        self.assertIn("Try option B", self.call("context", external="dsh:b")["text"])
        self.assertIn("Too slow", self.call("context", external="dsh:b")["text"])
        self.call("unbind", external="dsh:b")
        self.assertRaises(MindTrailError, self.call, "inherit", external="dsh:b", source=self.a)
        self.assertEqual(self.call("context", external="dsh:b"), {})
        self.assertEqual(len(self.call("panel")["sessions"]), 2)
        self.call("bind", external="dsh:b", parent=sid)
        self.call("status", status="archived")
        self.assertEqual(self.call("context"), {})
        self.assertRaises(MindTrailError, self.call, "add", title="Blocked")
        self.call("status", status="active")
        self.assertTrue(self.call("context")["text"])

    def test_cross_agent_graph_and_privacy(self):
        self.call("bind", title="PrivateTitle")
        peer = self.store.start_session(self.task, agent_name="CLI", external_id="codex:private")
        self.store.handoff_session(peer.id, "Run tests. https://example.org/demo user@example.org")
        root = self.call("add", title="Root")["node"]
        dep = self.store.add_node(self.task, "Other", session_id=peer.id)
        node = self.call("add", node=root, title="Both")["node"]
        self.store.link_nodes(node, dep.id, relation=EdgeRelation.depends_on)
        self.call("artifact", node=node, uri="src/example.py")
        self.call("focus", node=node)
        panel = self.call("panel")
        self.assertEqual(panel["edges"][0]["to_node"], dep.id)
        self.assertEqual(panel["artifacts"][0]["uri"], "src/example.py")
        self.assertNotIn("events", panel)
        text = self.call("context")["text"]
        self.assertIn("Run tests", text)
        self.assertIn("Root", text)
        self.assertIn("Other", text)
        for secret in ["example.org", "PrivateTitle", self.a, "codex:private", "src/example.py"]:
            self.assertNotIn(secret, text)
        for path in ("../bad", "~/file", "https://example.org", "a\\..\\b", "/tmp/demo"):
            self.assertRaises(MindTrailError, self.call, "artifact", node=node, uri=path)

    def test_conversational_enrollment(self):
        def create(_):
            return handle(self.store, dict(op="task", action="create", external=self.a, title="Fresh"))
        with ThreadPoolExecutor(4) as pool:
            sessions = list(pool.map(create, range(8)))
        self.assertEqual(len({result["session"] for result in sessions}), 1)
        self.assertEqual(len(self.store.list_tasks()), 2)
        self.assertRaises(MindTrailError, self.call, "task", action="bind")
        self.call("task", action="unbind")
        linked = self.call("task", action="bind", task="Sample")
        self.assertEqual(linked["task"], self.task)
        self.assertIn("Sample", linked["text"])
        self.store.create_task("Sample")
        self.assertRaises(MindTrailError, self.call, "task", action="bind", task="Sample")

    def test_revise_preserves_node_id_and_author_and_can_fix_artifacts(self):
        owner = self.call("bind")["session"]
        self.call("bind", external="dsh:reviewer")
        root = self.call("add", title="Top")["node"]
        child = self.call("add", node=root, title="Old", summary="wrong", files=["docs/a.md"])
        node = child["node"]
        self.call("revise", external="dsh:reviewer", node=node, title="New", kind="decision",
                  summary="Verified", status="done", parent="root")
        self.call("artifact", node=node, artifact=child["artifacts"][0], uri="docs/b.md")
        self.call("artifact", node=node, uri="docs/b.md")
        changed = self.store.get_node(node)
        self.assertEqual((changed.title, changed.summary, changed.session_id), ("New", "Verified", owner))
        self.assertIsNone(changed.parent_id)
        self.assertEqual(len(self.store.list_artifacts(node_id=node)), 1)
        self.assertIn("docs/b.md", self.call("context", node=node)["text"])
        self.assertNotIn("docs/a.md", self.call("context", node=node)["text"])
        self.assertRaises(MindTrailError, self.call, "artifact", node=root,
                          artifact=child["artifacts"][0], uri="other.md")

    def test_rollback_and_cycle_guard(self):
        self.call("bind")
        before = len(self.store.list_events())
        self.assertRaises(MindTrailError, self.call, "add", title="Invalid", files=["ok.py", "../bad"])
        self.assertEqual(self.store.list_nodes(self.task), [])
        self.assertEqual(len(self.store.list_events()), before)
        root = self.call("add", title="Root")["node"]
        child = self.call("add", node=root, title="Child")["node"]
        other = self.call("add", title="Other")["node"]
        self.store.link_nodes(other, child, relation=EdgeRelation.depends_on)
        for parent in [child, root, other]:
            self.assertRaises(MindTrailError, self.call, "revise", node=root, parent=parent)

    def test_delete_unbinds_all_sessions_and_refreshes_view(self):
        self.call("bind")
        self.call("bind", external="dsh:other")
        self.call("add", title="Example")
        self.assertNotIn('<button id="deleteTask"', self.call("viewer")["html"])
        first = self.call("viewer", allowDelete=True)
        self.assertIn('<button id="deleteTask"', first["html"])
        self.assertRaises(MindTrailError, self.call, "delete")
        self.assertRaises(MindTrailError, self.call, "delete", confirm="T-99")
        self.assertRaises(MindTrailError, self.call, "task", action="delete")
        self.assertEqual(self.call("delete", confirm=self.task), {"deleted": self.task})
        self.assertEqual(self.call("context"), {})
        self.assertEqual(self.call("list")["bindings"], {})
        self.assertEqual(self.call("sync", revision=first["revision"])["snapshots"], [])

    def test_native_view_and_live_data(self):
        self.call("bind")
        first = self.call("viewer")
        self.assertIn("const HOST_PANEL = true", first["html"])
        self.assertIn("taskSelect", first["html"])
        self.assertNotIn(self.a, first["html"])
        self.assertNotIn("snapshots", self.call("sync", revision=first["revision"]))
        self.call("add", title="Example", summary="## Report")
        updated = self.call("sync", revision=first["revision"])
        self.assertIn("<h2>Report</h2>", updated["snapshots"][0]["nodes"][0]["summary_html"])
        self.assertTrue(updated["snapshots"][0]["events"])

    def test_host_preview_scoped_to_originating_workspace(self):
        from pathlib import Path
        self.call("bind")
        result = self.call("add", title="Demo", files=["example.md", "outside.md"])
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "example.md").write_text("Hello", encoding="utf-8")
            (root / "outside.md").symlink_to(self.store.db_path)
            def preview(which):
                return self.call("preview", resolved=self.a, cwd=folder, artifact=result["artifacts"][which])
            self.assertEqual(preview(0)["content"], "Hello")
            self.assertFalse(preview(1)["ok"])

    def test_late_checkpoint_after_rebind_is_ignored(self):
        sid = self.call("bind")["session"]
        self.call("unbind")
        self.call("bind")
        self.call("checkpoint", session=sid, title="Stale")
        self.assertFalse(self.store.list_nodes(self.task))
