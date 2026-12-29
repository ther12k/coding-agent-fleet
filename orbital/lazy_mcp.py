"""Lazy MCP server lifecycle for ORBITAL (T3 Code 0.1.18 lazy-start borrow).

Registering a server spawns nothing. The child process starts on first
use (``acquire()`` or ``ensure_started()``), concurrent start is single-flight, idle
servers are reaped, and spawn failures back off exponentially with honest
state. This module never enables the executor and has no autostart path:
import and registration are side-effect free, so idle memory stays at zero
child processes until real use.

Tray/background persistence: ORBITAL runs headless under systemd on Oracle,
so there is no tray. Background persistence is the systemd unit itself; on
restart every MCP server returns to ``stopped`` and lazy-starts again on
first use, which is the desired idle state.
"""
import contextlib
import json
import math
import os
import select
import signal
import subprocess
import threading
import time


class LazyMcpError(Exception):
    def __init__(self, msg, retry_after=None):
        super().__init__(msg)
        self.retry_after = retry_after


class UnknownMcpServer(LazyMcpError):
    pass


class McpCleanupError(LazyMcpError):
    def __init__(self, names):
        self.names = tuple(names)
        super().__init__(f"MCP cleanup unproven for {len(names)} server(s)")


def _invalid_constant(value):
    raise ValueError("non-JSON numeric constant")


class _PingSession:
    """One serialized, line-delimited JSON-RPC session per child generation."""
    versions = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

    def __init__(self, proc):
        self.reader = proc.stdout.fileno()
        self.writer = proc.stdin.fileno()
        os.set_blocking(self.reader, False)
        os.set_blocking(self.writer, False)
        self.pending = bytearray()
        self.request_id = 0

    def _wait(self, fd, event):
        poll = select.poll()
        poll.register(fd, event)
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or not poll.poll(math.ceil(remaining * 1000)):
            raise TimeoutError

    def _send(self, **message):
        data = json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n"
        while data:
            self._wait(self.writer, select.POLLOUT)
            data = data[os.write(self.writer, data):]

    def _request(self, method, params):
        self.request_id += 1
        self._send(id=self.request_id, method=method, params=params)
        while True:
            while b"\n" not in self.pending:
                self._wait(self.reader, select.POLLIN)
                chunk = os.read(self.reader, 4096)
                self.budget -= len(chunk)
                if not chunk or self.budget < 0:
                    raise ValueError
                self.pending.extend(chunk)
            line, _, self.pending = self.pending.partition(b"\n")
            msg = json.loads(line.decode("utf-8"), parse_constant=_invalid_constant)
            if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
                raise ValueError
            if "id" not in msg and isinstance(msg.get("method"), str):
                continue  # Ignore notifications; never invoke a tool.
            if (type(msg.get("id")) is not int or msg["id"] != self.request_id
                    or "error" in msg or "method" in msg
                    or not isinstance(msg.get("result"), dict)):
                raise ValueError
            return msg["result"]

    def ping(self, timeout):
        self.deadline = time.monotonic() + timeout
        self.budget = 65536
        if not self.request_id:
            result = self._request("initialize", {
                "protocolVersion": self.versions[0], "capabilities": {},
                "clientInfo": {"name": "orbital", "version": "1"},
            })
            info = result.get("serverInfo")
            if (result.get("protocolVersion") not in self.versions
                    or not isinstance(result.get("capabilities"), dict)
                    or not isinstance(info, dict)
                    or not all(isinstance(info.get(k), str)
                               for k in ("name", "version"))):
                raise ValueError
            self._send(method="notifications/initialized")
        self._request("ping", {})


def _rss_bytes(pid):
    try:
        with open(f"/proc/{int(pid)}/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


class _Server:
    __slots__ = ("name", "argv", "idle_timeout", "lock", "proc", "state",
                 "started_at", "last_used", "spawn_count", "failures",
                 "backoff_until", "pending_retry", "last_error", "active",
                 "io", "session")

    def __init__(self, name, argv, idle_timeout):
        self.name = name
        self.argv = argv
        self.idle_timeout = idle_timeout
        self.lock = threading.Condition()
        self.io = threading.Lock()
        self.session = None
        self.proc = None
        self.state = "stopped"
        self.started_at = None
        self.last_used = None
        self.spawn_count = 0
        self.failures = 0
        self.backoff_until = 0.0
        self.pending_retry = None
        self.last_error = None
        self.active = 0

    def wait_stable(self):
        self.lock.wait_for(lambda: self.state not in ("starting", "stopping"))

    @contextlib.contextmanager
    def during_transition(self):
        # The caller has already reserved starting/stopping under this
        # condition. Keep status readable while the OS call runs.
        self.lock.release()
        try:
            yield
        finally:
            self.lock.acquire()
            # Fail closed even if an unexpected OS exception escapes. On
            # success the caller commits the final state under this lock.
            self.state = "failed"
            self.lock.notify_all()


class LazyMcpManager:
    def __init__(self, clock=time.monotonic, popen=subprocess.Popen,
                 backoff_base=1.0, backoff_cap=60.0, term_grace=3.0,
                 killpg=os.killpg):
        self._clock = clock
        self._popen = popen
        self._backoff_base = backoff_base
        self._backoff_cap = backoff_cap
        self._term_grace = term_grace
        self._killpg = killpg
        self._servers = {}
        self._mu = threading.Lock()
        self._admission = threading.Lock()
        self._closed = threading.Event()

    def register(self, name, argv, idle_timeout=300.0):
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name required")
        if (not isinstance(argv, (list, tuple)) or not argv
                or not all(isinstance(a, str) and a and "\0" not in a for a in argv)):
            raise ValueError("argv must be a non-empty list of strings")
        if idle_timeout is not None and (
                type(idle_timeout) not in (int, float)
                or not math.isfinite(idle_timeout) or idle_timeout <= 0):
            raise ValueError("idle_timeout must be positive or None")
        with self._mu:
            if name in self._servers:
                raise ValueError(f"duplicate MCP server: {name}")
            self._servers[name] = _Server(name, list(argv), idle_timeout)
        return name

    def _get(self, name):
        with self._mu:
            srv = self._servers.get(name)
        if srv is None:
            raise UnknownMcpServer("unknown MCP server")
        return srv

    def _alive(self, srv):
        return srv.proc is not None and srv.proc.poll() is None

    def _process_state(self, srv, alive):
        if srv.state == "running" and not alive:
            return "stopping" if self._group_alive(srv.proc.pid) else "stopped"
        return srv.state

    def ensure_started(self, name):
        """First use spawns; later use reuses. Returns the child process."""
        srv = self._get(name)
        with srv.lock:  # single-flight: concurrent first use spawns once
            proc = self._ensure_started_locked(srv)
            srv.failures = 0
            return proc

    def _failure(self, srv, reason):
        srv.failures += 1
        srv.state = "failed"
        srv.last_error = reason
        delay = min(self._backoff_cap,
                    self._backoff_base * (2 ** min(srv.failures - 1, 60)))
        if srv.proc is not None:
            # The owner, not the HTTP handler, reaps failed sessions. Start
            # the full retry window only after the old group is proven gone.
            srv.pending_retry = delay
        else:
            srv.backoff_until = self._clock() + delay
        return LazyMcpError(reason, retry_after=delay)

    def _ensure_started_locked(self, srv):
        # Join an in-flight start, never queue a replacement behind cleanup.
        srv.lock.wait_for(lambda: srv.state != "starting")
        if self._closed.is_set():
            raise LazyMcpError("MCP shutting down")
        state = self._process_state(srv, self._alive(srv))
        if srv.proc is not None and state in ("failed", "stopping"):
            raise LazyMcpError("MCP cleanup pending",
                               retry_after=srv.pending_retry or self._backoff_base)
        now = self._clock()
        if now < srv.backoff_until:
            raise LazyMcpError("MCP in backoff", retry_after=srv.backoff_until - now)
        if state == "running":
            srv.last_used = now
            return srv.proc
        if srv.proc is not None:  # exited leader, no remaining group
            if srv.active or not self._terminate(srv):
                raise LazyMcpError("MCP cleanup pending", retry_after=self._backoff_base)
        # Recheck after old-generation cleanup. Only reserve this server's
        # start under the shutdown fence; close() drains reserved starts and
        # acquire() checks the fence again before handing out a lease.
        with self._admission:
            if self._closed.is_set():
                raise LazyMcpError("MCP shutting down")
            srv.state = "starting"
        try:
            with srv.during_transition():
                proc = self._popen(
                    srv.argv, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    env={"PATH": os.environ.get("PATH", os.defpath)},
                    start_new_session=True)
        except (OSError, ValueError) as exc:
            raise self._failure(srv, f"spawn failed: {exc.__class__.__name__}")
        srv.proc = proc
        srv.state = "running"
        srv.started_at = srv.last_used = self._clock()
        srv.spawn_count += 1
        srv.backoff_until = 0.0
        srv.last_error = None
        return proc

    def touch(self, name):
        srv = self._get(name)
        with srv.lock:
            if self._alive(srv):
                srv.last_used = self._clock()

    def acquire(self, name):
        """Active-use lease: reap never kills a server in use, however
        long the operation runs. Release refreshes the idle clock."""
        srv = self._get(name)

        @contextlib.contextmanager
        def lease():
            # Spawn/reuse + active reservation in ONE lock transaction:
            # no tick can reap between start and reservation.
            with srv.lock:
                proc = self._ensure_started_locked(srv)
                with self._admission:
                    if self._closed.is_set():
                        raise LazyMcpError("MCP shutting down")
                    srv.active += 1
            try:
                yield proc
            finally:
                with srv.lock:
                    srv.active -= 1
                    if srv.state == "running" and self._alive(srv):
                        srv.failures = 0
                        srv.last_used = self._clock()
                    srv.lock.notify_all()
        return lease()

    def ping(self, name, timeout=3.0):
        srv = self._get(name)
        if not srv.io.acquire(blocking=False):
            raise LazyMcpError("MCP busy")
        try:
            with self.acquire(name) as proc:
                try:
                    session = srv.session or _PingSession(proc)
                    session.ping(timeout)
                except (OSError, ValueError, RecursionError):
                    with srv.lock:
                        raise self._failure(srv, "MCP ping failed") from None
                with srv.lock:
                    srv.session = session
        finally:
            srv.io.release()

    def tick(self):
        """Explicit lifecycle housekeeping (owned worker calls this;
        read paths never reap)."""
        return self.reap_idle()

    def _group_alive(self, pid):
        try:
            self._killpg(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except OSError:
            return True  # Unknown is not proof of cleanup.

    def _terminate(self, srv):
        """Kill whole process group; ownership kept until cleanup proven.
        Returns True only when leader and group are gone."""
        if srv.proc is None:
            srv.state = "stopped"
            return True
        srv.session = None
        srv.state = "stopping"
        with srv.during_transition():
            gone = self._kill_group(srv.proc)
        if gone:
            srv.proc = None
            srv.state = "stopped"
            srv.started_at = None
            if srv.pending_retry is not None:
                srv.backoff_until = self._clock() + srv.pending_retry
                srv.pending_retry = None
                srv.state = "failed"
            return True
        srv.state = "failed"
        srv.last_error = "cleanup unproven: process group still alive"
        return False

    def _kill_group(self, proc):
        for pipe in (getattr(proc, "stdin", None),
                     getattr(proc, "stdout", None)):
            try:
                if pipe:
                    pipe.close()
            except OSError:
                pass
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if proc.poll() is None or self._group_alive(proc.pid):
                try:
                    self._killpg(proc.pid, sig)
                except (OSError, ProcessLookupError):
                    if proc.poll() is None:
                        try:
                            proc.terminate() if sig == signal.SIGTERM \
                                else proc.kill()
                        except OSError:
                            pass
            try:
                proc.wait(timeout=self._term_grace)
            except subprocess.TimeoutExpired:
                continue
            if not self._group_alive(proc.pid):
                return True
            # Leader gone but helpers remain: brief settle, then escalate.
            deadline = time.monotonic() + self._term_grace
            while time.monotonic() < deadline:
                if not self._group_alive(proc.pid):
                    return True
                time.sleep(0.02)
        return False

    def stop(self, name):
        srv = self._get(name)
        with srv.lock:
            srv.wait_stable()
            if srv.active:
                raise LazyMcpError("MCP busy")
            self._terminate(srv)

    def reap_idle(self):
        """Stop servers idle past their timeout. Returns reaped names."""
        now = self._clock()
        reaped = []
        with self._mu:
            servers = list(self._servers.values())
        for srv in servers:
            with srv.lock:
                if (srv.active or srv.proc is None
                        or srv.state in ("starting", "stopping")):
                    continue
                if (srv.state == "failed" or not self._alive(srv)
                        or (srv.idle_timeout is not None
                            and now - srv.last_used >= srv.idle_timeout)):
                    if self._terminate(srv):
                        reaped.append(srv.name)
        return reaped

    def close(self):
        """Fence late HTTP handlers and drain existing leases before teardown."""
        with self._admission:
            self._closed.set()
        self.stop_all()

    def stop_all(self):
        with self._mu:
            servers = list(self._servers.values())
        failed = []
        for srv in servers:
            with srv.lock:
                srv.lock.wait_for(lambda: not srv.active and
                                  srv.state not in ("starting", "stopping"))
                if not self._terminate(srv):
                    failed.append(srv.name)
        if failed:
            raise McpCleanupError(failed)

    def status(self):
        """Names/state only — argv and env are never projected."""
        now = self._clock()
        out = []
        with self._mu:
            servers = list(self._servers.values())
        for srv in servers:
            with srv.lock:
                alive = self._alive(srv)
                state = self._process_state(srv, alive)
                if state == "running" and srv.io.locked() and srv.session is None:
                    state = "starting"  # first stdio handshake still unproven
                out.append({
                    "name": srv.name,
                    "state": state,
                    "pid": srv.proc.pid if alive else None,
                    "spawn_count": srv.spawn_count,
                    "failures": srv.failures,
                    "idle_seconds": (round(max(0, now - srv.last_used), 1)
                                     if alive and not srv.active
                                     else None),
                    "idle_timeout": srv.idle_timeout,
                    "rss_bytes": _rss_bytes(srv.proc.pid) if alive else None,
                    "cleanup_pending": (srv.proc is not None
                                        and state in ("failed", "stopping")),
                    "backoff_seconds": (round(srv.backoff_until - now, 1)
                                        if now < srv.backoff_until else 0),
                    "last_error": srv.last_error, "active": srv.active,
                })
        return {"servers": out,
                "running": sum(1 for s in out if s["state"] == "running")}
