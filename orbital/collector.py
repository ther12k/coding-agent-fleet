#!/usr/bin/env python3
"""ORBITAL feed collector (VM, scheduler fallback 15m).
Kumpulkan PR terbuka nyata via gh, POST ke Oracle /hook (Bearer dari hook.env 600).
Tidak realtime, tidak invent data: skor Dot/Gemini hanya dari scores.json lokal bila ada."""
import json, os, subprocess, sys, time
BASE = os.path.dirname(os.path.abspath(__file__))
REPOS = [("Luma", "zulcoding/luma"), ("bikinpakeai", "ther12k/bikinpakeai"),
         ("Velqu", "zulcoding/velqu"), ("A Browser", "ther12k/ai-browser"),
         ("ORBITAL", "zulcoding/coding-agent-fleet")]
URL = os.environ.get("ORBITAL_HOOK_URL", "https://arthur-notes-discounts-nine.trycloudflare.com/hook")

def gh_prs(repo):
    r = subprocess.run(["gh", "pr", "list", "--repo", repo, "--state", "open", "--limit", "10",
                        "--json", "number,title,headRefName,headRefOid,additions,deletions,url,updatedAt,statusCheckRollup"],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return None
    return json.loads(r.stdout or "[]")

def ci_status(pr):
    checks = pr.get("statusCheckRollup") or []
    if not checks:
        return "pending", "CI: tidak ada checks"
    states = [str(c.get("conclusion") or c.get("state") or c.get("status") or "").upper() for c in checks]
    if any(s in ("FAILURE", "ERROR", "CANCELLED") for s in states):
        return "failed", "CI: gagal"
    if all(s in ("SUCCESS", "NEUTRAL", "SKIPPED") for s in states):
        return "passed", "CI: lulus exact-head"
    return "running", "CI: berjalan"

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
            key = f"{repo}#{pr['number']}"
            sc = scores.get(key, {})
            note = f"PR #{pr['number']} {pr['title']} · {ci}"
            if sc:
                note += " · " + " · ".join(f"{k} {v}" for k, v in sc.items())
            projects.append({"name": name, "thread": pr["headRefName"], "status": st,
                             "note": note, "repo": repo, "pr": pr["number"],
                             "sha": pr["headRefOid"][:7], "url": pr["url"]})
            gates.append({"name": f"{name} #{pr['number']} CI", "status": st,
                          "note": f"{ci} · head {pr['headRefOid'][:7]}", "repo": repo, "pr": pr["number"]})
            transcript.append(f"[{name}] PR #{pr['number']} {pr['title']} — {pr['headRefName']} @ {pr['headRefOid'][:7]} (+{pr['additions']}/-{pr['deletions']}) {ci} {pr['url']}")
            if approval is None:
                approval = {"repo": repo, "branch": pr["headRefName"], "sha": pr["headRefOid"][:7],
                            "diff": f"+{pr['additions']} / -{pr['deletions']}", "action": "MERGE-GATE",
                            "note": f"PR #{pr['number']} {pr['title']} · {ci} · record-only, gate Dot ≥90 + Rizky tetap berlaku"}
    if approval is None:
        approval = {"repo": "-", "branch": "-", "sha": "-", "diff": "-", "action": "-",
                    "note": "Tidak ada PR terbuka — tidak ada approval menunggu"}
        transcript.append("Tidak ada PR terbuka di repo terpantau saat collect terakhir.")
    feed = {"projects": projects, "gates": gates, "approval": approval,
            "transcript": transcript[:30], "pr_total": total, "collected_at": int(time.time())}
    token = ""
    for line in open(os.path.join(BASE, "hook.env")):
        if line.startswith("ORBITAL_HOOK_TOKEN="):
            token = line.strip().split("=", 1)[1]
    if not token:
        print("hook token missing", file=sys.stderr); return 1
    # TryCloudflare memblokir curl VM (403); jalur utama SSH -> hook localhost Oracle,
    # token dibaca di Oracle dari env-nya sendiri, tidak lewat argv/log.
    ssh_cmd = ("TOKEN=$(grep ^ORBITAL_HOOK_TOKEN= ~/orbital/orbital.env | cut -d= -f2-); "
               "curl -sS --max-time 20 -X POST http://127.0.0.1:3020/hook "
               "-H \"Authorization: Bearer $TOKEN\" -H 'Content-Type: application/json' --data-binary @-")
    r = subprocess.run(["ssh", "-o", "ConnectTimeout=15", "-o", "BatchMode=yes",
                        "-i", os.path.expanduser("~/.ssh/id_ed25519_ther12k"),
                        "-o", "UserKnownHostsFile=" + os.path.expanduser("~/.ssh/known_hosts_ther12k"),
                        "-o", "ProxyCommand=nc -X connect -x hatch-egress-proxy:3130 %h %p",
                        "opc@100.124.71.117", ssh_cmd],
                       input=json.dumps(feed), capture_output=True, text=True, timeout=90)
    print(f"prs={total} projects={len(projects)} gates={len(gates)} hook={r.stdout.strip()} rc={r.returncode}")
    return 0 if r.returncode == 0 and '"ok":true' in r.stdout else 1

if __name__ == "__main__":
    sys.exit(main())
