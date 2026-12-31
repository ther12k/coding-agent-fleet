"""Machine identity is display metadata, never a new action or auth path."""
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import collector
import orbital


class MachineIdentityTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        self.env = {}
        stack.enter_context(patch.object(orbital, "_env", lambda k: self.env.get(k, "")))
        stack.enter_context(patch.multiple(
            orbital, FEED=os.path.join(tmp, "feed.json"), DECISIONS=os.path.join(tmp, "decisions.json"),
            ACP=os.path.join(tmp, "acp.json"), ACP_ACTIONS=os.path.join(tmp, "acp_actions.json"),
            OPERATOR_TOKEN="fixture-op", HOOK_TOKEN="fixture-hook",
            EXECUTOR_ON=False, EXECUTOR_STATE="OFF"))
        self.now = int(time.time())
        self.sha = "a" * 40
        self.dec = {"decision": "approve", "repo": "a/b", "pr": 17,
                    "branch": "feat/x", "sha": self.sha, "action": "MERGE-GATE",
                    "additions": 3, "deletions": 1}
        self.op = {"X-Orbital-Operator": "fixture-op"}
        self.hook = {"Authorization": "Bearer fixture-hook"}
        self.srv = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), orbital.H))
        t = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": .02})
        t.start()
        stack.callback(t.join)
        stack.callback(self.srv.shutdown)

    def request(self, path, body=None, headers=None):
        addr, port = self.srv.server_address
        req = Request(f"http://{addr}:{port}{path}",
                      data=json.dumps(body).encode() if body is not None else None,
                      headers={"Content-Type": "application/json", **(headers or {})})
        try:
            response = urlopen(req, timeout=3)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    def publish(self, *, acp=None, expected=200, **extra):
        ap = {k: v for k, v in self.dec.items() if k != "decision"}
        d = {"collected_at": self.now, "projects": [], "gates": [],
             "approval": {**ap, **extra}}
        if acp is not None:
            d["acp"] = acp
        self.assertEqual(self.request("/hook", d, self.hook)[0], expected)

    def test_bound_decision_and_reload_use_recorded_identity_not_current_registry(self):
        self.publish(node_id="laptop", machine_path={"work": "forged hook label"})
        self.assertEqual(self.request("/api/feed")[0], 401)
        _, feed = self.request("/api/feed", headers=self.op)
        path = feed["approval"]["machine_path"]
        self.assertEqual(path, {
            "client": {"kind": "operator-client"},
            "service": {"state": "registered", "node_id": "oracle",
                        "label": "Oracle", "machine": "ther12k"},
            "work": {"state": "registered", "node_id": "laptop",
                     "label": "Laptop", "machine": "kiranitrore"},
        })
        self.assertEqual(self.request("/api/decision", self.dec)[0], 401)
        self.assertEqual(self.request("/api/decision", self.dec, self.op)[0], 409)
        wrong = dict(self.dec, node_id="oracle")
        self.assertEqual(self.request("/api/decision", wrong, self.op)[0], 409)
        right = dict(self.dec, node_id="laptop", machine_path={"work": "forged"})
        status, receipt = self.request("/api/decision", right, self.op)
        self.assertEqual(status, 200)
        self.assertFalse(receipt["executed"])
        self.assertEqual(receipt["machine_path"], path)

        nodes = [dict(n, machine="new-laptop") if n["node_id"] == "laptop"
                 else n for n in orbital.DEFAULT_NODES]
        self.env.update(ORBITAL_NODES=json.dumps(nodes), ORBITAL_SERVICE_NODE_ID="muse-vm")
        _, shared_feed = self.request("/api/feed", headers=self.op)
        ap = shared_feed["approval"]
        self.assertEqual(ap["machine_path"]["work"]["machine"], "new-laptop")
        self.assertEqual(ap["machine_path"]["service"]["node_id"], "muse-vm")
        self.assertEqual(ap["receipt"], receipt)
        self.assertEqual(self.request("/api/decision", right, self.op),
                         (200, {**receipt, "deduped": True}))
        self.assertEqual(self.request("/api/decision", dict(right, decision="reject"), self.op)[0], 409)

        self.publish(sha="b" * 40)
        _, next_feed = self.request("/api/feed", headers=self.op)
        self.assertNotIn("receipt", next_feed["approval"])
        self.assertEqual(next_feed["approval"]["machine_path"]["work"]["state"], "unbound")
        self.assertEqual(self.request("/healthz"), (200, {"ok": True, "executor": "OFF"}))

    def test_legacy_decision_is_not_attributed_to_a_later_binding(self):
        self.publish()
        self.assertEqual(self.request("/api/decision", self.dec, self.op)[0], 200)
        records = orbital._decision_records()
        del records[0]["machine_path"], records[0]["node_id"]
        orbital.atomic_write(orbital.DECISIONS, records)
        self.publish(node_id="laptop")
        _, feed = self.request("/api/feed", headers=self.op)
        receipt = feed["approval"]["receipt"]
        self.assertEqual(receipt["machine_path"]["work"]["state"], "not_recorded")
        self.assertEqual(receipt["machine_path"]["service"]["state"], "not_recorded")
        code, replay = self.request("/api/decision", dict(self.dec, node_id="laptop"), self.op)
        self.assertEqual((code, replay), (200, {**receipt, "deduped": True}))
        self.assertEqual(len(orbital._decision_records()), 1)
        self.publish(node_id={"node": "laptop"}, expected=400)

    def test_unreadable_decision_store_does_not_overwrite_receipts(self):
        self.publish()
        orbital.atomic_write(orbital.DECISIONS, {"bad": "shape"})
        _, feed = self.request("/api/feed", headers=self.op)
        self.assertTrue(feed["approval"]["receipt_unavailable"])
        self.assertEqual(self.request("/api/decision", self.dec, self.op)[0], 500)
        with open(orbital.DECISIONS) as f:
            self.assertEqual(json.load(f), {"bad": "shape"})

    def test_session_permissions_and_acp_receipts_keep_separate_binding(self):
        permission = {"request_id": "r1", "tool": "tool", "summary": "Review",
                      "action_hash": "a" * 64, "expires_at": self.now + 100}
        base = {"label": "Work session", "adapter": "pi", "state": "running",
                "capabilities": {"permission": True}, "pending_permissions": [permission]}
        sessions = [dict(base, id="active", node_id="laptop", machine_path={"forged": True}),
                    dict(base, id="missing", node_id="not-in-registry"), dict(base, id="old")]
        self.publish(acp={"collected_at": self.now, "sessions": sessions})
        self.assertEqual(self.request("/api/acp")[0], 401)
        _, projection = self.request("/api/acp", headers=self.op)
        first, missing, old = projection["sessions"]
        path = first["machine_path"]
        self.assertEqual(path["work"]["node_id"], "laptop")
        self.assertEqual(first["pending_permissions"][0]["machine_path"], path)
        self.assertEqual(missing["machine_path"]["work"],
                         {"state": "unregistered", "node_id": "not-in-registry",
                          "label": None, "machine": None})
        self.assertEqual(old["machine_path"]["work"]["state"], "unbound")
        self.assertFalse(projection["backend_configured"])
        action = {"session_id": "active", "node_id": "laptop", "action": "approve",
                  **{k: permission[k] for k in ("request_id", "action_hash", "expires_at")}}
        self.assertEqual(self.request("/api/acp/action", action, self.op)[0], 503)
        self.assertIsNone(orbital.validate_acp_action(dict(action, node_id="oracle"), projection)[0])
        clean, error = orbital.validate_acp_action(action, projection)
        self.assertIsNone(error)

        posted = []

        def fake_post(payload):
            posted.append(payload)
            return 503, {}

        code, unknown = orbital.acp_dispatch(clean, "unknown-1", fake_post)
        self.assertEqual(code, 202)
        self.assertEqual([p["node_id"] for p in posted], ["laptop"])
        self.assertNotIn("machine_path", posted[0])
        self.assertEqual(unknown["machine_path"], path)
        self.env["ORBITAL_NODES"] = "not a registry"
        os.unlink(orbital.ACP)
        _, absent_projection = self.request("/api/acp", headers=self.op)
        self.assertEqual(absent_projection["sessions"], [])
        self.assertEqual(absent_projection["operations"][0]["machine_path"], path)
        code, terminal = orbital.acp_status_only("unknown-1", lambda _: "confirmed")
        self.assertEqual((code, terminal["session_id"], terminal["node_id"]),
                         (200, "active", "laptop"))
        self.assertEqual(terminal["machine_path"], path)

    def test_collector_work_mapping_is_exact_head_only(self):
        key = f"a/b#17@{self.sha}"
        with patch.dict(os.environ, ORBITAL_PR_WORK_NODES=json.dumps({key: "laptop"})):
            self.assertEqual(collector.pr_work_node(key), "laptop")
            self.assertIsNone(collector.pr_work_node("a/b#17@" + "b" * 40))
            self.assertIsNone(collector.pr_work_node(f"a/b#18@{self.sha}"))
        for malformed in ("[1]", "{", json.dumps({key: "Bad Node"})):
            with patch.dict(os.environ, ORBITAL_PR_WORK_NODES=malformed):
                self.assertIsNone(collector.pr_work_node(key))
