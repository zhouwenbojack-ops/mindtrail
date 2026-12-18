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
