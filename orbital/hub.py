#!/usr/bin/env python3
"""ORBITAL executor hub (Slice1): one-node lease/heartbeat/fencing.

Contract (Slice0, see EXECUTOR-CONTRACT.md):
- SQLite WAL store; lease_epoch is monotonic per node and never reused.
- A node is STALLED when its last heartbeat is >30s old (derived, not stored
  as truth); commands to a stalled node fail closed.
- Every mutating command carries the lease_epoch the caller observed;
  a mismatch (stale holder after re-lease) is fenced: rejected, audited.
- start/send/status/stop/resume go through a node adapter; the hub itself
  never shells out. Adapter errors surface, never fake success.
- Every accepted/rejected command appends an audit row (no secrets).
Stdlib only. Executor stays OFF unless ORBITAL_EXECUTOR=1 (orbital.py).
"""
import json, os, re, sqlite3, threading, time, uuid

STALL_AFTER = 30  # seconds without heartbeat -> STALLED
NODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
ACTIONS = {"start", "send", "status", "stop", "resume"}


class AdapterUnknown(Exception):
    """Adapter outcome unknown (e.g. timeout): executor work may still
    be running, so the in-flight drain marker is retained until
    manually reconciled after confirmed termination."""


class HubError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg); self.code = code; self.msg = msg


class Hub:
    def __init__(self, db_path, adapter, now=time.time):
        self.adapter = adapter
        self.now = now
        self.lock = threading.Lock()
        self._session_locks = {}  # sid -> [lock, refcount]
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("BEGIN IMMEDIATE")  # schema+migration atomic
            try:
                self._schema()
                self.db.commit()
            except Exception:
                self.db.rollback(); raise

    def _schema(self):
            # executescript would implicitly commit the BEGIN IMMEDIATE
            for stmt in """
            CREATE TABLE IF NOT EXISTS nodes(
              node_id TEXT PRIMARY KEY, lease_epoch INTEGER NOT NULL,
              holder TEXT NOT NULL, leased_at REAL NOT NULL,
              heartbeat_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS sessions(
              session_id TEXT PRIMARY KEY, node_id TEXT NOT NULL,
              lease_epoch INTEGER NOT NULL, state TEXT NOT NULL,
              updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS in_flight(
              node_id TEXT, session_id TEXT NOT NULL,
              lease_epoch INTEGER NOT NULL, admitted_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS audit(
              id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
              actor TEXT NOT NULL, action TEXT NOT NULL, node_id TEXT,
              session_id TEXT, lease_epoch INTEGER, ok INTEGER NOT NULL,
              detail TEXT NOT NULL);
            """.split(";"):
                if stmt.strip():
                    self.db.execute(stmt)
            cols = [r[1] for r in
                    self.db.execute("PRAGMA table_info(in_flight)")]
            if "node_id" not in cols:  # pre-drain schema migration
                self.db.execute(
                    "ALTER TABLE in_flight ADD COLUMN node_id TEXT")
            if "op_id" not in cols:  # durable cleanup identity, not rowid
                self.db.execute(
                    "ALTER TABLE in_flight ADD COLUMN op_id TEXT")

    def _audit(self, actor, action, node_id, session_id, epoch, ok, detail):
        self.db.execute(
            "INSERT INTO audit(ts,actor,action,node_id,session_id,lease_epoch,ok,detail)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (self.now(), actor, action, node_id, session_id, epoch, int(ok),
             str(detail)[:500]))

    def _node(self, node_id):
        if not NODE_RE.match(node_id or ""):
            raise HubError(400, "bad node_id")
        row = self.db.execute("SELECT * FROM nodes WHERE node_id=?",
                              (node_id,)).fetchone()
        return row

    def lease(self, node_id, holder):
        """Acquire/renew lease. Epoch increments on holder change or after
        stall; same holder renewing a live lease keeps its epoch.
        Takeover/re-lease is refused (409 draining) while a command
        admitted under the old epoch is in flight: a new epoch is never
        issued between epoch check and executor effect. Drain check +
        epoch bump run in BEGIN IMMEDIATE, atomic vs admission on any
        Hub instance sharing the store. Age is not proof of drain: a
        stale in-flight row blocks until removed by commit/cleanup or
        manually cleared after confirmed executor termination."""
        if not isinstance(node_id, str) or not NODE_RE.fullmatch(node_id) \
                or not holder:
            with self.lock, self.db:
                self._audit(str(holder)[:64], "lease",
                            node_id if isinstance(node_id, str)
                            and NODE_RE.fullmatch(node_id) else None,
                            None, None, False, "bad lease request")
            raise HubError(400, "bad lease request")
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                row = self._node(node_id); t = self.now()
                if row is None:
                    epoch = 1
                    self.db.execute("INSERT INTO nodes VALUES(?,?,?,?,?)",
                                    (node_id, epoch, holder, t, t))
                elif row["holder"] == holder and \
                        t - row["heartbeat_at"] <= STALL_AFTER:
                    epoch = row["lease_epoch"]
                    self.db.execute(
                        "UPDATE nodes SET heartbeat_at=? WHERE node_id=?",
                        (t, node_id))
                else:
                    busy = self.db.execute(
                        "SELECT COUNT(*) FROM in_flight WHERE"
                        " (node_id=? OR node_id IS NULL)",
                        (node_id,)).fetchone()[0]
                    if busy:
                        self._audit(holder, "lease", node_id, None,
                                    row["lease_epoch"], False,
                                    "draining: in-flight command")
                        self.db.commit()
                        raise HubError(
                            409, "lease draining: in-flight command under "
                            f"epoch {row['lease_epoch']}; retry after drain")
                    epoch = row["lease_epoch"] + 1
                    self.db.execute(
                        "UPDATE nodes SET lease_epoch=?,holder=?,leased_at=?,"
                        "heartbeat_at=? WHERE node_id=?",
                        (epoch, holder, t, t, node_id))
                self._audit(holder, "lease", node_id, None, epoch, True,
                            "leased")
                self.db.commit()
                return {"node_id": node_id, "lease_epoch": epoch,
                        "holder": holder}
            except Exception:
                self.db.rollback(); raise

    def heartbeat(self, node_id, holder, epoch):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                return self._heartbeat_txn(node_id, holder, epoch)
            except Exception:
                self.db.rollback(); raise

    def _heartbeat_txn(self, node_id, holder, epoch):
            row = self._node(node_id)
            if row is None:
                raise HubError(404, "unknown node")
            if row["holder"] != holder or row["lease_epoch"] != epoch:
                self._audit(holder, "heartbeat", node_id, None, epoch,
                            False, "fenced")
                self.db.commit()
                raise HubError(409, "fenced: stale lease_epoch")
            t = self.now()
            if t - row["heartbeat_at"] > STALL_AFTER:
                # Late heartbeat must not revive STALLED under same epoch.
                self._audit(holder, "heartbeat", node_id, None, epoch,
                            False, "stalled: re-lease required")
                self.db.commit()
                raise HubError(409, "stalled: re-lease required")
            # Guarded update inside the write txn; never move backwards.
            cur = self.db.execute(
                "UPDATE nodes SET heartbeat_at=MAX(heartbeat_at,?)"
                " WHERE node_id=? AND holder=? AND lease_epoch=?",
                (t, node_id, holder, epoch))
            if cur.rowcount != 1:
                self.db.rollback()
                raise HubError(409, "fenced: stale lease_epoch")
            self.db.commit()
            return {"node_id": node_id, "lease_epoch": epoch, "state": "live"}

    def node_state(self, node_id):
        with self.lock:
            row = self._node(node_id)
            if row is None:
                raise HubError(404, "unknown node")
            age = self.now() - row["heartbeat_at"]
            return {"node_id": node_id, "holder": row["holder"],
                    "lease_epoch": row["lease_epoch"],
                    "heartbeat_age_s": round(age, 3),
                    "state": "STALLED" if age > STALL_AFTER else "live"}

    def _session_lock(self, sid):
        with self.lock:
            ent = self._session_locks.get(sid)
            if ent is None:
                ent = self._session_locks[sid] = [threading.Lock(), 0]
            ent[1] += 1
            return ent[0]

    def _session_unlock(self, sid):
        with self.lock:
            ent = self._session_locks[sid]
            ent[1] -= 1
            if ent[1] == 0:
                del self._session_locks[sid]

    def _reject(self, actor, action, node_id, sid, epoch, code, msg):
        """Audit a validation rejection, sanitized metadata only."""
        safe_action = action if isinstance(action, str) \
            and action in ACTIONS else "command"
        safe_node = node_id if isinstance(node_id, str) \
            and NODE_RE.fullmatch(node_id) else None
        safe_sid = sid if isinstance(sid, str) \
            and SESSION_RE.fullmatch(sid) else None
        safe_epoch = epoch if type(epoch) is int and 1 <= epoch < 2**63 else None
        with self.lock, self.db:
            self._audit(actor, safe_action, safe_node, safe_sid,
                        safe_epoch, False, msg)
        raise HubError(code, msg)

    def command(self, actor, action, node_id, epoch, session_id=None,
                text=None):
        if not isinstance(action, str) or action not in ACTIONS:
            self._reject(actor, action, node_id, session_id, epoch,
                         400, "bad action")
        if not isinstance(node_id, str) or not NODE_RE.fullmatch(node_id):
            self._reject(actor, action, node_id, session_id, epoch,
                         400, "bad node_id")
        if session_id is not None and not (
                isinstance(session_id, str)
                and SESSION_RE.fullmatch(session_id)):
            self._reject(actor, action, node_id, session_id, epoch,
                         400, "bad session_id")
        if type(epoch) is not int or not (1 <= epoch < 2**63):
            self._reject(actor, action, node_id, session_id, epoch,
                         400, "bad lease_epoch")
        if action == "send" and not (text and isinstance(text, str)):
            self._reject(actor, action, node_id, session_id, epoch,
                         400, "send requires text")
        sid = session_id or ("s-" + uuid.uuid4().hex[:16])
        # Per-session serialization locally; shared in-flight admission
        # covers other Hub instances. Stop is close-after-completion,
        # NOT an interrupt: busy session fails fast honest 409.
        slock = self._session_lock(sid)
        try:
            if action == "stop" and not slock.acquire(blocking=False):
                self._reject(actor, action, node_id, sid, epoch, 409,
                             "session busy: stop is close-after-completion,"
                             " not interrupt; retry after in-flight op")
            if action != "stop":
                slock.acquire()
            try:
                return self._command_locked(actor, action, node_id, epoch,
                                            sid, text)
            finally:
                slock.release()
        finally:
            self._session_unlock(sid)

    def _admit(self, actor, action, node_id, epoch, sid):
        """Caller holds BEGIN IMMEDIATE. Epoch+expiry+session-busy
        checks and in-flight registration are one atomic admission;
        rejection audit commits before raising."""
        row = self._node(node_id)
        def fail(code, msg, detail=None):
            self._audit(actor, action, node_id, sid, epoch, False,
                        detail or msg)
            self.db.commit()
            raise HubError(code, msg)
        if row is None:
            fail(404, "unknown node")
        if row["lease_epoch"] != epoch:
            fail(409, "fenced: stale lease_epoch")
        if self.now() - row["heartbeat_at"] > STALL_AFTER:
            fail(503, "node STALLED: heartbeat older than 30s",
                 "node STALLED")
        owner = self.db.execute(
            "SELECT node_id FROM sessions WHERE session_id=?",
            (sid,)).fetchone()
        if owner is not None and owner[0] != node_id:
            fail(409, "session belongs to another node")
        busy = self.db.execute(
            "SELECT COUNT(*) FROM in_flight WHERE session_id=?",
            (sid,)).fetchone()[0]
        if busy:
            fail(409, "session busy: stop is close-after-completion,"
                      " not interrupt; retry after in-flight op"
                 if action == "stop" else
                 "session busy: in-flight op on another hub instance")
        op_id = uuid.uuid4().hex
        self.db.execute(
            "INSERT INTO in_flight(node_id,session_id,lease_epoch,"
            "admitted_at,op_id) VALUES(?,?,?,?,?)",
            (node_id, sid, epoch, self.now(), op_id))
        return op_id

    def _command_locked(self, actor, action, node_id, epoch, sid, text):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                flight_id = self._admit(actor, action, node_id, epoch, sid)
            except Exception:
                self.db.rollback(); raise
            self.db.commit()
        # Adapter outside the lock (may wait 300s); in-flight row ends
        # the drain window when removed at commit/finally.
        retain = False
        try:
            try:
                result = self.adapter(action, node_id, sid, text, epoch)
            except AdapterUnknown as e:
                retain = True  # outcome unknown: drain marker stays
                with self.lock, self.db:
                    self._audit(actor, action, node_id, sid, epoch, False,
                                "adapter outcome unknown: drain retained")
                raise HubError(502, "adapter outcome unknown: "
                               "drain retained until reconciled")
            except Exception as e:
                with self.lock:
                    row = self._node(node_id)
                    fenced = row is None or row["lease_epoch"] != epoch
                    with self.db:
                        self._audit(actor, action, node_id, sid, epoch,
                                    False,
                                    "fenced during adapter call" if fenced
                                    else f"adapter error: {type(e).__name__}")
                if fenced:
                    raise HubError(
                        409, "fenced: lease changed during adapter call")
                raise HubError(502, f"adapter error: {type(e).__name__}")
            with self.lock:
                # Commit eligibility inside the write txn, re-read after
                # acquiring it: epoch match AND lease not expired during
                # the wait (expiry alone discards the result).
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    row = self._node(node_id)
                    if row is None or row["lease_epoch"] != epoch:
                        self._audit(actor, action, node_id, sid, epoch,
                                    False, "fenced during adapter call")
                        self.db.commit()
                        raise HubError(
                            409, "fenced: lease changed during adapter call")
                    if self.now() - row["heartbeat_at"] > STALL_AFTER:
                        self._audit(actor, action, node_id, sid, epoch,
                                    False,
                                    "lease expired during adapter call")
                        self.db.commit()
                        raise HubError(
                            503, "lease expired during adapter call: "
                            "result discarded, re-lease required")
                    state = {"start": "idle", "send": "idle", "status": None,
                             "stop": "closed", "resume": "idle"}[action]
                    if state is not None:
                        self.db.execute(
                            "INSERT INTO sessions VALUES(?,?,?,?,?)"
                            " ON CONFLICT(session_id) DO UPDATE SET"
                            " state=excluded.state,"
                            " lease_epoch=excluded.lease_epoch,"
                            " updated_at=excluded.updated_at",
                            (sid, node_id, epoch, state, self.now()))
                    self._audit(actor, action, node_id, sid, epoch, True,
                                "ok")
                    self.db.commit()
                except Exception:
                    self.db.rollback(); raise
            return {"session_id": sid, "action": action, "result": result}
        finally:
            if not retain:
                with self.lock, self.db:
                    self.db.execute("DELETE FROM in_flight WHERE op_id=?",
                                    (flight_id,))

    def audit_tail(self, limit=50):
        with self.lock:
            rows = self.db.execute(
                "SELECT ts,actor,action,node_id,session_id,lease_epoch,ok,detail"
                " FROM audit ORDER BY id DESC LIMIT ?", (max(1, min(limit, 500)),))
            return [dict(r) for r in rows]
