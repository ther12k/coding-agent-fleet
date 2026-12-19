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

def _fenced(epoch):
    db, node = os.environ.get("ORBITAL_HUB_DB"), os.environ.get("ORBITAL_NODE")
    if not db or not node:
        return True
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        row = con.execute("SELECT lease_epoch FROM nodes WHERE node_id=?",
                          (node,)).fetchone()
        con.close()
    except Exception:
        return True
    return row is None or row[0] != epoch

def main():
    action, sid = sys.argv[1], sys.argv[2]
    text = sys.argv[3] if len(sys.argv) > 3 and sys.argv[3] else None
    if len(sys.argv) > 4:
        try:
            epoch = int(sys.argv[4])
        except ValueError:
            print("bad epoch", file=sys.stderr); return 9
        if _fenced(epoch):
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
    r = subprocess.run(argv, capture_output=True, text=True, timeout=330, env=env)
    sys.stdout.write(r.stdout[-2000:]); sys.stderr.write(r.stderr[-500:])
    return r.returncode

if __name__ == "__main__":
    sys.exit(main())
