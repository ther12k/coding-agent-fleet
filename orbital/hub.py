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
        with self.lock, self.db:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.executescript("""
            CREATE TABLE IF NOT EXISTS nodes(
              node_id TEXT PRIMARY KEY, lease_epoch INTEGER NOT NULL,
              holder TEXT NOT NULL, leased_at REAL NOT NULL,
              heartbeat_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS sessions(
              session_id TEXT PRIMARY KEY, node_id TEXT NOT NULL,
              lease_epoch INTEGER NOT NULL, state TEXT NOT NULL,
              updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS in_flight(
              session_id TEXT NOT NULL, lease_epoch INTEGER NOT NULL,
              admitted_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS audit(
              id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
              actor TEXT NOT NULL, action TEXT NOT NULL, node_id TEXT,
              session_id TEXT, lease_epoch INTEGER, ok INTEGER NOT NULL,
              detail TEXT NOT NULL);
            """)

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
        stall; same holder renewing a live lease keeps its epoch."""
        if not NODE_RE.match(node_id or "") or not holder:
            raise HubError(400, "bad lease request")
        with self.lock, self.db:
            row = self._node(node_id); t = self.now()
            if row is None:
                epoch = 1
                self.db.execute("INSERT INTO nodes VALUES(?,?,?,?,?)",
                                (node_id, epoch, holder, t, t))
            elif row["holder"] == holder and t - row["heartbeat_at"] <= STALL_AFTER:
                epoch = row["lease_epoch"]
                self.db.execute("UPDATE nodes SET heartbeat_at=? WHERE node_id=?",
                                (t, node_id))
            else:  # takeover or re-lease after stall: fence old holder
                epoch = row["lease_epoch"] + 1
                self.db.execute(
                    "UPDATE nodes SET lease_epoch=?,holder=?,leased_at=?,heartbeat_at=?"
                    " WHERE node_id=?", (epoch, holder, t, t, node_id))
            self._audit(holder, "lease", node_id, None, epoch, True, "leased")
            return {"node_id": node_id, "lease_epoch": epoch, "holder": holder}

    def heartbeat(self, node_id, holder, epoch):
        with self.lock:
            row = self._node(node_id)
            if row is None:
                raise HubError(404, "unknown node")
            if row["holder"] != holder or row["lease_epoch"] != epoch:
                # Audit in its own transaction: raising inside `with self.db`
                # would roll the audit row back.
                with self.db:
                    self._audit(holder, "heartbeat", node_id, None, epoch,
                                False, "fenced")
                raise HubError(409, "fenced: stale lease_epoch")
            t = self.now()  # one sample: validate and persist the same t
            if t - row["heartbeat_at"] > STALL_AFTER:
                # A late heartbeat must not revive a STALLED node under the
                # same epoch: the holder must re-lease (epoch increments),
                # so commands queued against the old epoch stay fenced.
                with self.db:
                    self._audit(holder, "heartbeat", node_id, None, epoch,
                                False, "stalled: re-lease required")
                raise HubError(409, "stalled: re-lease required")
            with self.db:
                self.db.execute(
                    "UPDATE nodes SET heartbeat_at=? WHERE node_id=?",
                    (t, node_id))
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

    def command(self, actor, action, node_id, epoch, session_id=None, text=None):
        if action not in ACTIONS:
            raise HubError(400, "bad action")
        if session_id is not None and not SESSION_RE.match(session_id):
            raise HubError(400, "bad session_id")
        if action == "send" and not (text and isinstance(text, str)):
            raise HubError(400, "send requires text")
        sid = session_id or ("s-" + uuid.uuid4().hex[:16])
        # Serialize dispatch-through-commit per session (not the global
        # lock): same-session commands cannot persist state out of order,
        # while other sessions and heartbeat/lease stay responsive.
        slock = self._session_lock(sid)
        try:
            with slock:
                return self._command_locked(actor, action, node_id, epoch,
                                            sid, text)
        finally:
            self._session_unlock(sid)

    def _command_locked(self, actor, action, node_id, epoch, sid, text):
        with self.lock:
            row = self._node(node_id)
            if row is None:
                raise HubError(404, "unknown node")
            # Fencing + stall checks BEFORE touching the adapter.
            if row["lease_epoch"] != epoch:
                with self.db:
                    self._audit(actor, action, node_id, sid, epoch,
                                False, "fenced: stale lease_epoch")
                raise HubError(409, "fenced: stale lease_epoch")
            if self.now() - row["heartbeat_at"] > STALL_AFTER:
                with self.db:
                    self._audit(actor, action, node_id, sid, epoch,
                                False, "node STALLED")
                raise HubError(503, "node STALLED: heartbeat older than 30s")
        # Adapter call OUTSIDE the global lock: it may wait up to 300s.
        # The epoch is passed to the adapter so the executor enforces
        # fencing at the point of mutation, not only hub-side.
        try:
            result = self.adapter(action, node_id, sid, text, epoch)
        except Exception as e:  # adapter failure: honest, audited
            with self.lock:
                row = self._node(node_id)
                if row is None or row["lease_epoch"] != epoch:
                    with self.db:
                        self._audit(actor, action, node_id, sid, epoch, False,
                                    "fenced during adapter call")
                    raise HubError(409,
                                   "fenced: lease changed during adapter call")
                with self.db:
                    self._audit(actor, action, node_id, sid, epoch, False,
                                f"adapter error: {type(e).__name__}")
            raise HubError(502, f"adapter error: {type(e).__name__}")
        with self.lock:
            # Re-validate fencing after the adapter wait: a takeover or
            # re-lease during the call fences this result — it is not
            # persisted as session state under the stale epoch.
            row = self._node(node_id)
            if row is None or row["lease_epoch"] != epoch:
                with self.db:
                    self._audit(actor, action, node_id, sid, epoch, False,
                                "fenced during adapter call")
                raise HubError(409, "fenced: lease changed during adapter call")
            state = {"start": "idle", "send": "idle", "status": None,
                     "stop": "closed", "resume": "idle"}[action]
            with self.db:
                if state is not None:
                    self.db.execute(
                        "INSERT INTO sessions VALUES(?,?,?,?,?)"
                        " ON CONFLICT(session_id) DO UPDATE SET state=excluded.state,"
                        " lease_epoch=excluded.lease_epoch, updated_at=excluded.updated_at",
                        (sid, node_id, epoch, state, self.now()))
                self._audit(actor, action, node_id, sid, epoch, True, "ok")
            return {"session_id": sid, "action": action, "result": result}

    def audit_tail(self, limit=50):
        with self.lock:
            rows = self.db.execute(
                "SELECT ts,actor,action,node_id,session_id,lease_epoch,ok,detail"
                " FROM audit ORDER BY id DESC LIMIT ?", (max(1, min(limit, 500)),))
            return [dict(r) for r in rows]
