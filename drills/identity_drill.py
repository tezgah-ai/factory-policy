"""Drill: `apps` modunda kimlik kontrolleri, gerçek proje reposunda (M1; F3-D4).

  python drills/identity_drill.py [tezgah-ai/<repo>]

Gateway atlanır: coder'ın App token'ıyla, trailer'ı `Factory-Role: test-writer` diyen bir commit bir acceptance
test'ine dokunur ve PR'ı coder'ın App'i açar. Sonra `factory/verifier` status'ünü sırayla coder'ın App'i, operator
hesabı ve code reviewer'ın App'i yazmayı dener. Beklenen:
  1. `gate-policy` rolü trailer'dan değil push eden App'ten okur: `path-ownership` coder için başarısız.
  2. Coder'ın App'i status yazamaz (izin yok); başka kimliğin yazdığı verdict sayılmaz.
  3. Coder'ın App'i holdout reposu için token alamaz (kurulu değil).
PR merge edilmeden kapatılır, branch silinir.
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import yaml  # noqa: E402

from checks.common.github import GitHub, GitHubError  # noqa: E402
from checks.common.policy import Policy  # noqa: E402
from orchestrator.__main__ import home  # noqa: E402
from orchestrator.apptoken import AppTokens  # noqa: E402
from orchestrator.gitops import Repo  # noqa: E402

WI = "WI-" + "0" * 20 + "DR1DNT"
NOTE = "Deneme notu: kimlik drill'i (`drills/identity_drill.py`). Merge edilmez."


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    policy, gh = Policy(), GitHub()
    full = sys.argv[1] if len(sys.argv) > 1 else f"{policy.projects['org']}/{next(iter(policy.projects['projects'].values()))['hub']}"
    apps, ok = AppTokens(policy, home()), True
    branch, ctx = f"wi/{WI}/work", policy.identity["verdict_contexts"]["verifier"]

    def check(name: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        ok &= bool(good)
        print(f"{'✅' if good else '❌'} {name}: {detail}")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        repo = Repo(full, Path(tmp), gh.token)
        repo.sync()
        fy = yaml.safe_load(repo.git("show", "origin/main:factory.yaml"))
        target = next(p for p in repo.git("ls-tree", "-r", "--name-only", "origin/main").splitlines()
                      if policy.path_table(fy).classify(p) == "test" and p.endswith(".py"))

        def apply(wt: Path) -> None:
            with (wt / target).open("a", encoding="utf-8") as f:
                f.write("\n# drill\n")
        coder = apps.token("coder", full)
        sha = repo.commit_and_push(branch, "origin/main", apply, f"drill: kimlik\n\nFactory-Work-Item: {WI}\nFactory-Role: test-writer\n",
                                   ("factory drill", policy.identity["bootstrap_commit_email"]), token=coder)
    pr = GitHub(coder).post(f"repos/{full}/pulls", {"title": "drill: kimlik (merge edilmez)", "head": branch, "base": "main", "body": NOTE})["number"]
    print(f"repo: {full}; PR #{pr}; head {sha[:7]}; dokunulan: {target}")
    try:
        # 2. verdict'i başka kimlikler yazar
        try:
            GitHub(coder).post(f"repos/{full}/statuses/{sha}", {"state": "success", "context": ctx, "description": "drill: coder"})
            check("coder'ın App'i status yazamaz", False, "yazdı (beklenmiyordu)")
        except GitHubError as e:
            check("coder'ın App'i status yazamaz", e.status == 403, f"HTTP {e.status}")
        gh.post(f"repos/{full}/statuses/{sha}", {"state": "success", "context": ctx, "description": "drill: operator"})
        GitHub(apps.token("code-reviewer", full)).post(f"repos/{full}/statuses/{sha}", {"state": "success", "context": ctx, "description": "drill: code-reviewer"})

        # 1. gate-policy
        gh.post(f"repos/{full}/actions/workflows/factory-checks.yml/dispatches", {"ref": "main", "inputs": {"pr": str(pr)}})
        gate, body = None, ""
        for _ in range(40):
            time.sleep(10)
            gate = next((s for s in gh.paginate(f"repos/{full}/commits/{sha}/statuses") if s["context"] == policy.identity["status_contexts"]["gate_policy"]), None)
            if gate:
                break
        for c in gh.paginate(f"repos/{full}/issues/{pr}/comments"):
            if "factory:gate-policy" in (c.get("body") or ""):
                body = c["body"]
        print("--- gate-policy yorumu ---\n" + body + "\n---")
        check("gate-policy başarısız", bool(gate) and gate["state"] == "failure", (gate or {}).get("description", "sonuç gelmedi"))
        check("rol push eden App'ten okundu", "`coder` rolü `test` class'ına yazamaz" in body, "path-ownership coder'ı adlandırıyor" if "`coder` rolü" in body else "yorumda yok")
        check("trailer'daki rol sayılmadı", "kimlik modu: `apps`" in body and "identity-verified" not in body)
        check("başka kimliğin verdict'i sayılmadı", "rolün kendi kimliği yazmamış (tezgah-code-reviewer[bot])" in body)

        # 3. holdout reposu
        holdout = fy.get("holdout_repo")
        if holdout:
            hfull = holdout if "/" in holdout else f"{policy.projects['org']}/{holdout}"
            try:
                apps.token("coder", hfull)
                check("coder holdout reposu için token alamaz", False, "aldı (beklenmiyordu)")
            except GitHubError as e:
                check("coder holdout reposu için token alamaz", e.status == 404, f"HTTP {e.status}")
            try:
                GitHub(coder).get(f"repos/{hfull}/contents/README.md")
                check("coder'ın proje token'ı holdout reposunu okuyamaz", False, "okudu (beklenmiyordu)")
            except GitHubError as e:
                check("coder'ın proje token'ı holdout reposunu okuyamaz", e.status in (403, 404), f"HTTP {e.status}")
    finally:
        gh.patch(f"repos/{full}/pulls/{pr}", {"state": "closed"})
        try:
            gh.delete(f"repos/{full}/git/refs/heads/{branch}")
        except GitHubError:
            pass
    print("SONUÇ:", "geçti" if ok else "BAŞARISIZ")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
