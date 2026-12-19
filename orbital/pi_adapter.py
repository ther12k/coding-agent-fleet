#!/usr/bin/env python3
"""Pi node adapter: hub action -> ACP session manager (ACP-over-SSH route).
Usage: pi_adapter.py <start|send|status|stop|resume> <session> [text] [epoch]
Env: ORBITAL_ACP_SESSION (path to acp_session.py), ORBITAL_ACP_REGISTRY,
ORBITAL_PI_AGENT (default pi-laptop), ORBITAL_PI_CWD, ORBITAL_PI_MODEL,
ORBITAL_NODE + ORBITAL_HUB_DB (executor-side fencing: epoch is checked
against the hub store at the point of mutation; mismatch/unreadable
fails closed before any ACP call).
Permission deny always. No shell; argv list only."""
import os, sqlite3, subprocess, sys

def _admit(sid, epoch):
    """Shared fencing authority: epoch check + in-flight registration in
    one BEGIN IMMEDIATE transaction, serialized against lease takeover
    (same SQLite store). Either admission commits before takeover (the
    command was dispatched under the then-current epoch) or it sees the
    new epoch and is fenced before any ACP effect. Returns a cleanup
    callable, or None when fenced/unreadable (fail closed)."""
    db, node = os.environ.get("ORBITAL_HUB_DB"), os.environ.get("ORBITAL_NODE")
    if not db or not node:
        return None
    try:
        con = sqlite3.connect(db, timeout=5)
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT lease_epoch FROM nodes WHERE node_id=?",
                          (node,)).fetchone()
        if row is None or row[0] != epoch:
            con.rollback(); con.close(); return None
        con.execute("CREATE TABLE IF NOT EXISTS in_flight("
                    "session_id TEXT NOT NULL, lease_epoch INTEGER NOT NULL,"
                    " admitted_at REAL NOT NULL)")
        cur = con.execute(
            "INSERT INTO in_flight VALUES(?,?,strftime('%s','now'))",
            (sid, epoch))
        rowid = cur.lastrowid
        con.commit()
    except Exception:
        return None
    def cleanup():
        try:
            con.execute("DELETE FROM in_flight WHERE rowid=?", (rowid,))
            con.commit(); con.close()
        except Exception:
            pass
    return cleanup

def main():
    action, sid = sys.argv[1], sys.argv[2]
    text = sys.argv[3] if len(sys.argv) > 3 and sys.argv[3] else None
    if len(sys.argv) <= 4:
        print("epoch required", file=sys.stderr); return 9
    try:
        epoch = int(sys.argv[4])
    except ValueError:
        print("bad epoch", file=sys.stderr); return 9
    if action not in ("start", "send", "status", "stop", "resume"):
        print("bad action", file=sys.stderr); return 2
    cleanup = _admit(sid, epoch)
    if cleanup is None:
        print("fenced: stale lease_epoch", file=sys.stderr); return 9
    mgr = os.environ["ORBITAL_ACP_SESSION"]
    env = dict(os.environ)
    if os.environ.get("ORBITAL_ACP_REGISTRY"):
        env["ACP_AGENTS_JSON"] = os.environ["ORBITAL_ACP_REGISTRY"]
    agent = os.environ.get("ORBITAL_PI_AGENT", "pi-laptop")
    cwd = os.environ.get("ORBITAL_PI_CWD", "/tmp")
    model = os.environ.get("ORBITAL_PI_MODEL", "9router/nara/glm-5.3-flash-free")
    if action == "start":
        argv = [sys.executable, mgr, "start", "--name", sid, "--cwd", cwd,
                "--model", model, "--permission", "deny", "--timeout", "300", agent]
    elif action == "send":
        argv = [sys.executable, mgr, "send", "--prompt", text, "--wait",
                "--timeout", "300", sid]
    elif action == "status":
        argv = [sys.executable, mgr, "status", sid]
    elif action == "stop":
        argv = [sys.executable, mgr, "close", sid]
    elif action == "resume":
        argv = [sys.executable, mgr, "resume", sid]
    else:
        print("bad action", file=sys.stderr); return 2
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=330,
                           env=env)
    finally:
        cleanup()
    sys.stdout.write(r.stdout[-2000:]); sys.stderr.write(r.stderr[-500:])
    return r.returncode

if __name__ == "__main__":
    sys.exit(main())
