"""M6 ölçümleri: audit log'dan iş başına ve toplam değerler (çatı belge, Faz 1, "Nasıl ölçeceğiz").

  python -m orchestrator report [--since 2026-12-23] [--json]

Kaynak yalnızca audit log'dur (FACTORY_HOME/factory.db). Çıktı Markdown'dır; `faz-N.md`'ye yapıştırılır.
Süreç metrikleri (V8, Faz 2):
  intent'ten teste      iş kaydının açılması → test environment'a deploy; park süresi dahildir
  yeniden çalışma turu  reddedilen ya da kırmızı kalan bir çıktı yüzünden aynı adıma dönüş (intent, test, kod, test düzeltme, gate tekrarı)
  onay bekleme          spec'in onaya hazır olması → `/revise` ya da onay; birden çok onay turu toplanır
  merge başına maliyet  bütün işlerin model maliyeti (iptaller ve drill'ler hariç işler) / merge olan ürün PR'ı (spec ve archive PR'ları sayılmaz)
İnsan müdahalesi: nokta 1 onayı dışındaki her insan adımı (`resume`, `/revise`, agent'ın sorusuna cevap).
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime
from statistics import median

from checks.common.github import GitHub

from .store import Store

INTERVENTIONS = {"resume": "resume", "düzeltme istendi": "/revise", "cevap geldi": "soruya cevap"}


# (önceki adım, sonraki adım) -> yeniden çalışılan iş
REWORK = {("intent/lint", "intent/"): "spec", ("spec/gate", "intent/"): "spec", ("tests_red/ci", "tests_red/"): "test", ("build/ci", "build/"): "kod",
          ("verify/", "build/"): "kod", ("verify/", "verify/test_fix"): "test"}
PROCESS_NOTE = "| Süreç metriği | Medyan | En az – en çok | Ölçülen iş |\n| :-- | --: | :-- | --: |"


def _minutes(a: str, b: str) -> float:
    return round((_t(b) - _t(a)).total_seconds() / 60, 1)


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s)


def collect(store: Store, since: str = "") -> list[dict]:
    rows = store.audit_rows(None, 1_000_000)
    by_wi: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if r["work_item"]:
            by_wi[r["work_item"]].append(r)
    out = []
    for w in store.all():
        ev = by_wi.get(w.id, [])
        if not ev or (since and ev[0]["ts"] < since):
            continue
        m = {"id": w.id, "issue": f"{w.repo.split('/')[1]}#{w.issue}", "change": w.data.get("change_id", ""), "state": w.state + (f"/{w.step}" if w.step else ""),
             "cost": round(w.cost_usd, 2), "role_cost": Counter(), "sessions": 0, "invalid_sessions": 0, "parks": [], "interventions": [], "intervened_by": [],
             "verdict_fails": Counter(), "findings": Counter(), "ci_runs": 0, "flaky_runs": 0, "holdout": None, "drill": False, "tracked": None,
             "tests_changed_after_red": 0, "minutes": None, "approval_to_deploy_minutes": None,
             "intent_to_test_minutes": None, "approval_wait_minutes": None, "rework": Counter(), "merges": 0, "observed": Counter(), "unlinked": 0, "lint": Counter(), "refreshed": 0, "conflicts": 0}
        approved = deployed = done = asked = None
        own_prs = {w.data.get("spec_pr"), w.data.get("archive_pr")}   # hub'daki spec ve archive PR'ları
        for r in ev:
            d, e = r["detail"], r["event"]
            if e == "session.finished":
                m["sessions"] += 1
                m["invalid_sessions"] += 0 if d.get("ok") else 1
                m["role_cost"][r["actor"]] += d.get("cost_usd") or 0
            elif e == "pr.merged":
                m["merges"] += 0 if d.get("repo") == w.repo and d.get("pr") in own_prs else 1
            elif e == "branch.refreshed":
                m["refreshed"] += 1
                m["conflicts"] += sum(len(x["conflicts"]) for x in d["repos"].values())
            elif e == "intent_lint.failed":
                m["lint"].update(r["rule"] for r in d.get("rules") or [])
            elif e == "rules.observed":
                m["observed"].update(d.get("rules") or {})
                m["unlinked"] += d.get("unlinked", 0)
            elif e == "transition":
                if kind := REWORK.get((d["from"], d["to"])):
                    m["rework"][kind] += 1
                if d["to"] == "spec/" and d["from"] == "intent/lint":
                    asked = r["ts"]
                elif asked and d["from"] == "spec/":   # onay ya da düzeltme isteği
                    m["approval_wait_minutes"] = round((m["approval_wait_minutes"] or 0) + _minutes(asked, r["ts"]), 1)
                    asked = None
                if d["to"].startswith("parked"):
                    m["parks"].append(d.get("reason", "")[:120].replace("\n", " "))
                if d.get("reason") in INTERVENTIONS:
                    m["interventions"].append(INTERVENTIONS[d["reason"]])
                if d["to"] == "deployed_test/archive" and deployed is None:
                    deployed = r["ts"]
                if d["to"] == "deployed_test/done":
                    done = r["ts"]
            elif e == "intervention":   # sayım transition'dan yapılır; bu event kimin yaptığını taşır (eski kayıtlarda yoktur)
                m["intervened_by"].append(r["actor"])
            elif e == "point1.approved":
                approved = r["ts"]
            elif e == "verdict":
                m["findings"][r["actor"]] += d.get("findings", 0)
                if not d.get("pass"):
                    m["verdict_fails"][r["actor"]] += 1
            elif e == "findings.tracked":
                m["tracked"] = {k: d[k] for k in ("repo", "issue", "findings")}
            elif e == "ci.result":
                m["ci_runs"] += 1
                m["flaky_runs"] += 1 if d.get("flaky") else 0
            elif e == "holdout.result":
                m["holdout"] = "sınanmadı" if d.get("broken") else f"{d.get('total', 0) - len(d.get('failed', []))}/{d.get('total', 0)}"
            elif e == "tests.changed_after_red":
                m["tests_changed_after_red"] += 1
            elif e == "drill.injected":
                m["drill"] = True
        if done:
            m["minutes"] = _minutes(ev[0]["ts"], done)
        if approved and deployed:
            m["approval_to_deploy_minutes"] = _minutes(approved, deployed)
        if deployed:
            m["intent_to_test_minutes"] = _minutes(ev[0]["ts"], deployed)
        m["done"] = bool(done)
        out.append(m)
    return out


def open_issues(items: list[dict], gh) -> dict[tuple, bool]:
    """Takip issue'larının GitHub'daki durumu; okunamayan sonuçta yer almaz."""
    out = {}
    for t in (m["tracked"] for m in items if m["tracked"]):
        try:
            out[t["repo"], t["issue"]] = gh.get(f"repos/{t['repo']}/issues/{t['issue']}")["state"] == "open"
        except Exception:
            pass
    return out


def process(items: list[dict]) -> str:
    """Brief'in dört süreç metriği (V8). `items`: drill'ler hariç işler."""
    rows = []

    def row(name: str, values: list[float], unit: str, n: int = 1) -> None:
        rows.append(f"| {name} | {median(values):.{n}f}{unit} | {min(values):.{n}f} – {max(values):.{n}f} | {len(values)} |" if values else f"| {name} | — | — | 0 |")
    shipped = [m for m in items if m["intent_to_test_minutes"] is not None]
    row("Intent'ten test environment'a", [m["intent_to_test_minutes"] for m in shipped], " dk")
    row("Yeniden çalışma turu (iş başına)", [sum(m["rework"].values()) for m in shipped], "")
    row("Onay bekleme süresi", [m["approval_wait_minutes"] for m in items if m["approval_wait_minutes"] is not None], " dk")
    row("Merge başına maliyet (biten iş)", [m["cost"] / m["merges"] for m in shipped if m["merges"]], " USD", 2)
    cost, merges = sum(m["cost"] for m in items), sum(m["merges"] for m in items)
    kinds = sum((m["rework"] for m in items), Counter())
    return "\n".join([PROCESS_NOTE, *rows]) + (f"\n\n- Merge başına maliyet, bitmeyen ve iptal edilen işler dahil: {cost / merges:.2f} USD ({cost:.2f} USD, {merges} ürün PR'ı)" if merges else "") \
        + (f"\n- Yeniden çalışma: {', '.join(f'{k} {v}' for k, v in kinds.most_common())}" if kinds else "")


def markdown(items: list[dict], states: dict[tuple, bool] | None = None) -> str:
    real = [m for m in items if not m["drill"]]
    finished = [m for m in real if m["done"] or m["state"].startswith(("cancelled", "parked"))]
    done = [m for m in real if m["done"]]
    lines = ["| Work item | Change | Sonuç | Süre (dk) | Onay → test deploy'u (dk) | USD | Session (geçersiz) | Park | Müdahale | Verdict reddi | Bulgu (verifier / code reviewer) | Flaky CI | Holdout |",
             "| :-- | :-- | :-- | --: | --: | --: | :-- | --: | :-- | :-- | :-- | :-- | :-- |"]
    for m in items:
        lines.append(f"| `{m['id'][-6:]}` {m['issue']} | {m['change']}{' (drill)' if m['drill'] else ''} | {'tamam' if m['done'] else m['state']} | {m['minutes'] or '—'} | "
                     f"{m['approval_to_deploy_minutes'] or '—'} | {m['cost']:.2f} | {m['sessions']} ({m['invalid_sessions']}) | {len(m['parks'])} | "
                     f"{', '.join(m['interventions']) or '—'} | {', '.join(f'{k} {v}' for k, v in m['verdict_fails'].items()) or '—'} | "
                     f"{m['findings'].get('verifier', 0)} / {m['findings'].get('code-reviewer', 0)} | {m['flaky_runs']}/{m['ci_runs']} | {m['holdout'] or '—'} |")
    role = Counter()
    for m in real:
        role.update(m["role_cost"])
    ci, flaky = sum(m["ci_runs"] for m in real), sum(m["flaky_runs"] for m in real)
    sess, bad = sum(m["sessions"] for m in real), sum(m["invalid_sessions"] for m in real)
    clean = [m for m in done if not m["interventions"] and not m["parks"]]
    tot = [
        f"- İş sayısı (drill hariç): {len(real)}; sonuçlanan: {len(finished)}; `deployed_test`'e ulaşan: {len(done)}"
        + (f" (başarı oranı {len(done) / len(finished):.0%})" if finished else ""),
        f"- Nokta 1 onayı dışında insan müdahalesi olmadan biten: {len(clean)}/{len(done)}; toplam müdahale: {sum(len(m['interventions']) for m in real)}"
        f" ({', '.join(f'{k}: {v}' for k, v in Counter(i for m in real for i in m['interventions']).items()) or 'yok'}); park: {sum(len(m['parks']) for m in real)}",
    ]
    who = Counter(a for m in real for a in m["intervened_by"])
    unknown = sum(max(0, len(m["interventions"]) - len(m["intervened_by"])) for m in real)
    if who or unknown:
        tot.append("- Müdahale edenler: " + ", ".join([f"{k} {v}" for k, v in who.most_common()] + ([f"kayıtta yok {unknown}"] if unknown else [])))
    if done:
        tot.append(f"- Süre (issue → arşiv), medyan: {median(m['minutes'] for m in done):.1f} dk; onay → test deploy'u, medyan: "
                   f"{median([m['approval_to_deploy_minutes'] for m in done if m['approval_to_deploy_minutes']] or [0]):.1f} dk")
        tot.append(f"- Maliyet, biten iş başına: ortalama {sum(m['cost'] for m in done) / len(done):.2f} USD, medyan {median(m['cost'] for m in done):.2f} USD; "
                   f"toplam (bütün işler): {sum(m['cost'] for m in items):.2f} USD")
    tot.append("- Rol başına maliyet (USD): " + (", ".join(f"{k} {v:.2f}" for k, v in role.most_common()) or "—"))
    tot.append(f"- Session: {sess}; geçersiz: {bad}" + (f" ({bad / sess:.0%})" if sess else ""))
    tot.append(f"- Flaky sayılan CI koşusu: {flaky}/{ci}" + ("" if ci else " (`ci.result` event'i bu sürümden önce yazılmıyordu)"))
    tot.append(f"- Bulgular: verifier {sum(m['findings'].get('verifier', 0) for m in real)}, code reviewer {sum(m['findings'].get('code-reviewer', 0) for m in real)}; "
               f"verdict reddi: verifier {sum(m['verdict_fails'].get('verifier', 0) for m in real)}, code reviewer {sum(m['verdict_fails'].get('code-reviewer', 0) for m in real)}")
    tracked = [m["tracked"] for m in real if m["tracked"]]
    if tracked:
        known = [states[t["repo"], t["issue"]] for t in tracked if (t["repo"], t["issue"]) in (states or {})]
        tot.append(f"- Takip issue'suna yazılan bulgu: {sum(t['findings'] for t in tracked)} ({len(tracked)} issue; açık: {sum(known)}"
                   + (f", durumu okunamayan: {len(tracked) - len(known)}" if len(known) < len(tracked) else "") + ")")
    hold = [m["holdout"] for m in real if m["holdout"]]
    tot.append(f"- Holdout raporu olan iş: {len(hold)}" + (f" ({', '.join(hold)})" if hold else ""))
    if n := sum(m["refreshed"] for m in real):
        tot.append(f"- Merge'den önce güncel main ile birleştirme: {n}; conflict'li dosya: {sum(m['conflicts'] for m in real)}")
    lint = sum((m["lint"] for m in real), Counter())
    if lint:
        tot.append("- Spec'in `intent-lint`'ten dönme nedeni: " + ", ".join(f"`{k}` {v}" for k, v in lint.most_common()))
    seen = sum((m["observed"] for m in real), Counter())
    if seen:
        tot.append("- Observe kuralları (merge olan PR'larda): " + ", ".join(f"`{k}` {v}" for k, v in seen.most_common())
                   + f"; intent'e bağlı olmayan assertion değişikliği: {sum(m['unlinked'] for m in real)}")
    parks = Counter(p for m in real for p in m["parks"])
    if parks:
        tot.append("- Park sebepleri: " + "; ".join(f"{k} ({v})" for k, v in parks.most_common(8)))
    return "\n".join(lines) + "\n\n" + process(real) + "\n\n" + "\n".join(tot) + "\n"


def watch(store: Store, since: str = "") -> str:
    """Uyarılar ve teşhis agent'ı: kaç uyarı çıktı, kaçı araştırıldı, teşhis doğru muydu ve işe yaradı mı (`rate` komutu)."""
    rows = [r for r in store.audit_rows(None, 1_000_000) if r["ts"] >= since and r["event"] in ("signal.raised", "diagnosis.finished", "diagnosis.failed", "diagnosis.rated", "chain.checked", "disk.low")]
    disk = [r for r in rows if r["event"] == "disk.low"]
    raised = Counter(r["detail"].get("rule") for r in rows if r["event"] == "signal.raised")
    done = {r["seq"]: r for r in rows if r["event"] == "diagnosis.finished"}
    rated = {r["detail"].get("diagnosis"): r["detail"] for r in rows if r["event"] == "diagnosis.rated"}   # son değerlendirme geçerlidir
    chain = [r["detail"].get("ok") for r in rows if r["event"] == "chain.checked"]
    if not raised and not done and not chain and not disk:
        return ""
    good = [r for r in done.values() if r["detail"].get("ok")]
    known = Counter(rated[s]["verdict"] for s in done if s in rated)
    cost = sum(r["detail"].get("cost_usd") or 0 for r in rows if r["event"] in ("diagnosis.finished", "diagnosis.failed"))
    lines = ["## Uyarılar ve teşhis", "", "- Uyarı: " + (", ".join(f"`{k}` {v}" for k, v in raised.most_common()) or "yok"),
             f"- Teşhis: {len(done)}; nedeni bulan: {len(good)}; maliyet: {cost:.2f} USD" + (f"; süre medyanı: {median(r['detail'].get('seconds') or 0 for r in good):.0f} sn" if good else ""),
             f"- Değerlendirilen: {sum(known.values())} (" + (", ".join(f"{k} {v}" for k, v in known.items()) or "yok") + f"); önerisi düzeltmeye götüren: {sum(bool(d.get('used')) for s, d in rated.items() if s in done)}",
             f"- Sorunun yeri: " + (", ".join(f"{k} {v}" for k, v in Counter(r["detail"].get("where") for r in good).most_common()) or "—")]
    if disk:
        lines.append(f"- Disk azaldı: {len(disk)} kez; son {disk[-1]['detail']['free_gb']} GB boş ({disk[-1]['ts'][:16]})")
    if chain:
        lines.append(f"- Karar zinciri denetlenen iş: {len(chain)}; tam: {sum(map(bool, chain))}")
    for s, r in done.items():
        if s not in rated and r["detail"].get("ok"):
            lines.append(f"- Değerlendirme bekliyor: `python -m orchestrator rate {s} dogru|kismen|yanlis` — {str(r['detail'].get('cause'))[:160]}")
    return "\n".join(lines) + "\n"


def main(store: Store, since: str = "", as_json: bool = False) -> int:
    items = collect(store, since)
    if as_json:
        print(json.dumps(items, ensure_ascii=False, indent=2, default=dict))
        return 0
    states = {}
    if any(m["tracked"] for m in items):
        try:
            states = open_issues(items, GitHub())
        except Exception:   # token yok: rapor yine yazılır
            pass
    print(markdown(items, states))
    print(watch(store, since))
    return 0
