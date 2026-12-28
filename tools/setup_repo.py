"""Bir proje reposunu fabrikaya bağlar: label'lar, kill switch variable'ı ve (plan izin veriyorsa) main ruleset'i.

  python tools/setup_repo.py tezgah-ai/<repo> [--ruleset] [--security]

Tekrar çalıştırılabilir. Reponun içeriği (factory.yaml, workflow'lar, issue formu) elle ya da şablondan eklenir;
örnek: tezgah-ai/factory-drill-fixture.

--ruleset: main için PR zorunluluğu, yalnızca GitHub Actions'ın yazabildiği required check'ler (`ci`, `gate-policy`) ve merge'ü
merge kimliğiyle (identity.yaml, `merge_identity`) repo yöneticisine bırakan ikinci bir ruleset. Free planda yalnızca public
repoda kurulabilir; kurulamazsa uyarı yazılır ve devam edilir (eksik katman kabul edilir; merge'ü orchestrator tutar).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from checks.common.github import GitHub, GitHubError  # noqa: E402
from checks.common.policy import Policy  # noqa: E402

ACTIONS_APP = 15368   # GitHub Actions'ın App ID'si: required check'i yalnızca o yazarsa sayılır, aynı adlı status'ü yazan başka bir App sayılmaz
ADMIN_ROLE = 5        # RepositoryRole: admin
LABELS = {
    "intent": ("1d76db", "Fabrikaya verilen iş"),
    "resume": ("0e8a16", "Park edilmiş işi devam ettir"),
    "needs:product": ("d93f0b", "Product rolünün kararı bekleniyor"),
    "needs:technical": ("d93f0b", "Technical rolünün kararı bekleniyor"),
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("repo")
    ap.add_argument("--ruleset", action="store_true")
    ap.add_argument("--security", action="store_true", help="public repoda ücretsiz güvenlik taramalarını açar")
    a = ap.parse_args()
    gh, policy = GitHub(), Policy()
    for name, (color, desc) in LABELS.items():
        try:
            gh.post(f"repos/{a.repo}/labels", {"name": name, "color": color, "description": desc})
        except GitHubError as e:
            if e.status != 422:
                raise
            gh.patch(f"repos/{a.repo}/labels/{name}", {"color": color, "description": desc})
        print(f"label: {name}")
    var = policy.limits["orchestrator"]["kill_switch_variable"]
    if policy.limits["orchestrator"].get("kill_switch_repo_variables", False):
        try:
            gh.get(f"repos/{a.repo}/actions/variables/{var}")
        except GitHubError:
            gh.post(f"repos/{a.repo}/actions/variables", {"name": var, "value": "off"})
        print(f"variable: {var}")
    if a.security:
        # Public repoda ücretsiz taramalar (M3): secret scanning + push protection, Dependabot uyarıları, CodeQL default setup.
        # Hepsi observe'dur: uyarı üretir, merge'ü engellemez. Kurulamayan katman uyarıyla geçilir.
        steps = {
            "secret scanning": lambda: gh.patch(f"repos/{a.repo}", {"security_and_analysis": {"secret_scanning": {"status": "enabled"}, "secret_scanning_push_protection": {"status": "enabled"}}}),
            "dependabot alerts": lambda: gh.put(f"repos/{a.repo}/vulnerability-alerts"),
            "codeql default setup": lambda: gh.patch(f"repos/{a.repo}/code-scanning/default-setup", {"state": "configured"}),
        }
        for label, fn in steps.items():
            try:
                fn()
                print(f"security: {label}")
            except GitHubError as e:
                print(f"UYARI: {label} açılamadı ({e.status}): {e.body[:160]}")
    if a.ruleset:
        sc = policy.identity["status_contexts"]
        body = {"name": "factory-main", "target": "branch", "enforcement": "active",
                "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
                "rules": [{"type": "deletion"}, {"type": "non_fast_forward"},
                          {"type": "pull_request", "parameters": {"required_approving_review_count": 0, "dismiss_stale_reviews_on_push": True,
                                                                  "require_code_owner_review": False, "require_last_push_approval": False,
                                                                  "required_review_thread_resolution": False, "allowed_merge_methods": ["merge"]}},
                          {"type": "required_status_checks", "parameters": {"strict_required_status_checks_policy": False,
                                                                            "required_status_checks": [{"context": c, "integration_id": ACTIONS_APP} for c in ("ci", sc["gate_policy"])]}}]}
        # Merge'ü yalnızca merge kimliği ve repo yöneticisi yapabilir: yazan rollerin App'i `contents: write` taşısa da main'i ilerletemez.
        # Ayrı ruleset'tir: buradaki istisna, factory-main'deki required check'leri atlatmaz.
        who = {"name": "factory-merge", "target": "branch", "enforcement": "active", "conditions": body["conditions"], "rules": [{"type": "update"}],
               "bypass_actors": [{"actor_id": policy.role(policy.identity["merge_identity"])["app_id"], "actor_type": "Integration", "bypass_mode": "always"},
                                 {"actor_id": ADMIN_ROLE, "actor_type": "RepositoryRole", "bypass_mode": "always"}]}
        for b in (body, who):
            try:
                existing = [r for r in gh.get(f"repos/{a.repo}/rulesets") if r["name"] == b["name"]]
                if existing:
                    gh.put(f"repos/{a.repo}/rulesets/{existing[0]['id']}", b)
                else:
                    gh.post(f"repos/{a.repo}/rulesets", b)
                print(f"ruleset: {b['name']}")
            except GitHubError as e:
                print(f"UYARI: {b['name']} ruleset'i kurulamadı ({e.status}): {e.body[:200]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
