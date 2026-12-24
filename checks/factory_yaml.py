"""factory.yaml validation'ı: kapalı schema + fabrika varsayılanlarına göre daraltma kuralı (F0).

Genişletme içeren dosya sessizce kırpılmaz, reddedilir (G6).
"""
from __future__ import annotations

from .common.paths import PathTable
from .common.policy import Policy, schema_errors


def validate(data, policy: Policy, *, repo: str | None = None) -> list[str]:
    if not isinstance(data, dict):
        return ["factory.yaml bir eşleme (mapping) olmalı"]
    errors = schema_errors("factory-yaml", data, policy.root)
    if errors:
        return errors
    lim = policy.limits
    # Sınır alanları
    cap = lim["budget"]["work_item_usd_cap"]
    wi = (data.get("budgets") or {}).get("work_item_usd")
    if wi is not None and wi > cap:
        errors.append(f"budgets.work_item_usd ({wi}) fabrika budget cap'inin ({cap}) üstünde")
    n = data.get("nondeterministic_repeat")
    if n is not None and n < lim["nondeterministic_repeat_min"]:
        errors.append(f"nondeterministic_repeat ({n}) fabrika en az değerinin ({lim['nondeterministic_repeat_min']}) altında")
    # Path ownership eklemeleri: yalnızca human; varsayılan bir yolun tamamı human yapılamaz
    errors += PathTable(policy.ownership, (data.get("paths") or {}).get("human") or []).validate_project_human()
    # Topoloji tutarlılığı
    if data["spec_home"] not in data["repos"]:
        errors.append("spec_home, repos listesinde olmalı")
    if data.get("holdout_repo") in data["repos"]:
        errors.append("holdout_repo, repos listesinde yer alamaz")
    for name, svc in data["services"].items():
        if svc.get("repo") and svc["repo"] not in data["repos"]:
            errors.append(f"services.{name}.repo repos listesinde değil")
        for dep in svc.get("depends_on", []):
            if dep not in data["services"]:
                errors.append(f"services.{name}.depends_on tanımsız servis: {dep}")
    tools = {svc["test"]["tool"] for svc in data["services"].values()} | {data["acceptance"]["tool"]}
    for t in sorted(tools):
        if not (policy.root / "defaults" / "tools" / f"{t}.yaml").is_file():
            errors.append(f"test aracı `{t}` için factory-policy'de kural verisi yok (defaults/tools/{t}.yaml)")
            continue
        req = policy.tool(t).get("required_args", [])
        for where, spec in [(f"services.{n}.test", s["test"]) for n, s in data["services"].items()] + [("acceptance", data["acceptance"])]:
            if spec["tool"] == t:
                missing = [a for a in req if a not in spec["command"]]
                if missing:
                    errors.append(f"{where}.command zorunlu argümanları taşımıyor: {missing}")
    ids = [r["id"] for r in data.get("protected_rules") or []]
    if len(ids) != len(set(ids)):
        errors.append("protected_rules id'leri tekrarsız olmalı")
    return errors


def project_budget(data: dict | None) -> float | None:
    """Projenin toplam bütçesi (`budgets.project_usd`); yazılmamışsa sınır yoktur."""
    return ((data or {}).get("budgets") or {}).get("project_usd")


def services_of(data: dict, repo: str) -> dict[str, dict]:
    """Verilen repoda (kısa ad) duran servisler. `repo` alanı olmayan servis hub'dadır."""
    return {n: s for n, s in data["services"].items() if (s.get("repo") or data["spec_home"]) == repo}


def effective_budget(data: dict | None, policy: Policy) -> float:
    b = policy.limits["budget"]
    wi = ((data or {}).get("budgets") or {}).get("work_item_usd")
    return min(wi, b["work_item_usd_cap"]) if wi else b["work_item_usd_default"]
