"""Exercise the actual ORBITAL owner and a local stdio peer, never a tool."""
import http.client
import json
import os
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import lazy_mcp
import orbital


PEER = """
import json, os, sys
assert not any(k.startswith("ORBITAL_") for k in os.environ)
def receive(method):
    msg = json.loads(input())
    assert msg["jsonrpc"] == "2.0" and msg["method"] == method
    return msg

def reply(msg, result):
    print(json.dumps({"jsonrpc":"2.0", "id":msg["id"], "result":result}), flush=True)

init = receive("initialize")
reply(init, {"protocolVersion":init["params"]["protocolVersion"], "capabilities":{},
             "serverInfo":{"name":"private-fixture","version":"1"}})
assert "id" not in receive("notifications/initialized")
while True:
    ping = receive("ping")
    print('{"jsonrpc":"2.0","method":"notifications/message"}')
    reply(ping, {})
"""
OP = {"X-Orbital-Operator": "test-only"}
PING = "/api/mcp/ping"
NAME = {"name": "local"}


class McpHttp(unittest.TestCase):
    def start(self, code=PEER, interval=60):
        self.now = 100
        self.spawn = mock.Mock(wraps=subprocess.Popen)
        self.manager = lazy_mcp.LazyMcpManager(clock=lambda: self.now, popen=self.spawn)
        config = [dict(NAME, argv=[sys.executable, "-u", "-c", code], idle_timeout=5)]
        token = mock.patch.object(orbital, "OPERATOR_TOKEN", "test-only")
        token.start()
        self.addCleanup(token.stop)
        with mock.patch.dict(os.environ, ORBITAL_MCP_SERVERS=json.dumps(config)), \
                mock.patch.object(orbital, "LazyMcpManager", return_value=self.manager):
            self.server = orbital.make_server(0)
        self.addCleanup(self.server.server_close)
        self.server.mcp_tick_interval = interval
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.01,))
        self.thread.start()
        self.addCleanup(self.shutdown)

    def shutdown(self):
        if self.thread.is_alive():
            self.server.shutdown()
            self.thread.join(5)
        self.assertFalse(self.thread.is_alive())

    def req(self, path=PING, body=NAME, headers=OP):
        client = http.client.HTTPConnection(*self.server.server_address, timeout=4)
        try:
            client.request("GET" if body is None else "POST", path,
                           None if body is None else json.dumps(body), headers)
            resp = client.getresponse()
            raw = resp.read()
            self.assertNotIn(b"private-fixture", raw)
            return resp.status, json.loads(raw)
        finally:
            client.close()

    def status(self):
        code, body = self.req("/api/mcp", None)
        self.assertEqual(code, 200)
        self.assertEqual(body["executor"], "OFF")
        return body["servers"][0]

    def test_registration_reads_and_rejected_writes_never_spawn(self):
        self.start()
        self.assertFalse(orbital.EXECUTOR_ON)
        self.assertEqual(self.req("/api/mcp", None, {})[0], 401)
        self.assertEqual(self.req(PING, None)[0], 404)
        for headers in ({}, {"Authorization": "Bearer hook-test"},
                        {"X-Orbital-Operator": "wrong"},
                        {"Cookie": "orbital_operator=session", "X-Orbital-CSRF": "token"}):
            with mock.patch.object(orbital.H, "_steer_auth", return_value=True):
                self.assertEqual(self.req(headers=headers)[0], 401)
        for body in ([], {}, {"name": []}, {"name": " "}, dict(NAME, argv=["x"]),
                     dict(NAME, method="tools/call")):
            self.assertEqual(self.req(body=body)[0], 400)
        self.assertEqual(self.req(body={"name": "unknown"})[0], 404)
        self.assertEqual(self.status()["state"], "stopped")
        self.assertEqual(self.manager.tick(), [])
        self.assertEqual(self.status()["spawn_count"], 0)
        self.spawn.assert_not_called()

    def test_invalid_config_disables_entire_registry(self):
        for bad in ({}, [dict(NAME, argv=["x"]), dict(NAME, argv=["y"])],
                    [dict(NAME, argv=["x"], idle_timeout=float("nan"))]):
            mgr, error = orbital.mcp_registry(json.dumps(bad))
            self.assertTrue(error)
            self.assertEqual(mgr.status()["servers"], [])

    def test_reuse_get_does_not_reap_or_touch_and_shutdown_cleans_up(self):
        self.start()
        self.assertEqual(self.req(), (200, {"ok": True, "executor": "OFF"}))
        self.now += 2
        self.assertEqual(self.req()[0], 200)  # same initialized session
        self.spawn.assert_called_once()
        self.now += 6
        st = self.status()
        self.assertEqual((st["state"], st["active"], st["idle_seconds"]),
                         ("running", 0, 6))
        self.assertEqual(self.status()["idle_seconds"], 6)
        self.shutdown()
        with self.assertRaises(ProcessLookupError):
            os.killpg(st["pid"], 0)
        with self.assertRaises(lazy_mcp.LazyMcpError):
            self.manager.ping("local")
        self.spawn.assert_called_once()

    def test_owner_ticks_during_lease_then_reaps_from_release_without_get(self):
        self.start(interval=0.01)
        entered, release = threading.Event(), threading.Event()
        active_tick, idle_tick, reaped = (threading.Event() for _ in range(3))
        ping, tick = lazy_mcp._PingSession.ping, self.manager.tick

        def blocked(session, timeout):
            entered.set()
            release.wait(3)
            ping(session, timeout)

        def observed():
            now = self.now
            if tick() == ["local"]:
                reaped.set()
            if now == 200:
                active_tick.set()
            if now == 204:
                idle_tick.set()

        self.manager.tick = observed
        with mock.patch.object(lazy_mcp._PingSession, "ping", blocked), \
                ThreadPoolExecutor(1) as pool:
            request = pool.submit(self.req)
            try:
                self.assertTrue(entered.wait(2))
                self.now = 200
                self.assertTrue(active_tick.wait(2))
                self.assertEqual(self.status()["active"], 1)
                self.assertEqual(self.status()["state"], "starting")
                self.assertEqual(self.req()[0], 503)  # busy, no interleaved I/O
                self.assertFalse(reaped.is_set())
            finally:
                release.set()
            self.assertEqual(request.result()[0], 200)
        self.now = 204
        self.assertTrue(idle_tick.wait(2))
        self.assertFalse(reaped.is_set())
        self.now = 205
        self.assertTrue(reaped.wait(2))
        self.assertEqual(self.status()["state"], "stopped")
        self.assertEqual(self.req()[0], 200)
        self.assertEqual(self.spawn.call_count, 2)

    def test_get_observes_slow_start_and_stop(self):
        self.start()
        entered, release = threading.Event(), threading.Event()

        def pause(fn):
            def run(*args, **kwargs):
                entered.set()
                release.wait(3)
                return fn(*args, **kwargs)
            return run

        self.spawn.side_effect = pause(subprocess.Popen)
        self.manager._kill_group = pause(self.manager._kill_group)
        with ThreadPoolExecutor(1) as pool:
            for operation, state in ((self.req, "starting"), (self.manager.tick, "stopping")):
                entered.clear()
                release.clear()
                task = pool.submit(operation)
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(self.status()["state"], state)
                finally:
                    release.set()
                task.result()
                self.now += 10
        self.assertEqual(self.status()["state"], "stopped")

    def test_bad_response_fails_closed_and_backs_off(self):
        self.start(PEER.replace("reply(ping, {})", "print('private-fixture', flush=True)"))
        self.assertEqual(self.req()[0], 503)
        st = self.status()
        self.assertEqual((st["state"], st["pid"], st["active"]), ("failed", None, 0))
        self.assertEqual(self.req()[0], 503)
        self.spawn.assert_called_once()
        self.now += 1
        self.assertEqual(self.req()[1]["retry_after"], 2)

    def test_oversized_and_mismatched_responses_are_rejected(self):
        for response in ("print('x' * 65537, flush=True)",
                         "reply({'id': ping['id'] + 1}, {})"):
            with self.subTest(response=response):
                mgr = lazy_mcp.LazyMcpManager()
                self.addCleanup(mgr.close)
                mgr.register("local", [sys.executable, "-u", "-c",
                                       PEER.replace("reply(ping, {})", response)])
                with self.assertRaises(lazy_mcp.LazyMcpError):
                    mgr.ping("local")
                st = mgr.status()["servers"][0]
                self.assertEqual((st["state"], st["pid"]), ("failed", None))

    def test_silent_child_times_out_and_is_reaped(self):
        self.start("import time; time.sleep(30)")
        with self.assertRaises(lazy_mcp.LazyMcpError):
            self.manager.ping("local", timeout=0.1)
        self.assertEqual(self.status()["state"], "failed")
        self.assertIsNone(self.status()["pid"])

    def test_shutdown_drains_active_lease_and_fences_late_handlers(self):
        self.start()
        with self.manager.acquire("local") as proc:
            self.server.shutdown()
            self.assertTrue(self.manager._closed.wait(2))
            self.assertIsNone(proc.poll())
            with self.assertRaises(lazy_mcp.LazyMcpError):
                self.manager.ping("local")
        self.shutdown()
        self.assertIsNotNone(proc.poll())
        self.spawn.assert_called_once()
