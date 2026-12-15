#!/usr/bin/env python3
"""ORBITAL feed collector (VM, scheduler fallback 15m).
Kumpulkan PR terbuka nyata via gh, POST ke Oracle /hook (Bearer dari hook.env 600).
Tidak realtime, tidak invent data: skor Dot/Gemini hanya dari scores.json lokal bila ada."""
import json, os, subprocess, sys, time
BASE = os.path.dirname(os.path.abspath(__file__))
# Config via env only (no environment-specific defaults in repo):
# ORBITAL_REPOS='[["Name","owner/repo"],...]'  ORBITAL_SSH_TARGET=user@host
# ORBITAL_SSH_KEY / ORBITAL_SSH_KNOWN_HOSTS / ORBITAL_SSH_PROXY (optional)
def _repos():
    try:
        r = json.loads(os.environ.get("ORBITAL_REPOS", "[]"))
        return [(str(a), str(b)) for a, b in r]
    except Exception:
        return []
REPOS = _repos()

def gh_prs(repo):
    r = subprocess.run(["gh", "pr", "list", "--repo", repo, "--state", "open", "--limit", "10",
                        "--json", "number,title,headRefName,headRefOid,additions,deletions,url,updatedAt,statusCheckRollup"],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return None
    return json.loads(r.stdout or "[]")

def ci_status(pr):
    """Missing/neutral/skipped checks are never a pass; pass needs >=1 SUCCESS."""
    checks = pr.get("statusCheckRollup") or []
    if not checks:
        return "offline", "CI observed checks: missing — tidak ada checks (bukan pass)"
    states = [str(c.get("conclusion") or c.get("state") or c.get("status") or "").upper() for c in checks]
    if any(s in ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED") for s in states):
        return "failed", "CI observed checks: gagal"
    if any(s in ("PENDING", "QUEUED", "IN_PROGRESS", "EXPECTED", "") for s in states):
        return "running", "CI observed checks: berjalan"
    if "SUCCESS" in states and all(s in ("SUCCESS", "NEUTRAL", "SKIPPED") for s in states):
        extra = " (+neutral/skipped)" if any(s in ("NEUTRAL", "SKIPPED") for s in states) else ""
        return "passed", "CI observed checks: SUCCESS exact-head (required checks belum terverifikasi)" + extra
    return "pending", "CI observed checks: neutral/skipped saja — bukan pass"

def reviewer_gates(name, repo, pr, sc):
    """Structured SHA-bound reviewer results from scores.json.
    scores.json key: "owner/repo#PR@full-sha", value {"Dot": 82} or
    {"Dot": {"score": 82}}. Anything else is ignored, never parsed
    from free text."""
    out = []
    if not isinstance(sc, dict):
        return out
    for reviewer, v in sc.items():
        score = v.get("score") if isinstance(v, dict) else v
        if not (isinstance(reviewer, str) and reviewer and len(reviewer) <= 40):
            continue
        if not (isinstance(score, int) and not isinstance(score, bool) and 0 <= score <= 100):
            continue
        out.append({"name": f"{name} #{pr['number']} {reviewer}",
                    "status": "passed" if score >= 90 else "pending",
                    "note": f"{reviewer} review terikat head {pr['headRefOid'][:7]} · gate ≥90",
                    "repo": repo, "pr": pr["number"], "sha": pr["headRefOid"],
                    "reviewer": reviewer, "score": score})
    return out

def main():
    scores = {}
    try:
        scores = json.load(open(os.path.join(BASE, "scores.json")))
    except Exception:
        pass
    projects, gates, transcript, approval, total = [], [], [], None, 0
    for name, repo in REPOS:
        prs = gh_prs(repo)
        if prs is None:
            projects.append({"name": name, "thread": repo, "status": "stale",
                             "note": "gh gagal dibaca saat collect"})
            continue
        total += len(prs)
        if not prs:
            projects.append({"name": name, "thread": repo, "status": "passed",
                             "note": "0 PR terbuka"})
        for pr in prs:
            st, ci = ci_status(pr)
            key = f"{repo}#{pr['number']}@{pr['headRefOid']}"  # skor terikat full SHA
            sc = scores.get(key, {})
            note = f"PR #{pr['number']} {pr['title']} · {ci}"
            projects.append({"name": name, "thread": pr["headRefName"], "status": st,
                             "note": note, "repo": repo, "pr": pr["number"],
                             "sha": pr["headRefOid"], "url": pr["url"]})
            gates.append({"name": f"{name} #{pr['number']} CI", "status": st,
                          "note": f"{ci} · head {pr['headRefOid'][:7]}", "repo": repo,
                          "pr": pr["number"], "sha": pr["headRefOid"]})
            gates.extend(reviewer_gates(name, repo, pr, sc))
            transcript.append(f"[{name}] PR #{pr['number']} {pr['title']} — {pr['headRefName']} @ {pr['headRefOid'][:7]} (+{pr['additions']}/-{pr['deletions']}) {ci} {pr['url']}")
            if approval is None:
                approval = {"repo": repo, "pr": pr["number"], "branch": pr["headRefName"], "sha": pr["headRefOid"],
                            "additions": pr["additions"], "deletions": pr["deletions"], "action": "MERGE-GATE",
                            "note": f"PR #{pr['number']} {pr['title']} · {ci} · record-only, gate Dot ≥90 + Rizky tetap berlaku"}
    if approval is None:
        approval = None  # tidak ada PR = tidak ada approval menunggu
        transcript.append("Tidak ada PR terbuka di repo terpantau saat collect terakhir.")
    feed = {"projects": projects, "gates": gates, "approval": approval,
            "transcript": transcript[:30], "pr_total": total, "collected_at": int(time.time())}
    token = ""
    for line in open(os.path.join(BASE, "hook.env")):
        if line.startswith("ORBITAL_HOOK_TOKEN="):
            token = line.strip().split("=", 1)[1]
    if not token:
        print("hook token missing", file=sys.stderr); return 1
    target = os.environ.get("ORBITAL_SSH_TARGET", "")
    if not target:
        print("ORBITAL_SSH_TARGET missing", file=sys.stderr); return 1
    # POST via SSH to localhost hook; token read on server from its own env.
    remote_dir = os.environ.get("ORBITAL_REMOTE_DIR", "~/orbital")
    ssh_cmd = ("TOKEN=$(grep ^ORBITAL_HOOK_TOKEN= " + remote_dir + "/orbital.env | cut -d= -f2-); "
               "curl -sS --max-time 20 -X POST http://127.0.0.1:3020/hook "
               "-H \"Authorization: Bearer $TOKEN\" -H 'Content-Type: application/json' --data-binary @-")
    cmd = ["ssh", "-o", "ConnectTimeout=15", "-o", "BatchMode=yes"]
    if os.environ.get("ORBITAL_SSH_KEY"):
        cmd += ["-i", os.path.expanduser(os.environ["ORBITAL_SSH_KEY"])]
    if os.environ.get("ORBITAL_SSH_KNOWN_HOSTS"):
        cmd += ["-o", "UserKnownHostsFile=" + os.path.expanduser(os.environ["ORBITAL_SSH_KNOWN_HOSTS"])]
    if os.environ.get("ORBITAL_SSH_PROXY"):
        cmd += ["-o", "ProxyCommand=" + os.environ["ORBITAL_SSH_PROXY"]]
    cmd += [target, ssh_cmd]
    r = subprocess.run(cmd, input=json.dumps(feed), capture_output=True, text=True, timeout=90)
    print(f"prs={total} projects={len(projects)} gates={len(gates)} hook={r.stdout.strip()} rc={r.returncode}")
    return 0 if r.returncode == 0 and '"ok":true' in r.stdout else 1

if __name__ == "__main__":
    sys.exit(main())
