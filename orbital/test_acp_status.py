import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, build_opener

# The existing HTTP suite configures auth before importing orbital.
from test_orbital import collector, good_acp, good_feed, good_mailbox, good_queue, orbital

NOW = 1_800_000_000


def vm_status(**overrides):
    return {
        "name": "sol-test", "agent": "pi", "role": "sol", "schema_version": 1,
        "lifecycle": "busy", "error_class": "none", "controllable": True,
        "last_activity_at": NOW - 601, "silence_seconds": 601,
        "silence_state": "hang", "turn_started_at": NOW - 605, "turn_elapsed_seconds": 605,
        "lane": {"role": "sol", "model": "ccs/gpt-6.2-sol", "thought": "high",
                 "verified": True, "instance": "private-instance"},
        "last_usage": {"fresh_this_turn": True, "after": {
            "used": 250000, "size": 400000, "observed_ts": NOW - 700, "session_id": "private-session",
        }},
        "cwd": "/private/repo", "last_error": "private-message",
        "pending_permissions": [{"decision_tokens": {"approve": "private-token"}}],
        **overrides,
    }


def envelope(status=None):
    return {"schema_version": 1, "collected_at": NOW, "sessions": [{
        "id": "sol-test", "label": "Sol test", "adapter": "pi",
        "vm_status": vm_status() if status is None else status,
        "state": "idle", "capabilities": dict.fromkeys(orbital.ACP_CAPS, True),
        "pending_permissions": ["private-token"], "transcript": ["private-prompt"],
    }]}


class AcpStatusContract(unittest.TestCase):
    def test_allowlist_and_no_control_even_with_backend_configured(self):
        with patch.object(orbital, "_acp_configured", return_value=True):
            view = orbital.validate_acp(envelope(), now=NOW)
        self.assertEqual(view["schema_version"], 1)
        self.assertTrue(view["backend_configured"])
        row, = view["sessions"]
        self.assertEqual(row["state"], "running")
        self.assertEqual(row["vm_status"]["lane"], {
            "role": "sol", "model": "ccs/gpt-6.2-sol", "thought": "high", "verified": True,
        })
        self.assertNotIn("private", json.dumps(view))
        self.assertEqual(row["transcript"], [])
        self.assertEqual(row["pending_permissions"], [])
        self.assertFalse(any(row["capabilities"].values()))
        for action in ("steer", "interrupt", "cancel", "approve", "deny"):
            with self.subTest(action=action):
                self.assertEqual(orbital.validate_acp_action({
                    "action": action, "session_id": "sol-test", "text": "x",
                }, view, now=NOW), (None, "capability not supported by adapter"))
        with patch.object(orbital, "_acp_configured", return_value=True):
            self.assertEqual(orbital.validate_acp(view, now=NOW), view)

    def test_schema_rejects_unsupported_versions_and_types(self):
        for value in (None, True, 1.0, "1", 2, {}):
            with self.subTest(value=value):
                self.assertIsNone(orbital.validate_acp(dict(envelope(), schema_version=value), now=NOW))
                self.assertIsNone(orbital.validate_acp(envelope(vm_status(schema_version=value)), now=NOW))

    def test_nested_vm_status_never_downgrades_to_legacy(self):
        payload = good_acp(collected_at=NOW)
        row = payload["sessions"][0]
        row.update(id="sol-test", label="Sol test", adapter="pi")
        self.assertTrue(orbital.validate_acp(payload, now=NOW)["sessions"][0]["capabilities"]["cancel"])
        row["vm_status"] = vm_status()
        self.assertIsNone(orbital.validate_acp(payload, now=NOW))

    def test_flattened_version_markers_never_downgrade_to_legacy(self):
        payload = good_acp(collected_at=NOW)
        self.assertTrue(orbital.validate_acp(payload, now=NOW)["sessions"][0]["capabilities"]["cancel"])
        for value in (1, 2, None):
            with self.subTest(value=value):
                payload["sessions"][0]["schema_version"] = value
                self.assertIsNone(orbital.validate_acp(payload, now=NOW))

    def test_busy_boundaries_and_invalid_clock_values(self):
        for seconds, severity in ((0, "ok"), (119.99, "ok"), (120, "warn"), (599.99, "warn"), (600, "hang")):
            with self.subTest(seconds=seconds):
                payload = envelope(vm_status(silence_seconds=seconds, silence_state=severity))
                self.assertEqual(orbital.validate_acp(payload, now=NOW)["sessions"][0]["vm_status"]["silence_state"], severity)
        for overrides in ({"silence_seconds": True}, {"silence_seconds": float("nan")},
                          {"silence_seconds": float("inf")}, {"silence_seconds": -1},
                          {"silence_seconds": 606}, {"silence_state": "warn"},
                          {"turn_started_at": None}, {"lifecycle": []}, {"error_class": "private-error"}):
            with self.subTest(overrides=overrides):
                self.assertIsNone(orbital.validate_acp(envelope(vm_status(**overrides)), now=NOW))

    def test_silence_is_sampled_not_a_timeout_or_extrapolation(self):
        payload = envelope(vm_status(silence_seconds=119, silence_state="ok"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "acp.json")
            path.write_text(json.dumps(payload))
            with patch.object(orbital, "ACP", path), patch.object(orbital, "acp_operations", return_value=[]):
                fresh, stale = (orbital.acp_projection(now=NOW + delta) for delta in (1, 3600))
                self.assertEqual((fresh["state"], stale["state"]), ("FRESH", "STALE"))
                for view in (fresh, stale):
                    self.assertEqual(view["as_of"], NOW)
                    status = view["sessions"][0]["vm_status"]
                    self.assertEqual((status["silence_seconds"], status["silence_state"]), (119, "ok"))
                self.assertEqual(json.loads(path.read_text()), payload)

    def test_nonbusy_or_checkpoint_never_claims_a_live_hang_or_verified_lane(self):
        for status in (vm_status(controllable=False), vm_status(lifecycle="stale", error_class="adapter_error",
                       turn_started_at=None, turn_elapsed_seconds=None, silence_state="ok")):
            clean = orbital.validate_acp(envelope(status), now=NOW)["sessions"][0]["vm_status"]
            self.assertEqual(clean["silence_state"], "ok")
            self.assertIsNone(clean["silence_seconds"])
            self.assertFalse(clean["lane"]["verified"])
            self.assertEqual(clean["error_class"], status["error_class"])
        idle = vm_status(lifecycle="idle", turn_started_at=None, turn_elapsed_seconds=None, silence_state="ok")
        self.assertEqual(orbital.validate_acp(envelope(idle), now=NOW)["sessions"][0]["vm_status"]["silence_state"], "ok")

    def test_wrong_effort_and_unknown_occupancy_do_not_become_verified(self):
        status = vm_status()
        status["lane"]["thought"] = "max"
        status["last_usage"]["fresh_this_turn"] = False
        clean = orbital.validate_acp(envelope(status), now=NOW)["sessions"][0]["vm_status"]
        self.assertEqual(clean["lane"], {"role": "sol", "model": None, "thought": None, "verified": False})
        self.assertIsNone(clean["last_usage"])


@contextmanager
def hook_server():
    with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), orbital.H) as srv, \
         patch.multiple(orbital, **{k: os.path.join(tmp, k) for k in ("FEED", "QUEUE", "MAILBOX", "ACP", "ACP_ACTIONS")}):
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        client = build_opener()

        def req(path, data=None, **headers):
            url = f"http://127.0.0.1:{srv.server_address[1]}{path}"
            if data is not None and not isinstance(data, bytes):
                data = json.dumps(data).encode()
            try:
                with client.open(Request(url, data, headers), timeout=3) as response:
                    return response.status, json.load(response)
            except HTTPError as error:
                with error:
                    return error.code, json.load(error)

        try:
            yield req
        finally:
            srv.shutdown()
            thread.join(timeout=3)


class AcpStatusHttp(unittest.TestCase):
    hook = {"Authorization": "Bearer hook-test"}
    op = {"X-Orbital-Operator": "op-test"}
    send = {**op, "X-Orbital-Acp-Send": "send-test"}
    cancel = {"action": "cancel", "session_id": "sol-test", "operation_id": "cancel-v1-test"}

    @patch.dict(os.environ, {"ORBITAL_ACP_BACKEND_URL": "http://127.0.0.1:1/action",
                            "ORBITAL_ACP_SEND_TOKEN": "send-test", "ORBITAL_ACP_TOKEN": "backend-test"})
    def test_hook_roundtrip_and_no_new_dispatch(self):
        with hook_server() as req:
            self.assertEqual(req("/api/acp")[0], 401)
            payload = dict(envelope(), collected_at=int(time.time()))
            code, receipt = req("/hook", good_feed(acp=payload), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            path = Path(orbital.ACP)
            clean = json.loads(path.read_text())
            self.assertNotIn("private", json.dumps(clean))
            code, view = req("/api/acp", **self.op)
            self.assertEqual((code, view["schema_version"], view["state"]), (200, 1, "FRESH"))
            with patch("urllib.request.build_opener") as opener:
                code, result = req("/api/acp/action", self.cancel, **self.send)
                self.assertEqual((code, result["error"]), (503, "executor OFF: monitor-only"))
                opener.return_value.open.assert_not_called()
            self.assertFalse(Path(orbital.ACP_ACTIONS).exists())
            _, rejected = req("/hook", good_feed(acp=dict(payload, schema_version=2)), **self.hook)
            self.assertEqual(rejected["ignored"], ["acp"])
            self.assertEqual(json.loads(path.read_text()), clean)

    @patch.dict(os.environ, {"ORBITAL_ACP_BACKEND_URL": "http://127.0.0.1:1/action",
                            "ORBITAL_ACP_SEND_TOKEN": "send-test", "ORBITAL_ACP_TOKEN": "backend-test"})
    def test_out_of_order_acp_cannot_replace_v1_or_restore_cancel(self):
        captured = int(time.time()) - 60
        legacy = good_acp(collected_at=captured - 60)
        legacy["sessions"][0].update(id=self.cancel["session_id"], label="Sol test", adapter="pi")
        with hook_server() as req:
            code, receipt = req("/hook", good_feed(acp=dict(envelope(), collected_at=captured)), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            path = Path(orbital.ACP)
            previous = path.read_bytes()
            for delayed in (legacy, dict(legacy, collected_at=captured),
                            dict(envelope(), collected_at=captured - 1),
                            dict(envelope(), collected_at=captured)):
                with self.subTest(version=delayed.get("schema_version"), captured=delayed["collected_at"]):
                    self.assertLess(int(time.time()) - delayed["collected_at"], orbital.FEED_MAX_AGE)
                    code, receipt = req("/hook", good_feed(acp=delayed, pr_total=2), **self.hook)
                    self.assertEqual((code, receipt["feed"]), (200, True))
                    with patch.object(orbital, "acp_dispatch", return_value=(200, {})) as dispatch:
                        code, result = req("/api/acp/action", self.cancel, **self.send)
                        dispatch.assert_not_called()
                        self.assertEqual((code, result["error"]), (503, "executor OFF: monitor-only"))
                    self.assertEqual((receipt["acp"], receipt["ignored"]), (False, ["acp"]))
                    self.assertEqual(path.read_bytes(), previous)
            self.assertEqual(req("/api/feed", **self.op)[1]["pr_total"], 2)
            newer = dict(legacy, collected_at=captured + 1)
            code, receipt = req("/hook", good_feed(acp=newer), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            view = req("/api/acp", **self.op)[1]
            self.assertNotIn("schema_version", view)
            self.assertEqual(view["as_of"], captured + 1)
            self.assertTrue(view["sessions"][0]["capabilities"]["cancel"])

    def test_crossed_batch_rows_cannot_revert_newer_session(self):
        # Dot/Sol P2 regression: batch A reads sol at base, astra at
        # base+30 (busy) and posts first. Delayed batch B reads sol at
        # base+10, astra at base+20 (idle) and posts second. B's sol row
        # is newer and lands; its astra row is older and must not revert
        # astra from busy to idle while the envelope stays fresh.
        base = int(time.time()) - 120
        def batch(sol_obs, astra_obs, astra_lifecycle):
            return {"schema_version": 1, "collected_at": min(sol_obs, astra_obs),
                    "sessions": [
                        {"id": "sol-test", "label": "sol-test", "adapter": "pi",
                         "observed_at": sol_obs, "vm_status": vm_status()},
                        {"id": "astra-test", "label": "astra-test", "adapter": "pi",
                         "observed_at": astra_obs,
                         "vm_status": vm_status(
                             name="astra-test", lifecycle=astra_lifecycle,
                             **({} if astra_lifecycle == "busy" else {
                                 "turn_started_at": None,
                                 "turn_elapsed_seconds": None,
                                 "silence_seconds": 0, "silence_state": "ok"}))}]}
        with hook_server() as req:
            code, receipt = req("/hook", good_feed(acp=batch(base, base + 30, "busy")),
                                **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            code, receipt = req("/hook", good_feed(acp=batch(base + 10, base + 20, "idle")),
                                **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            view = req("/api/acp", **self.op)[1]
            rows = {row["id"]: row for row in view["sessions"]}
            self.assertEqual(rows["sol-test"]["observed_at"], base + 10)
            self.assertEqual(rows["astra-test"]["observed_at"], base + 30)
            self.assertEqual(rows["astra-test"]["vm_status"]["lifecycle"], "busy")
            self.assertEqual(view["as_of"], base + 10)
            # A fully older replay accepts no row and is ignored whole.
            code, receipt = req("/hook", good_feed(acp=batch(base + 5, base + 25, "idle")),
                                **self.hook)
            self.assertEqual((receipt["acp"], receipt["ignored"]), (False, ["acp"]))
            view = req("/api/acp", **self.op)[1]
            rows = {row["id"]: row for row in view["sessions"]}
            self.assertEqual(rows["astra-test"]["vm_status"]["lifecycle"], "busy")

    def test_partial_legacy_upgrade_and_delayed_legacy_cannot_revert(self):
        base = int(time.time()) - 120
        legacy = good_acp(collected_at=base)
        with hook_server() as req:
            code, receipt = req("/hook", good_feed(acp=legacy), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            # v1 batch with only a different session: legacy row must not
            # be retained under the v1 envelope (would read INVALID).
            v1 = {"schema_version": 1, "collected_at": base + 30, "sessions": [
                {"id": "astra-test", "label": "astra-test", "adapter": "pi",
                 "observed_at": base + 30, "vm_status": vm_status(name="astra-test")}]}
            code, receipt = req("/hook", good_feed(acp=v1), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            view = req("/api/acp", **self.op)[1]
            self.assertEqual([row["id"] for row in view["sessions"]], ["astra-test"])
            self.assertNotEqual(view["state"], "INVALID")
            # Delayed legacy newer than the envelope minimum but older
            # than the stored astra row cannot revert it or restore caps.
            delayed = good_acp(collected_at=base + 20)
            delayed["sessions"][0].update(id="astra-test", label="astra-test",
                                          adapter="pi", state="idle")
            code, receipt = req("/hook", good_feed(acp=delayed), **self.hook)
            self.assertEqual((receipt["acp"], receipt["ignored"]), (False, ["acp"]))
            view = req("/api/acp", **self.op)[1]
            row = view["sessions"][0]
            self.assertEqual(row["vm_status"]["lifecycle"], "busy")
            self.assertFalse(row["capabilities"]["cancel"])

    def test_retired_sessions_pruned_by_window_and_cap(self):
        base = int(time.time()) - 7200
        def batch(ids, obs):
            return {"schema_version": 1, "collected_at": obs, "sessions": [
                {"id": name, "label": name, "adapter": "pi", "observed_at": obs,
                 "vm_status": vm_status(name=name)} for name in ids]}
        with hook_server() as req:
            # 51 distinct IDs across batches: merged snapshot stays
            # within the 50-row schema and readable.
            for start in range(0, 51, 10):
                ids = [f"s{i}" for i in range(start, min(start + 10, 51))]
                code, receipt = req("/hook", good_feed(
                    acp=batch(ids, base + start)), **self.hook)
                self.assertEqual((code, receipt["acp"]), (200, True))
            view = req("/api/acp", **self.op)[1]
            self.assertNotEqual(view["state"], "INVALID")
            self.assertLessEqual(len(view["sessions"]), 50)
            # A fresh batch far beyond the freshness window prunes every
            # retired row instead of pinning collected_at to them.
            fresh = int(time.time())
            code, receipt = req("/hook", good_feed(
                acp=batch(["sol-test"], fresh)), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            view = req("/api/acp", **self.op)[1]
            self.assertEqual([row["id"] for row in view["sessions"]], ["sol-test"])
            self.assertEqual(view["as_of"], fresh)

    def test_stale_v1_matching_legacy_row_never_emits_legacy(self):
        base = int(time.time()) - 120
        legacy = good_acp(collected_at=base + 20)
        legacy["sessions"][0].update(id="sol-test", label="sol-test", adapter="pi")
        with hook_server() as req:
            code, receipt = req("/hook", good_feed(acp=legacy), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            # Older v1 sol row + newer v1 astra row: readable B-only v1,
            # no legacy sol row or capabilities under the v1 envelope.
            v1 = {"schema_version": 1, "collected_at": base + 10, "sessions": [
                {"id": "sol-test", "label": "sol-test", "adapter": "pi",
                 "observed_at": base + 10, "vm_status": vm_status()},
                {"id": "astra-test", "label": "astra-test", "adapter": "pi",
                 "observed_at": base + 30, "vm_status": vm_status(name="astra-test")}]}
            code, receipt = req("/hook", good_feed(acp=v1), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            view = req("/api/acp", **self.op)[1]
            self.assertEqual([row["id"] for row in view["sessions"]], ["astra-test"])
            self.assertNotEqual(view["state"], "INVALID")
            # The dropped legacy observation still orders sol: replaying
            # the same stale v1 sol row alone accepts nothing.
            replay = {"schema_version": 1, "collected_at": base + 10, "sessions": [
                {"id": "sol-test", "label": "sol-test", "adapter": "pi",
                 "observed_at": base + 10, "vm_status": vm_status()}]}
            code, receipt = req("/hook", good_feed(acp=replay), **self.hook)
            self.assertEqual((receipt["acp"], receipt["ignored"]), (False, ["acp"]))

    def test_cap_evicted_session_replay_rejected_by_tombstone(self):
        base = int(time.time()) - 600
        def batch(rows):
            return {"schema_version": 1,
                    "collected_at": min(obs for _, obs, _ in rows),
                    "sessions": [
                        {"id": name, "label": name, "adapter": "pi",
                         "observed_at": obs,
                         "vm_status": vm_status(name=name, **extra)}
                        for name, obs, extra in rows]}
        idle = {"lifecycle": "idle", "turn_started_at": None,
                "turn_elapsed_seconds": None, "silence_seconds": 0,
                "silence_state": "ok"}
        with hook_server() as req:
            code, receipt = req("/hook", good_feed(
                acp=batch([("astra-test", base + 30, {})])), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            for start in range(0, 50, 10):  # evict astra at the 50 cap
                rows = [(f"s{start + i}", base + 40 + start, {})
                        for i in range(10)]
                code, receipt = req("/hook", good_feed(acp=batch(rows)),
                                    **self.hook)
                self.assertEqual((code, receipt["acp"]), (200, True))
            view = req("/api/acp", **self.op)[1]
            self.assertNotIn("astra-test", [r["id"] for r in view["sessions"]])
            # Delayed astra idle from before its evicted busy observation,
            # carried by a fresh sol row: sol lands, astra stays absent.
            code, receipt = req("/hook", good_feed(acp=batch([
                ("astra-test", base + 20, idle),
                ("sol-test", base + 90, {})])), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            view = req("/api/acp", **self.op)[1]
            ids = [row["id"] for row in view["sessions"]]
            self.assertIn("sol-test", ids)
            self.assertNotIn("astra-test", ids)
            self.assertNotEqual(view["state"], "INVALID")

    def test_legacy_replacement_preserves_tombstone_ordering(self):
        base = int(time.time()) - 120
        def v1_astra(obs, lifecycle="busy"):
            extra = {} if lifecycle == "busy" else {
                "turn_started_at": None, "turn_elapsed_seconds": None,
                "silence_seconds": 0, "silence_state": "ok"}
            return {"schema_version": 1, "collected_at": obs, "sessions": [
                {"id": "astra-test", "label": "astra-test", "adapter": "pi",
                 "observed_at": obs,
                 "vm_status": vm_status(name="astra-test",
                                        lifecycle=lifecycle, **extra)}]}
        with hook_server() as req:
            code, receipt = req("/hook", good_feed(acp=v1_astra(base + 20)),
                                **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            legacy = good_acp(collected_at=base + 30)
            legacy["sessions"][0].update(id="sol-test", label="sol-test",
                                          adapter="pi")
            code, receipt = req("/hook", good_feed(acp=legacy), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            # Delayed v1 astra older than its tombstoned observation is
            # ignored; legacy sol row retained, no stale FRESH astra.
            code, receipt = req("/hook", good_feed(
                acp=v1_astra(base + 10, "idle")), **self.hook)
            self.assertEqual((receipt["acp"], receipt["ignored"]), (False, ["acp"]))
            view = req("/api/acp", **self.op)[1]
            self.assertEqual([row["id"] for row in view["sessions"]], ["sol-test"])
            # A genuinely newer v1 astra still lands after migration.
            code, receipt = req("/hook", good_feed(acp=v1_astra(base + 40)),
                                **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            view = req("/api/acp", **self.op)[1]
            self.assertEqual([row["id"] for row in view["sessions"]], ["astra-test"])
            self.assertEqual(view["sessions"][0]["observed_at"], base + 40)

    def test_empty_legacy_snapshot_cannot_be_rolled_back(self):
        base = int(time.time()) - 120
        with hook_server() as req:
            v1 = {"schema_version": 1, "collected_at": base + 20, "sessions": [
                {"id": "sol-test", "label": "sol-test", "adapter": "pi",
                 "observed_at": base + 20, "vm_status": vm_status()}]}
            code, receipt = req("/hook", good_feed(acp=v1), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            empty = {"collected_at": base + 30, "sessions": []}
            code, receipt = req("/hook", good_feed(acp=empty), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            # Legacy sol from before the empty snapshot must not move
            # the envelope backward or restore its cancel flag.
            older = good_acp(collected_at=base + 25)
            older["sessions"][0].update(id="sol-test", label="sol-test",
                                        adapter="pi")
            code, receipt = req("/hook", good_feed(acp=older), **self.hook)
            self.assertEqual((receipt["acp"], receipt["ignored"]), (False, ["acp"]))
            view = req("/api/acp", **self.op)[1]
            self.assertEqual(view["as_of"], base + 30)
            self.assertEqual(view["sessions"], [])
            # Delayed v1 sol from before the empty-snapshot boundary
            # cannot restore the session or move as_of backward, and
            # the legacy payload stays rejected afterwards.
            delayed = {"schema_version": 1, "collected_at": base + 25,
                       "sessions": [
                           {"id": "sol-test", "label": "sol-test",
                            "adapter": "pi", "observed_at": base + 25,
                            "vm_status": vm_status()}]}
            code, receipt = req("/hook", good_feed(acp=delayed), **self.hook)
            self.assertEqual((receipt["acp"], receipt["ignored"]), (False, ["acp"]))
            code, receipt = req("/hook", good_feed(acp=older), **self.hook)
            self.assertEqual((receipt["acp"], receipt["ignored"]), (False, ["acp"]))
            view = req("/api/acp", **self.op)[1]
            self.assertEqual((view["as_of"], view["sessions"]), (base + 30, []))
            # A second empty legacy replacement raises the boundary
            # again: delayed v1 from between the two stays rejected.
            code, receipt = req("/hook", good_feed(
                acp={"collected_at": base + 40, "sessions": []}), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            delayed["collected_at"] = base + 35
            delayed["sessions"][0]["observed_at"] = base + 35
            code, receipt = req("/hook", good_feed(acp=delayed), **self.hook)
            self.assertEqual((receipt["acp"], receipt["ignored"]), (False, ["acp"]))
            view = req("/api/acp", **self.op)[1]
            self.assertEqual((view["as_of"], view["sessions"]), (base + 40, []))
            # A v1 row newer than the boundary still lands.
            fresh = {"schema_version": 1, "collected_at": base + 50,
                     "sessions": [
                         {"id": "sol-test", "label": "sol-test",
                          "adapter": "pi", "observed_at": base + 50,
                          "vm_status": vm_status()}]}
            code, receipt = req("/hook", good_feed(acp=fresh), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            view = req("/api/acp", **self.op)[1]
            self.assertEqual([row["id"] for row in view["sessions"]], ["sol-test"])

    def test_new_session_below_unrelated_watermark_still_lands(self):
        base = int(time.time()) - 120
        def row(name, obs):
            return {"id": name, "label": name, "adapter": "pi",
                    "observed_at": obs, "vm_status": vm_status(name=name)}
        with hook_server() as req:
            for cycle in range(2):
                t = base + cycle * 10
                code, receipt = req("/hook", good_feed(acp={
                    "schema_version": 1, "collected_at": t + 1,
                    "sessions": [row("astra-test", t + 1)]}), **self.hook)
                self.assertEqual((code, receipt["acp"]), (200, True))
                # Sol was never stored/tombstoned; its older row must
                # not be suppressed by Astra's newer timestamp.
                code, receipt = req("/hook", good_feed(acp={
                    "schema_version": 1, "collected_at": t,
                    "sessions": [row("sol-test", t), row("astra-test", t + 2)]}),
                    **self.hook)
                self.assertEqual((code, receipt["acp"]), (200, True))
                view = req("/api/acp", **self.op)[1]
                self.assertEqual({r["id"] for r in view["sessions"]},
                                 {"sol-test", "astra-test"})

    def test_pruned_session_recovery_sample_still_lands(self):
        now = int(time.time())
        def row(name, obs):
            return {"id": name, "label": name, "adapter": "pi",
                    "observed_at": obs, "vm_status": vm_status(name=name)}
        with hook_server() as req:
            code, receipt = req("/hook", good_feed(acp={
                "schema_version": 1, "collected_at": now - 1801,
                "sessions": [row("sol-test", now - 1801)]}), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            # Astra-only batch prunes sol (outside freshness window).
            code, receipt = req("/hook", good_feed(acp={
                "schema_version": 1, "collected_at": now,
                "sessions": [row("astra-test", now)]}), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            view = req("/api/acp", **self.op)[1]
            self.assertEqual([r["id"] for r in view["sessions"]], ["astra-test"])
            # Sol recovery sample newer than its own last observation
            # lands despite the prune.
            code, receipt = req("/hook", good_feed(acp={
                "schema_version": 1, "collected_at": now - 1,
                "sessions": [row("sol-test", now - 1)]}), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            view = req("/api/acp", **self.op)[1]
            self.assertEqual({r["id"] for r in view["sessions"]},
                             {"sol-test", "astra-test"})

    def test_never_seen_v1_below_legacy_boundary_keeps_legacy_guard(self):
        base = int(time.time()) - 120
        with hook_server() as req:
            code, receipt = req("/hook", good_feed(
                acp={"collected_at": base + 30, "sessions": []}), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            legacy = good_acp(collected_at=base + 26)
            legacy["sessions"][0].update(id="sol-test", label="sol-test",
                                          adapter="pi")
            code, receipt = req("/hook", good_feed(acp=legacy), **self.hook)
            self.assertEqual((receipt["acp"], receipt["ignored"]), (False, ["acp"]))
            # Never-seen v1 sol below the boundary lands per-session...
            v1 = {"schema_version": 1, "collected_at": base + 25, "sessions": [
                {"id": "sol-test", "label": "sol-test", "adapter": "pi",
                 "observed_at": base + 25, "vm_status": vm_status()}]}
            code, receipt = req("/hook", good_feed(acp=v1), **self.hook)
            self.assertEqual((code, receipt["acp"]), (200, True))
            # ...but does not reopen the legacy door from before it.
            code, receipt = req("/hook", good_feed(acp=legacy), **self.hook)
            self.assertEqual((receipt["acp"], receipt["ignored"]), (False, ["acp"]))
            view = req("/api/acp", **self.op)[1]
            self.assertEqual([row["id"] for row in view["sessions"]], ["sol-test"])
            self.assertFalse(view["sessions"][0]["capabilities"]["cancel"])

    def test_pre_boundary_legacy_snapshot_upgrade_keeps_guard(self):
        base = int(time.time()) - 120
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "acp.json")
            # Persisted by main before _legacy_boundary existed.
            path.write_text(json.dumps(
                {"collected_at": base + 30, "sessions": []}))
            legacy = orbital.validate_acp(
                {"collected_at": base + 26, "sessions": [
                    {"id": "sol-test", "label": "sol-test", "adapter": "pi",
                     "state": "running",
                     "capabilities": {**dict.fromkeys(orbital.ACP_CAPS, False),
                                      "cancel": True},
                     "transcript": [], "pending_permissions": []}]})
            v1 = orbital.validate_acp(
                {"schema_version": 1, "collected_at": base + 25, "sessions": [
                    {"id": "sol-test", "label": "sol-test", "adapter": "pi",
                     "observed_at": base + 25, "vm_status": vm_status()}]})
            with patch.object(orbital, "ACP", str(path)):
                self.assertIsNone(orbital._acp_merge(legacy))
                out = orbital._acp_merge(v1)
                self.assertIsNotNone(out)
                self.assertEqual(out["_legacy_boundary"], base + 30)
                path.write_text(json.dumps(out))
                self.assertIsNone(orbital._acp_merge(legacy))

    def test_tombstone_cap_keeps_just_departed_ids(self):
        base = int(time.time()) - 120
        stored = {"source": "REAL-ACP", "schema_version": 1,
                  "collected_at": base + 21, "as_of": base + 21,
                  "sessions": [
                      {"id": f"live{i}", "label": f"live{i}", "adapter": "pi",
                       "observed_at": base + 21,
                       "vm_status": vm_status(name=f"live{i}"),
                       "state": "running",
                       "capabilities": dict.fromkeys(orbital.ACP_CAPS, False),
                       "transcript": [], "pending_permissions": []}
                      for i in range(50)],
                  "_observed_tombstones": {f"old{i}": base + 29
                                           for i in range(1000)}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "acp.json")
            path.write_text(json.dumps(stored))
            with patch.object(orbital, "ACP", str(path)):
                out = orbital._acp_merge(
                    {"collected_at": base + 30, "sessions": []})
            self.assertIsNotNone(out)
            tomb = out["_observed_tombstones"]
            self.assertEqual(len(tomb), 1000)
            for i in range(50):
                self.assertEqual(tomb[f"live{i}"], base + 30)
            # Delayed replay of a just-removed ID stays rejected.
            path.write_text(json.dumps(out))
            with patch.object(orbital, "ACP", str(path)):
                replay = orbital.validate_acp(
                    {"schema_version": 1, "collected_at": base + 20,
                     "sessions": [{"id": "live0", "label": "live0",
                                   "adapter": "pi",
                                   "observed_at": base + 20,
                                   "vm_status": vm_status(name="live0")}]})
                self.assertIsNone(orbital._acp_merge(replay))

    def test_direct_hook_rejects_mismatched_session_identity(self):
        with hook_server() as req:
            for overrides, adapter in (({"name": "someone-else"}, "pi"),
                                       ({"agent": "claude"}, "pi"), ({}, "claude")):
                with self.subTest(overrides=overrides, adapter=adapter):
                    payload = dict(envelope(vm_status(**overrides)), collected_at=int(time.time()))
                    payload["sessions"][0]["adapter"] = adapter
                    code, receipt = req("/hook", good_feed(acp=payload), **self.hook)
                    self.assertEqual((code, receipt["feed"], receipt["acp"], receipt["ignored"]),
                                     (200, True, False, ["acp"]))
                    self.assertFalse(Path(orbital.ACP).exists())

    def test_direct_hook_never_verifies_non_pi_or_opposing_role(self):
        with hook_server() as req:
            base = int(time.time())
            for index, (overrides, adapter) in enumerate(
                    (({"agent": "claude"}, "claude"), ({"role": "astra"}, "pi"))):
                with self.subTest(overrides=overrides):
                    # Strictly increasing: an equal-time snapshot cannot
                    # prove it is newer and must not replace the first.
                    payload = dict(envelope(vm_status(**overrides)), collected_at=base + index)
                    payload["sessions"][0]["adapter"] = adapter
                    code, receipt = req("/hook", good_feed(acp=payload), **self.hook)
                    self.assertEqual((code, receipt["acp"]), (200, True))
                    view = req("/api/acp", **self.op)[1]
                    self.assertEqual(view["sessions"][0]["vm_status"]["lane"],
                                     {"role": "sol", "verified": False, "model": None, "thought": None})


class AcpStatusCollector(unittest.TestCase):
    @patch.dict(os.environ, {"ORBITAL_ACP_SESSION": "./fake-manager.py", "ORBITAL_ACP_MONITOR_SESSIONS": "sol-test"})
    def test_status_only_and_safe_wire_payload(self):
        with patch.object(collector.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, stdout=json.dumps(vm_status()))) as run, patch.object(collector.time, "time", return_value=NOW):
            payload = collector.acp_snapshot()
        run.assert_called_once_with([sys.executable, os.path.abspath("fake-manager.py"), "status", "--", "sol-test"],
                                    capture_output=True, text=True, timeout=3, check=True)
        self.assertNotIn("private", json.dumps(payload))
        view = orbital.validate_acp(json.loads(json.dumps(payload)), now=NOW)
        self.assertEqual(view["sessions"][0]["vm_status"]["last_usage"]["after"], {
            "used": 250000, "size": 400000, "observed_ts": NOW - 700,
        })

    @patch.dict(os.environ, {"ORBITAL_ACP_SESSION": "/tmp/manager",
                             "ORBITAL_ACP_MONITOR_SESSIONS": "sol-test astra-test"})
    def test_envelope_orders_by_oldest_observation_not_batch_start(self):
        # Serialized reads: sol-test completes at NOW, astra-test at
        # NOW+30; envelope orders at the oldest completion stamp. Its envelope must order at
        # NOW (oldest observation), so a snapshot that observed sol-test
        # newer than NOW cannot be overwritten by this delayed batch even
        # though the batch finished last.
        statuses = [subprocess.CompletedProcess([], 0, stdout=json.dumps(vm_status())),
                    subprocess.CompletedProcess([], 0, stdout=json.dumps(
                        vm_status(name="astra-test")))]
        with patch.object(collector.subprocess, "run", side_effect=statuses), \
             patch.object(collector.time, "time", side_effect=[NOW, NOW + 30, NOW + 30]):
            payload = collector.acp_snapshot()
        self.assertEqual(payload["collected_at"], NOW)
        self.assertEqual([(row["id"], row["observed_at"]) for row in payload["sessions"]],
                         [("sol-test", NOW), ("astra-test", NOW + 30)])

    @patch.dict(os.environ, {"ORBITAL_ACP_SESSION": "/tmp/manager", "ORBITAL_ACP_MONITOR_SESSIONS": "sol-test"})
    def test_mismatched_status_or_timeout_does_not_refresh_feed(self):
        with patch.object(collector.subprocess, "run", side_effect=[
                subprocess.CompletedProcess([], 0, stdout=json.dumps(vm_status(name="wrong"))),
                subprocess.TimeoutExpired("status", 3),
        ]):
            self.assertIsNone(collector._safe(collector.acp_snapshot))
            self.assertIsNone(collector._safe(collector.acp_snapshot))

    @patch.dict(os.environ, {"ORBITAL_ACP_SESSION": "/tmp/manager",
                             "ORBITAL_ACP_MONITOR_SESSIONS": "sol-test"})
    def test_same_session_read_lock_contention_omits_acp(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp, \
             patch.multiple(collector, BASE=tmp, _ACP_LOCK_WAIT=0.2):
            handle = open(os.path.join(tmp, ".acp-read-sol-test.lock"), "a+")
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                with patch.object(collector.subprocess, "run") as run:
                    self.assertIsNone(collector.acp_snapshot())
                    run.assert_not_called()
            finally:
                handle.close()
            # Lock released: the read proceeds and stamps completion.
            with patch.object(collector.subprocess, "run", return_value=
                    subprocess.CompletedProcess(
                        [], 0, stdout=json.dumps(vm_status()))), \
                 patch.object(collector.time, "time", return_value=NOW):
                payload = collector.acp_snapshot()
            self.assertEqual(payload["sessions"][0]["observed_at"], NOW)

    def run_collector(self, run, *, queue=None, mailbox=None, acp=None):
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"ORBITAL_SSH_TARGET": "test.invalid"}), \
             patch.multiple(collector, BASE=tmp, REPOS=[]), \
             patch.object(collector, "queue_snapshot", return_value=queue), \
             patch.object(collector, "mailbox_snapshot", return_value=mailbox), \
             patch.object(collector, "acp_snapshot", return_value=acp), \
             patch.object(collector.subprocess, "run", side_effect=run), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            Path(tmp, "hook.env").write_text("ORBITAL_HOOK_TOKEN=hook-test\n")
            return collector.main()

    def test_large_valid_feed_lands_without_acp_but_small_feed_includes_it(self):
        now = int(time.time())
        queue = good_queue()
        job = {k: v for k, v in queue["jobs"][0].items() if k not in ("claim_token", "brief")}
        queue["jobs"] = [dict(job, id=f"job-{i}", title="j" * 155, result="r" * 175)
                         for i in range(50)]
        mailbox = good_mailbox(messages=[dict(id=f"msg-{i}", thread_id=f"thread-{i}",
                                             sender="dot", recipient="muse", done=False,
                                             subject="s" * 86 + " ·", ts=now)
                                         for i in range(150)])
        acp = dict(envelope(), collected_at=now)
        row = acp["sessions"][0]
        acp["sessions"] = [dict(row, id=f"sol-test-{i}", label=f"Sol test {i}",
                                vm_status=dict(row["vm_status"], name=f"sol-test-{i}")) for i in range(10)]
        acp = orbital.validate_acp(acp)
        self.assertEqual(len(acp["sessions"]), 10)

        with hook_server() as req:
            def post(cmd, *, input, **kwargs):
                wire = input.encode("utf-8")
                code, receipt = req("/hook", wire, Authorization="Bearer hook-test")
                payload = json.loads(wire)
                if "queue" in payload:
                    base = {k: v for k, v in payload.items() if k != "acp"}
                    self.assertLessEqual(len(json.dumps(base).encode("utf-8")), 65536)
                    self.assertGreater(len(json.dumps(dict(base, acp=acp)).encode("utf-8")), 65536)
                    self.assertEqual((code, receipt), (200, {"ok": True, "feed": True, "queue": True,
                                                             "mailbox": True, "acp": False, "ignored": []}))
                    self.assertNotIn("acp", payload)
                else:
                    self.assertEqual((code, receipt["acp"]), (200, True))
                    self.assertEqual(len(payload["acp"]["sessions"]), 10)
                # Isolate the size regression from receipt parsing: the old
                # collector recognizes a compact success receipt.
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(receipt, separators=(",", ":")))

            self.assertEqual(self.run_collector(post, acp=acp), 0)
            previous = Path(orbital.ACP).read_bytes()
            self.assertEqual(self.run_collector(post, queue=queue, mailbox=mailbox, acp=acp), 0)
            self.assertEqual(Path(orbital.ACP).read_bytes(), previous)

    def test_hook_receipt_requires_successful_transport_and_json_true(self):
        for rc, receipt, exit_code in (
            (0, '{"ok": true, "feed": true}', 0),
            (0, '{"ok":true}', 0),
            (1, '{"ok":true}', 1),
            (0, '{"ok":false}', 1),
            (0, '{"ok":1}', 1),
            (0, '[{"ok":true}]', 1),
            (0, 'garbage {"ok":true}', 1),
        ):
            with self.subTest(rc=rc, receipt=receipt):
                result = self.run_collector(lambda cmd, **_: subprocess.CompletedProcess(cmd, rc, stdout=receipt))
                self.assertEqual(result, exit_code)
