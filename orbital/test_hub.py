#!/usr/bin/env python3
import os, sys, tempfile, threading, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from hub import Hub, HubError, STALL_AFTER

class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t

class FakeAdapter:
    def __init__(self): self.calls = []; self.fail = False
    def __call__(self, action, node, sid, text):
        self.calls.append((action, node, sid, text))
        if self.fail: raise RuntimeError("boom")
        return {"echo": action, "text": text}

class HubTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(); self.clock = Clock()
        self.adapter = FakeAdapter()
        self.hub = Hub(os.path.join(self.dir, "hub.db"), self.adapter, now=self.clock)

    def test_lease_epoch_monotonic_and_fencing(self):
        a = self.hub.lease("pi-laptop", "holder-a")
        self.assertEqual(a["lease_epoch"], 1)
        # same holder renew live: same epoch
        self.assertEqual(self.hub.lease("pi-laptop", "holder-a")["lease_epoch"], 1)
        # takeover fences old holder
        b = self.hub.lease("pi-laptop", "holder-b")
        self.assertEqual(b["lease_epoch"], 2)
        with self.assertRaises(HubError) as e:
            self.hub.heartbeat("pi-laptop", "holder-a", 1)
        self.assertEqual(e.exception.code, 409)
        with self.assertRaises(HubError) as e:
            self.hub.command("holder-a", "start", "pi-laptop", 1)
        self.assertEqual(e.exception.code, 409)
        self.assertEqual(self.adapter.calls, [])  # fenced before adapter

    def test_stalled_after_30s_fails_closed(self):
        self.hub.lease("pi-laptop", "h")
        self.clock.t += STALL_AFTER + 1
        self.assertEqual(self.hub.node_state("pi-laptop")["state"], "STALLED")
        with self.assertRaises(HubError) as e:
            self.hub.command("h", "send", "pi-laptop", 1, "s1", "hi")
        self.assertEqual(e.exception.code, 503)
        self.assertEqual(self.adapter.calls, [])
        # re-lease after stall bumps epoch
        self.assertEqual(self.hub.lease("pi-laptop", "h")["lease_epoch"], 2)

    def test_command_flow_and_audit(self):
        self.hub.lease("pi-laptop", "h")
        r = self.hub.command("h", "start", "pi-laptop", 1, "sess1")
        self.assertEqual(r["session_id"], "sess1")
        self.hub.command("h", "send", "pi-laptop", 1, "sess1", "hello")
        self.hub.command("h", "stop", "pi-laptop", 1, "sess1")
        self.hub.command("h", "resume", "pi-laptop", 1, "sess1")
        actions = [c[0] for c in self.adapter.calls]
        self.assertEqual(actions, ["start", "send", "stop", "resume"])
        audit = self.hub.audit_tail()
        self.assertTrue(all(a["ok"] for a in audit))
        self.assertGreaterEqual(len(audit), 5)

    def test_adapter_error_audited_not_faked(self):
        self.hub.lease("pi-laptop", "h"); self.adapter.fail = True
        with self.assertRaises(HubError) as e:
            self.hub.command("h", "start", "pi-laptop", 1, "s1")
        self.assertEqual(e.exception.code, 502)
        self.assertFalse(self.hub.audit_tail(1)[0]["ok"])

    def test_bad_inputs(self):
        with self.assertRaises(HubError): self.hub.lease("../etc", "h")
        self.hub.lease("pi-laptop", "h")
        with self.assertRaises(HubError):
            self.hub.command("h", "exec", "pi-laptop", 1)
        with self.assertRaises(HubError):
            self.hub.command("h", "send", "pi-laptop", 1, "s1", None)

    def test_late_heartbeat_cannot_revive_stalled_same_epoch(self):
        self.hub.lease("pi-laptop", "h")
        self.clock.t += STALL_AFTER + 1
        with self.assertRaises(HubError) as e:
            self.hub.heartbeat("pi-laptop", "h", 1)
        self.assertEqual(e.exception.code, 409)
        self.assertEqual(self.hub.node_state("pi-laptop")["state"], "STALLED")
        # re-lease is the only way back, and it bumps the epoch
        self.assertEqual(self.hub.lease("pi-laptop", "h")["lease_epoch"], 2)
        self.assertEqual(self.hub.heartbeat("pi-laptop", "h", 2)["state"], "live")

    def test_fenced_heartbeat_audit_persists(self):
        self.hub.lease("pi-laptop", "holder-a")
        self.hub.lease("pi-laptop", "holder-b")  # epoch 2
        with self.assertRaises(HubError):
            self.hub.heartbeat("pi-laptop", "holder-a", 1)
        rows = [a for a in self.hub.audit_tail()
                if a["action"] == "heartbeat" and not a["ok"]]
        self.assertEqual(len(rows), 1)  # not rolled back by the raise
        self.assertEqual(rows[0]["detail"], "fenced")

    def test_adapter_wait_does_not_block_lease_and_result_fenced(self):
        entered, release = threading.Event(), threading.Event()
        def slow(action, node, sid, text):
            entered.set(); release.wait(10); return {"echo": action}
        hub = Hub(os.path.join(self.dir, "slow.db"), slow, now=self.clock)
        hub.lease("pi-laptop", "holder-a")
        outcome = {}
        def run():
            try:
                outcome["r"] = hub.command("holder-a", "send", "pi-laptop", 1,
                                           "s1", "hi")
            except HubError as e:
                outcome["code"] = e.code
        t = threading.Thread(target=run); t.start()
        self.assertTrue(entered.wait(5))
        # lease takeover proceeds while the adapter is still waiting
        self.assertEqual(hub.lease("pi-laptop", "holder-b")["lease_epoch"], 2)
        release.set(); t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(outcome.get("code"), 409)  # fenced after adapter
        rows = [a for a in hub.audit_tail() if a["action"] == "send"]
        self.assertEqual(len(rows), 1); self.assertFalse(rows[0]["ok"])

    def test_wal_mode(self):
        mode = self.hub.db.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")

if __name__ == "__main__":
    unittest.main()
