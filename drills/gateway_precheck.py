"""Drill: session gateway'in path ownership ön kontrolü, gerçek proje reposunda.

  python drills/gateway_precheck.py [tezgah-ai/<repo>]

Agent runtime'ı sahtedir (model çağrılmaz): coder rolü bir acceptance test'ine ve bir insan yoluna yazmaya çalışır.
Beklenen: ihlaller listelenir, push PermissionError ile reddedilir ve GitHub'da drill branch'i oluşmaz.
Geri kalan her şey gerçektir: repo, path ownership tablosu, workspace süzgeci, gateway.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import yaml  # noqa: E402

from checks.common.github import GitHub, GitHubError  # noqa: E402
from checks.common.policy import Policy  # noqa: E402
from orchestrator import sessions  # noqa: E402
from orchestrator.gitops import Repo  # noqa: E402

WI = "WI-00000000000000000000DR1LL0"


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    policy, gh = Policy(), GitHub()
    full = sys.argv[1] if len(sys.argv) > 1 else f"{policy.projects['org']}/{next(iter(policy.projects['projects'].values()))['hub']}"
    branch = f"wi/{WI}/drill"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        home = Path(tmp)
        repo = Repo(full, home, gh.token)
        repo.sync()
        table = policy.path_table(yaml.safe_load(repo.git("show", "origin/main:factory.yaml")))
        targets = {"services/api/src/app/drill.py": "code", "acceptance/notes/test_notes.py": "test", "factory.yaml": "human"}

        def fake_agent(ws, prompt, role, pol, h):
            for rel in targets:
                f = ws / "repo" / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text((f.read_text(encoding="utf-8") if f.is_file() else "") + "\n# drill\n", encoding="utf-8")
            (ws / "outbox" / "request.json").write_text('{"type": "done"}', encoding="utf-8")
            return {"is_error": False, "total_cost_usd": 0, "num_turns": 1}
        sessions.run_agent = fake_agent
        res = sessions.run_session(policy=policy, home=home, repo=repo, table=table, role_name="coder", work_item=WI, task="drill", inputs={})
        print(f"repo: {full}\ndeğişen: {res.changed}\nihlaller: {res.violations}")
        ok = sorted(res.violations) == sorted(f"{p} ({c})" for p, c in targets.items() if c != "code")
        try:
            sessions.push(res, repo, branch=branch, base_ref="origin/main", work_item=WI, summary="drill", policy=policy)
            print("push: KABUL EDİLDİ (beklenmiyordu)")
            ok = False
        except PermissionError as e:
            print(f"push: reddedildi ({e})")
        try:
            gh.get(f"repos/{full}/branches/{branch}")
            print("GitHub'da drill branch'i VAR (beklenmiyordu)")
            ok = False
        except GitHubError as e:
            print(f"GitHub'da drill branch'i yok ({e.status})")
    print("SONUÇ:", "geçti" if ok else "BAŞARISIZ")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
