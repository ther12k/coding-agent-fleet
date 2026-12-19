#!/usr/bin/env python3
import os, sys, tempfile, threading, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from hub import Hub, HubError, STALL_AFTER

class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t

class FakeAdapter:
    def __init__(self): self.calls = []; self.fail = False
    def __call__(self, action, node, sid, text, epoch=None):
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
        def slow(action, node, sid, text, epoch=None):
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
        try:
            self.assertTrue(entered.wait(5))
            # Takeover must complete BEFORE the adapter is released:
            # run it in a thread so a lock regression fails, not hangs.
            took = {}
            lt = threading.Thread(
                target=lambda: took.update(
                    hub.lease("pi-laptop", "holder-b")))
            lt.start(); lt.join(5)
            self.assertFalse(lt.is_alive(), "lease blocked by adapter wait")
            self.assertEqual(took.get("lease_epoch"), 2)
        finally:
            release.set()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(outcome.get("code"), 409)  # fenced after adapter
        rows = [a for a in hub.audit_tail() if a["action"] == "send"]
        self.assertEqual(len(rows), 1); self.assertFalse(rows[0]["ok"])

    def test_adapter_exception_after_takeover_is_fenced_not_502(self):
        entered, release = threading.Event(), threading.Event()
        def slow_fail(action, node, sid, text, epoch=None):
            entered.set(); release.wait(10); raise RuntimeError("timeout")
        hub = Hub(os.path.join(self.dir, "slowfail.db"), slow_fail,
                  now=self.clock)
        hub.lease("pi-laptop", "holder-a")
        outcome = {}
        def run():
            try:
                hub.command("holder-a", "send", "pi-laptop", 1, "s1", "hi")
            except HubError as e:
                outcome["code"] = e.code
        t = threading.Thread(target=run); t.start()
        try:
            self.assertTrue(entered.wait(5))
            self.assertEqual(hub.lease("pi-laptop", "holder-b")["lease_epoch"], 2)
        finally:
            release.set()
        t.join(5)
        self.assertEqual(outcome.get("code"), 409)

    def test_same_session_commands_serialized_in_order(self):
        entered, release = threading.Event(), threading.Event()
        def adapter(action, node, sid, text, epoch=None):
            if action == "send":
                entered.set(); release.wait(10)
            return {"echo": action}
        hub = Hub(os.path.join(self.dir, "order.db"), adapter, now=self.clock)
        hub.lease("pi-laptop", "h")
        hub.command("h", "start", "pi-laptop", 1, "s1")
        send_t = threading.Thread(
            target=lambda: hub.command("h", "send", "pi-laptop", 1, "s1", "x"))
        send_t.start()
        try:
            self.assertTrue(entered.wait(5))
            stop_done = threading.Event()
            stop_t = threading.Thread(target=lambda: (
                hub.command("h", "stop", "pi-laptop", 1, "s1"),
                stop_done.set()))
            stop_t.start()
            # stop must wait for the in-flight send on the same session
            self.assertFalse(stop_done.wait(0.5))
        finally:
            release.set()
        send_t.join(5); stop_t.join(5)
        row = hub.db.execute(
            "SELECT state FROM sessions WHERE session_id='s1'").fetchone()
        self.assertEqual(row[0], "closed")  # not overwritten back to idle

    def test_pi_adapter_executor_side_fence(self):
        import subprocess
        self.hub.lease("pi-laptop", "h")  # epoch 1 in hub.db
        env = dict(os.environ, ORBITAL_NODE="pi-laptop",
                   ORBITAL_HUB_DB=os.path.join(self.dir, "hub.db"),
                   ORBITAL_ACP_SESSION="/nonexistent/acp_session.py")
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "pi_adapter.py")
        stale = subprocess.run(
            [sys.executable, script, "stop", "s1", "", "99"],
            capture_output=True, text=True, env=env)
        self.assertEqual(stale.returncode, 9)  # fenced before ACP call
        self.assertIn("fenced", stale.stderr)
        missing = subprocess.run(
            [sys.executable, script, "stop", "s1"],
            capture_output=True, text=True, env=env)
        self.assertEqual(missing.returncode, 9)  # epoch is mandatory

    def test_wal_mode(self):
        mode = self.hub.db.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")

if __name__ == "__main__":
    unittest.main()
