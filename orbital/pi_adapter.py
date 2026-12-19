#!/usr/bin/env python3
"""Pi node adapter: hub action -> ACP session manager (ACP-over-SSH route).
Usage: pi_adapter.py <start|send|status|stop|resume> <session> [text]
Env: ORBITAL_ACP_SESSION (path to acp_session.py), ORBITAL_ACP_REGISTRY,
ORBITAL_PI_AGENT (default pi-laptop), ORBITAL_PI_CWD, ORBITAL_PI_MODEL.
Permission deny always. No shell; argv list only."""
import os, subprocess, sys

def main():
    action, sid = sys.argv[1], sys.argv[2]
    text = sys.argv[3] if len(sys.argv) > 3 else None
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
