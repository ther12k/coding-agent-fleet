"""Bounded, sequential verification (enumeration pattern only; no Blood dependency).

HTTP OFF: all 1,463 nonempty sequences of length <= 3 over 11 requests
(8 route actions, with takeover and stale heartbeat/send variants), 4,246 requests.
Hub: all 462 nonempty sequences of length <= 2 over 21 events, plus 966
length-3 sequences with lease-bearing prefixes (see hub_sequences), and 121
selected length-4/5 traces (65 + 56) for drain/retry, reconciliation, fencing,
and heartbeat renewal. That is 1,549 Hub traces (4,341 steps), excluding the
mutation replay.
Both searches run shortest first and stop at the first failed assertion;
minimality is within the enumerated space. The Hub model covers one node,
one session, and synchronous adapter outcomes, not concurrent/crash recovery.
"""
import itertools
import json
import os
import tempfile
import threading
import unittest
from contextlib import closing
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from http.server import ThreadingHTTPServer

from hub import AdapterRejected, AdapterUnknown, Hub, HubError


NODE = "bounded-node"
SID = "bounded-session"
ACTOR = "bounded-operator"
CANARY = "bounded-payload-must-not-enter-audit"


def sequences(alphabet, bound):
    for length in range(1, bound + 1):
        yield from itertools.product(alphabet, repeat=length)


def trace(prefix):
    return "trace: " + " -> ".join(prefix)


@dataclass(frozen=True)
class AdapterCall:
    action: str
    node: str
    sid: str
    text: str | None
    epoch: int
    op_id: str


class RecordingAdapter:
    def __init__(self):
        self.calls = []
        self.mode = "ok"

    def __call__(self, action, node, sid, text, epoch, op_id=None):
        self.calls.append(AdapterCall(action, node, sid, text, epoch, op_id))
        # Include the input in errors to exercise audit sanitization as well
        # as success. Nothing is executed, even in the "ok" mode.
        if self.mode == "rejected":
            raise AdapterRejected(f"pre-effect rejection: {text}")
        if self.mode == "unknown":
            raise AdapterUnknown(f"unconfirmed outcome: {text}")
        if self.mode == "generic":
            raise RuntimeError(f"generic adapter error: {text}")
        return {"echo": action}


NODE_PAYLOAD = {"node_id": NODE}


def http_command(action, epoch, **extra):
    return ("POST", "/api/hub/command", dict(
        NODE_PAYLOAD, action=action, lease_epoch=epoch, session_id=SID, **extra))


HTTP_EVENTS = {
    "lease-a": ("POST", "/api/hub/lease", dict(NODE_PAYLOAD, holder="a")),
    "lease-b": ("POST", "/api/hub/lease", dict(NODE_PAYLOAD, holder="b")),
    "heartbeat": ("POST", "/api/hub/heartbeat",
                  dict(NODE_PAYLOAD, holder="b", lease_epoch=2)),
    "heartbeat-stale": ("POST", "/api/hub/heartbeat",
                        dict(NODE_PAYLOAD, holder="a", lease_epoch=1)),
    "command-start": http_command("start", 1),
    "command-send": http_command("send", 2, text=CANARY),
    "command-send-stale": http_command("send", 1, text=CANARY),
    "command-stop": http_command("stop", 1),
    "reconcile": ("POST", "/api/hub/reconcile", {
        "op_id": "a" * 32, "resolution": "discarded", "confirm_terminated": True,
    }),
    "get-reconciliations": ("GET", "/api/hub/reconciliations", None),
    "get-node": ("GET", f"/api/hub/node/{NODE}", None),
}


class ExecutorOffTest(unittest.TestCase):
    def test_off_routes_have_no_execution_side_effects(self):
        # During discovery, let test_orbital import the service with its
        # own test tokens. For standalone runs, override the imported
        # tokens below instead of relying on the inherited environment.
        import orbital

        class KeepAliveHandler(orbital.H):
            # Transport only: one connection per sequence, unchanged routing.
            protocol_version = "HTTP/1.1"
            wbufsize = -1  # flush headers and body together

        adapter = RecordingAdapter()
        with tempfile.TemporaryDirectory() as base:
            saved = (orbital.BASE, orbital._hub, orbital.EXECUTOR_ON, orbital.pi_adapter,
                     orbital.OPERATOR_TOKEN, orbital.HOOK_TOKEN)
            try:
                orbital.BASE, orbital._hub = base, None
                orbital.pi_adapter, orbital.EXECUTOR_ON = adapter, False
                orbital.OPERATOR_TOKEN, orbital.HOOK_TOKEN = "op-test", "hook-test"
                with ThreadingHTTPServer(("127.0.0.1", 0), KeepAliveHandler) as server:
                    server.daemon_threads = False  # join workers before restoring globals
                    runner = threading.Thread(target=server.serve_forever,
                                              kwargs={"poll_interval": 0.01})
                    runner.start()
                    try:
                        # Repeated letters replay the identical request. Reuse
                        # the listener, with pristine executor state checked
                        # after every request (including between sequences).
                        for events in sequences(HTTP_EVENTS, 3):
                            with closing(HTTPConnection("127.0.0.1", server.server_port,
                                                        timeout=5)) as conn:
                                for end, event in enumerate(events, 1):
                                    prefix = trace(events[:end])
                                    response = self.request(conn, event, prefix,
                                                            orbital.OPERATOR_TOKEN)
                                    self.assertEqual(response, (503, {"error": "executor OFF"}),
                                                     prefix)
                                    self.assertIsNone(orbital._hub, prefix)
                                    self.assertEqual(os.listdir(base), [], prefix)
                                    self.assertEqual(adapter.calls, [], prefix)
                    finally:
                        server.shutdown()
                        runner.join()
            finally:
                test_hub = orbital._hub
                (orbital.BASE, orbital._hub, orbital.EXECUTOR_ON, orbital.pi_adapter,
                 orbital.OPERATOR_TOKEN, orbital.HOOK_TOKEN) = saved
                if test_hub is not None and test_hub is not saved[1]:
                    test_hub.db.close()

    def request(self, conn, event, prefix, operator_token):
        method, path, body = HTTP_EVENTS[event]
        try:
            conn.request(method, path, json.dumps(body) if body is not None else None,
                         headers={"Content-Type": "application/json",
                                  "X-Orbital-Operator": operator_token})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        except (HTTPException, OSError, ValueError) as exc:
            self.fail(f"{prefix}: HTTP request failed: {exc}")


class Clock:
    def __init__(self):
        self.t = 1000

    def __call__(self):
        return self.t


@dataclass(frozen=True)
class Command:
    action: str
    epoch: int
    text: str | None = None


class Model:
    """Specification state; no reads from Hub, SQLite or adapter log."""

    def __init__(self, clock):
        self.clock = clock
        self.epoch = 0
        self.holder = None
        self.first_holder = None
        self.heartbeat_at = None
        self.mode = "ok"
        self.last_command = None
        self.pending = None
        self.session = None

    @property
    def stalled(self):
        # Contract value, intentionally independent of hub.STALL_AFTER.
        return self.epoch != 0 and self.clock() - self.heartbeat_at > 30

    @property
    def stale_epoch(self):
        # Use a genuinely old positive epoch after takeover, otherwise
        # a positive noncurrent token to exercise fencing (not validation).
        return 1 if self.epoch >= 2 else 2

    def lease(self, holder):
        new_lease = self.holder != holder or self.stalled
        if new_lease and self.pending is not None:
            return 409
        if new_lease:
            if not self.epoch:
                self.first_holder = holder
            self.epoch += 1
            self.holder = holder
        self.heartbeat_at = self.clock()
        return 200

    def heartbeat(self, holder, epoch):
        if not self.epoch:
            return 404
        if (holder, epoch) != (self.holder, self.epoch) or self.stalled:
            return 409
        self.heartbeat_at = self.clock()
        return 200

    def command(self, cmd):
        self.last_command = cmd
        if cmd.action == "bad":
            return 400, False
        if not self.epoch:
            return 404, False
        if cmd.epoch != self.epoch:
            return 409, False
        if self.stalled:
            return 503, False
        if self.pending is not None:
            return 409, False
        if self.mode == "ok":
            self.apply(cmd)
            return 200, True
        if self.mode != "rejected":
            self.pending = cmd
        return 502, True

    def reconcile(self, resolution, confirmed):
        if self.pending is None:
            return 404
        if not confirmed:
            return 409
        if resolution == "applied":
            self.apply(self.pending)
        self.pending = None
        return 200

    def apply(self, cmd):
        self.session = ("closed" if cmd.action == "stop" else "idle", cmd.epoch)


COMMAND_EVENTS = {
    "cmd-start-current": "start",
    "cmd-send-current": "send",
    "cmd-send-stale-epoch": "send",
    "cmd-stop-current": "stop",
    "cmd-bad-action": "bad",
}
CLOCK_EVENTS = {
    "advance-clock-15s": 15,
    "advance-clock-16s": 16,
    "advance-clock-past-stall": 31,
}
RECONCILE_EVENTS = {
    "reconcile-applied": ("applied", True),
    "reconcile-discarded": ("discarded", True),
    "reconcile-applied-unconfirmed": ("applied", False),
    "reconcile-discarded-unconfirmed": ("discarded", False),
}
HUB_EVENTS = (
    "lease-a", "lease-b", "heartbeat-current", "heartbeat-stale",
    *COMMAND_EVENTS, *CLOCK_EVENTS,
    "adapter-mode-ok", "adapter-mode-rejected", "adapter-mode-unknown",
    "adapter-mode-generic", *RECONCILE_EVENTS, "retry-last-command",
)


def hub_sequences():
    yield from sequences(HUB_EVENTS, 2)
    # At depth 3, keep every continuation of a lease followed by an
    # lease, heartbeat, command, or mode/clock change. Also keep every
    # continuation of a mode/clock setup followed by a lease, so setup
    # before leasing and setup after leasing are both exercised. Unleased
    # and no-op prefixes are covered by the exhaustive depth-2 search.
    leases = {"lease-a", "lease-b"}
    other_setup = {e for e in HUB_EVENTS if e.startswith("adapter-mode-")}
    other_setup.update(CLOCK_EVENTS)
    live_setup = leases | other_setup | COMMAND_EVENTS.keys() | {
        "heartbeat-current", "heartbeat-stale",
    }
    for first, second, third in itertools.product(HUB_EVENTS, repeat=3):
        if ((first in leases and second in live_setup)
                or (first in other_setup and second in leases)):
            yield first, second, third
    # Prefix-close the long cases too: check their depth-4 prefixes
    # before any depth-5 trace can fail.
    longer = tuple(targeted_traces())
    yield from dict.fromkeys(events[:4] for events in longer)
    yield from (events for events in longer if len(events) == 5)


def targeted_traces():
    # Reach both cleanup branches and both recovery decisions. Reconciliation
    # followed by a retry in the same mode must call the fake again, even if
    # that subsequent attempt itself returns 502.
    for cmd in ("cmd-start-current", "cmd-send-current", "cmd-stop-current"):
        for mode in ("rejected", "unknown", "generic"):
            setup = ("lease-a", f"adapter-mode-{mode}", cmd)
            yield setup + ("retry-last-command",)
            yield setup + ("lease-b",)
            yield setup + ("adapter-mode-ok", "retry-last-command")
            if mode != "rejected":
                yield setup + ("advance-clock-past-stall", "lease-a")
                for resolution in ("applied", "discarded"):
                    yield setup + (f"reconcile-{resolution}", "retry-last-command")
                    yield setup + (f"reconcile-{resolution}", "lease-b")
                    yield setup + (f"reconcile-{resolution}-unconfirmed", "retry-last-command")
    # At t+31 the original lease would be stalled, but the successful
    # heartbeat at t+15 extends it under the same epoch.
    yield ("lease-a", "advance-clock-15s", "heartbeat-current",
           "advance-clock-16s", "cmd-send-current")
    yield ("lease-a", "cmd-send-current", "lease-b", "retry-last-command")
    yield ("lease-a", "cmd-send-current", "advance-clock-past-stall", "retry-last-command")
    yield ("lease-a", "cmd-send-current", "lease-b", "lease-a", "retry-last-command")
    yield ("lease-a", "cmd-send-current", "advance-clock-past-stall", "lease-a", "retry-last-command")
    yield ("lease-a", "lease-b", "heartbeat-stale", "cmd-send-stale-epoch")
    yield ("lease-a", "advance-clock-past-stall", "heartbeat-current", "cmd-send-current")
    for resolution in ("applied", "discarded"):
        yield ("lease-a", "cmd-start-current", "adapter-mode-unknown",
               "cmd-stop-current", f"reconcile-{resolution}")


class SequentialHub(Hub):
    def _active_heartbeat(self, flight_id, stop):
        # Immediate fake outcomes never need the in-call wall-clock renewal.
        # Suppress only this background I/O so no worker can reopen a trace's
        # temp DB after its connection is closed. Admission and all ledger
        # transactions still use the production Hub on file-backed SQLite.
        pass


class BoundedHubTest(unittest.TestCase):
    def test_bounded_state_machine(self):
        for events in hub_sequences():
            self.replay(events)

    def replay(self, events, hub_class=SequentialHub):
        clock, adapter = Clock(), RecordingAdapter()
        model = Model(clock)
        with tempfile.TemporaryDirectory() as base:
            hub = hub_class(os.path.join(base, "hub.db"), adapter, now=clock)
            try:
                audit_id = 0
                for end, event in enumerate(events, 1):
                    prefix = trace(events[:end])
                    try:
                        audit_id = self.check_step(hub, model, adapter, event, prefix, audit_id)
                    except Exception as exc:
                        if isinstance(exc, AssertionError) and prefix in str(exc):
                            raise
                        self.fail(f"{prefix}: unexpected {type(exc).__name__}: {exc}")
            finally:
                hub.db.close()

    def check_step(self, hub, model, adapter, event, prefix, audit_id):
        calls_before = len(adapter.calls)
        cmd = None
        admitted = False
        expected = actual = None
        try:
            if event.startswith("lease-"):
                holder = event.removeprefix("lease-")
                expected = model.lease(holder)
                hub.lease(NODE, holder)
                actual = 200
            elif event.startswith("heartbeat-"):
                stale = event == "heartbeat-stale"
                holder = (model.first_holder if stale and model.epoch > 1
                          else model.holder or "a")
                epoch = model.stale_epoch if stale else (model.epoch or 1)
                expected = model.heartbeat(holder, epoch)
                hub.heartbeat(NODE, holder, epoch)
                actual = 200
            elif event in CLOCK_EVENTS:
                model.clock.t += CLOCK_EVENTS[event]
            elif event.startswith("adapter-mode-"):
                model.mode = adapter.mode = event.removeprefix("adapter-mode-")
            elif event in RECONCILE_EVENTS:
                resolution, confirmed = RECONCILE_EVENTS[event]
                # Look up the exact ID handed to the fake, not an ID read
                # from the DB under test. With one SID, a pending op must
                # be the most recent admission until it is reconciled.
                op_id = adapter.calls[-1].op_id if model.pending is not None else "missing"
                expected = model.reconcile(resolution, confirmed)
                hub.reconcile(ACTOR, op_id, resolution, confirm_terminated=confirmed)
                actual = 200
            else:
                if event == "retry-last-command":
                    cmd = model.last_command  # exact request, not a refreshed epoch
                else:
                    action = COMMAND_EVENTS[event]
                    epoch = (model.stale_epoch if event == "cmd-send-stale-epoch"
                             else (model.epoch or 1))
                    cmd = Command(action, epoch, CANARY if action == "send" else None)
                if cmd is not None:  # retry with no earlier command is a no-op
                    expected, admitted = model.command(cmd)
                    hub.command(ACTOR, cmd.action, NODE, cmd.epoch, SID, cmd.text)
                    actual = 200
        except HubError as exc:
            actual = exc.code

        new_calls = adapter.calls[calls_before:]
        if admitted:
            self.assertEqual(len(new_calls), 1, f"{prefix}: missing or duplicate adapter call")
            call = new_calls[0]
            self.assertEqual((call.action, call.node, call.sid, call.text, call.epoch),
                             (cmd.action, NODE, SID, cmd.text, cmd.epoch), prefix)
            self.assertTrue(call.op_id, f"{prefix}: missing shared op_id")
        else:
            # Check the recording before the return code: a later fence
            # cannot undo an adapter invocation that escaped admission.
            self.assertEqual(new_calls, [], f"{prefix}: unadmitted adapter call")
        self.assertEqual(actual, expected, f"{prefix}: event status")
        self.check_state(hub, model, adapter, prefix)

        audit = list(hub.db.execute("SELECT id, ok, detail FROM audit ORDER BY id"))
        latest_id = audit[-1][0] if audit else 0
        if cmd is not None:
            self.assertGreater(latest_id, audit_id, f"{prefix}: command missing audit row")
            self.assertEqual(audit[-1][1], int(expected == 200),
                             f"{prefix}: command audit outcome")
        for _, _, detail in audit:
            self.assertNotIn(CANARY, detail, f"{prefix}: command text leaked into audit")
        return latest_id

    def check_state(self, hub, model, adapter, prefix):
        def rows(sql):
            return [tuple(row) for row in hub.db.execute(sql)]

        nodes = [(NODE, model.epoch, model.holder, model.heartbeat_at)] if model.epoch else []
        self.assertEqual(rows("SELECT node_id, lease_epoch, holder, heartbeat_at FROM nodes"),
                         nodes, f"{prefix}: lease/heartbeat state")
        if model.epoch:
            self.assertEqual(hub.node_state(NODE)["state"],
                             "STALLED" if model.stalled else "live", prefix)
        sessions = [(SID, NODE, *model.session)] if model.session is not None else []
        self.assertEqual(rows("SELECT session_id, node_id, state, lease_epoch FROM sessions"),
                         sessions, f"{prefix}: session ledger")

        flights, reconciliations = [], []
        if model.pending is not None:
            cmd = model.pending
            identity = (adapter.calls[-1].op_id, NODE, SID, cmd.epoch)
            flights.append(identity)
            reconciliations.append((*identity, cmd.action, "unknown"))
        self.assertEqual(rows("SELECT op_id, node_id, session_id, lease_epoch FROM in_flight"),
                         flights, f"{prefix}: drain ledger")
        self.assertEqual(rows("SELECT op_id, node_id, session_id, lease_epoch, action, disposition "
                              "FROM reconciliations"),
                         reconciliations, f"{prefix}: reconciliation ledger")

    def test_checker_detects_stale_admission_mutation(self):
        class IgnoresEpochHub(SequentialHub):
            def _admit(self, actor, action, node_id, epoch, sid):
                current_epoch = self._node(node_id)["lease_epoch"]
                return super()._admit(actor, action, node_id, current_epoch, sid)

        events = ("lease-a", "lease-b", "cmd-send-stale-epoch")
        message = ("trace: lease-a -> lease-b -> cmd-send-stale-epoch: "
                   "unadmitted adapter call")
        with self.assertRaisesRegex(AssertionError, message):
            self.replay(events, hub_class=IgnoresEpochHub)
