#!/usr/bin/env python3
"""Tests: auth, feed validation, stale heads, dedupe, CI semantics, rendering safety."""
import json, os, sys, tempfile, time, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["ORBITAL_HOOK_TOKEN"] = "hook-test"
os.environ["ORBITAL_OPERATOR_TOKEN"] = "op-test"
import orbital, collector

SHA = "a" * 40

def good_feed(**kw):
    d = {"collected_at": int(time.time()), "pr_total": 1,
         "projects": [{"name": "X", "status": "pending", "repo": "o/r", "pr": 1,
                       "sha": SHA, "url": "https://github.com/o/r/pull/1",
                       "note": "<script>alert(1)</script>"}],
         "gates": [], "transcript": ["hi"],
         "approval": {"repo": "o/r", "branch": "feat/x", "sha": SHA,
                      "additions": 3, "deletions": 1, "action": "MERGE-GATE"}}
    d.update(kw); return d

class FeedValidation(unittest.TestCase):
    def test_good(self):
        d = orbital.validate_feed(good_feed())
        self.assertEqual(d["approval"]["diff"], "+3 / -1")
        self.assertEqual(orbital.feed_state(d), "FRESH")
    def test_short_sha_rejected(self):
        f = good_feed(); f["approval"]["sha"] = "abc1234"
        self.assertIsNone(orbital.validate_feed(f))
    def test_bad_url_rejected(self):
        f = good_feed(); f["projects"][0]["url"] = "javascript:alert(1)"
        self.assertIsNone(orbital.validate_feed(f))
        f = good_feed(); f["projects"][0]["url"] = "https://evil.example/o/r/pull/1"
        self.assertIsNone(orbital.validate_feed(f))
    def test_stale_and_future(self):
        old = orbital.validate_feed(good_feed(collected_at=int(time.time()) - 3600))
        self.assertEqual(orbital.feed_state(old), "STALE")
        self.assertIsNone(orbital.validate_feed(good_feed(collected_at=int(time.time()) + 9999)))
        self.assertIsNone(orbital.validate_feed(good_feed(collected_at=None)))
    def test_oversize_and_bad_status(self):
        self.assertIsNone(orbital.validate_feed(good_feed(projects=[{"name": "x", "status": "passed"}] * 51)))
        f = good_feed(); f["projects"][0]["status"] = "green"
        self.assertIsNone(orbital.validate_feed(f))

class CiSemantics(unittest.TestCase):
    def pr(self, *states):
        return {"statusCheckRollup": [{"conclusion": s} for s in states]}
    def test_missing_not_pass(self):
        self.assertEqual(collector.ci_status({"statusCheckRollup": []})[0], "offline")
        self.assertEqual(collector.ci_status({})[0], "offline")
    def test_neutral_skipped_not_pass(self):
        self.assertEqual(collector.ci_status(self.pr("NEUTRAL", "SKIPPED"))[0], "pending")
    def test_success_passes_failure_fails(self):
        self.assertEqual(collector.ci_status(self.pr("SUCCESS", "SKIPPED"))[0], "passed")
        self.assertEqual(collector.ci_status(self.pr("SUCCESS", "FAILURE"))[0], "failed")
        self.assertEqual(collector.ci_status(self.pr("SUCCESS", "IN_PROGRESS"))[0], "running")

class HttpAuthDecision(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        orbital.FEED = os.path.join(cls.tmp, "feed.json")
        orbital.DECISIONS = os.path.join(cls.tmp, "decisions.json")
        from http.server import ThreadingHTTPServer
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), orbital.H)
        cls.port = cls.srv.server_address[1]
        import threading; threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
    def req(self, method, path, body=None, headers=None):
        import urllib.request, urllib.error
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")
    def test_auth_and_decision_flow(self):
        self.assertEqual(self.req("GET", "/api/feed")[0], 401)
        self.assertEqual(self.req("GET", "/api/status")[0], 401)
        self.assertEqual(self.req("POST", "/api/decision", {"decision": "approve"})[0], 401)
        self.assertEqual(self.req("POST", "/hook", good_feed())[0], 401)
        self.assertEqual(self.req("POST", "/hook", {"bogus": 1},
                                  {"Authorization": "Bearer hook-test"})[0], 400)
        code, _ = self.req("POST", "/hook", good_feed(), {"Authorization": "Bearer hook-test"})
        self.assertEqual(code, 200)
        op = {"X-Orbital-Operator": "op-test"}
        self.assertEqual(self.req("GET", "/api/feed", headers=op)[0], 200)
        dec = {"decision": "approve", "repo": "o/r", "branch": "feat/x", "sha": SHA,
               "action": "MERGE-GATE", "additions": 3, "deletions": 1}
        stale = dict(dec, sha="b" * 40)
        self.assertEqual(self.req("POST", "/api/decision", stale, op)[0], 409)
        code, body = self.req("POST", "/api/decision", dec, op)
        self.assertEqual((code, body["executed"]), (200, False))
        code, body2 = self.req("POST", "/api/decision", dec, op)
        self.assertTrue(body2.get("deduped")); self.assertEqual(body["id"], body2["id"])
        saved = json.load(open(orbital.DECISIONS))
        self.assertEqual(len(saved), 1); self.assertEqual(saved[0]["operator"], "operator")
    def test_stale_feed_decision_rejected(self):
        self.req("POST", "/hook", good_feed(collected_at=int(time.time()) - 3600),
                 {"Authorization": "Bearer hook-test"})
        op = {"X-Orbital-Operator": "op-test"}
        dec = {"decision": "reject", "repo": "o/r", "branch": "feat/x", "sha": SHA,
               "action": "MERGE-GATE", "additions": 3, "deletions": 1}
        self.assertEqual(self.req("POST", "/api/decision", dec, op)[0], 409)
    def test_rendering_safety_hooks_present(self):
        html = orbital.HTML
        self.assertIn("textContent", html)          # safe text insertion fleet/containers
        self.assertIn("refreshErr", html)           # visible failed-refresh
        self.assertIn("Escape", html)               # drawer keyboard close
        self.assertIn("aria-expanded", html)
        self.assertNotIn("innerHTML=[['Load'", html)
        # P2b: pending/receipt keyed per approval identity, not page-wide
        self.assertIn("approvalKey", html); self.assertIn("decisions[k]", html)
        self.assertNotIn("decided=true", html)
        # P3: missing vs invalid feed labelled distinctly in UI
        self.assertIn("MISSING", html); self.assertIn("INVALID", html)

class Dot85Regression(HttpAuthDecision):
    def setUp(self):
        for f in (orbital.FEED, orbital.DECISIONS):
            try: os.remove(f)
            except Exception: pass
        self.op = {"X-Orbital-Operator": "op-test"}
        self.hook = {"Authorization": "Bearer hook-test"}
        self.dec = {"decision": "approve", "repo": "o/r", "branch": "feat/x",
                    "sha": SHA, "action": "MERGE-GATE", "additions": 3, "deletions": 1}
    def test_conflicting_outcome_rejected_same_outcome_deduped(self):
        self.assertEqual(self.req("POST", "/hook", good_feed(), self.hook)[0], 200)
        self.assertEqual(self.req("POST", "/api/decision", self.dec, self.op)[0], 200)
        conflict = dict(self.dec, decision="reject")
        self.assertEqual(self.req("POST", "/api/decision", conflict, self.op)[0], 409)
        code, body = self.req("POST", "/api/decision", self.dec, self.op)
        self.assertEqual(code, 200); self.assertTrue(body.get("deduped"))
        self.assertEqual(len(json.load(open(orbital.DECISIONS))), 1)
    def test_refresh_during_decision_revalidates_under_lock(self):
        # Deterministic race: decision blocks on LOCK while feed refreshes
        # to a new head; after release it must revalidate and 409, never
        # persist the stale approval.
        import threading
        self.assertEqual(self.req("POST", "/hook", good_feed(), self.hook)[0], 200)
        result = {}
        orbital.LOCK.acquire()
        try:
            t = threading.Thread(target=lambda: result.update(
                code=self.req("POST", "/api/decision", self.dec, self.op)[0]))
            t.start(); time.sleep(0.3)
            new = good_feed(); new["approval"] = dict(new["approval"], sha="b" * 40)
            orbital.atomic_write(orbital.FEED, orbital.validate_feed(new))
        finally:
            orbital.LOCK.release()
        t.join(5)
        self.assertEqual(result.get("code"), 409)
        self.assertFalse(os.path.exists(orbital.DECISIONS))
    def test_unauth_rejected_before_body_read(self):
        # Unauth request with declared huge/slow body gets 401 immediately,
        # without the server consuming the body.
        import socket
        for path, hdr in (("/hook", ""), ("/api/decision", "")):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sk:
                sk.settimeout(5)
                sk.sendall(f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Length: 60000\r\n\r\n".encode())
                resp = sk.recv(4096).decode(errors="replace")
                self.assertIn("401", resp.splitlines()[0], path)
    def test_feed_missing_vs_invalid(self):
        code, body = self.req("GET", "/api/feed", headers=self.op)
        self.assertEqual((code, body["source"], body["state"]), (200, "MISSING", "OFFLINE"))
        with open(orbital.FEED, "w") as f: f.write("{corrupt")
        code, body = self.req("GET", "/api/feed", headers=self.op)
        self.assertEqual((code, body["source"], body["state"]), (200, "INVALID", "OFFLINE"))
        self.assertEqual(body["projects"], [])
    def test_ci_observed_label(self):
        st, note = collector.ci_status({"statusCheckRollup": [{"conclusion": "SUCCESS"}]})
        self.assertEqual(st, "passed")
        self.assertIn("observed checks", note); self.assertIn("belum terverifikasi", note)

if __name__ == "__main__":
    unittest.main(verbosity=2)
