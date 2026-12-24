"""Faz 1'in negatif drill'leri: her kural ihlali canlıda reddedilir (çatı belge, Doğrulama Planı; F1).

  python drills/faz1_negative.py [tezgah-ai/<repo>]

  correlation-id        coder'ın PR'ı: branch adında ID yok; ikinci PR'da branch doğru, commit'te trailer yok
  acceptance-coverage   test writer'ın PR'ı onaylı iki acceptance example'den yalnızca birinin testini taşır
  spec-integrity        test writer'ın PR'ı onaylı bir acceptance example'in beklenen sonucunu değiştirir
  path-ownership        test writer'ın PR'ı deploy adapter'ına dokunur; ayrıca CI workflow'unu değiştiren push'u GitHub reddeder
  open-questions        intent agent'ın spec PR'ında açık soru var
  factory-yaml          insan PR'ı budget cap'i fabrika sınırının üstüne çıkarır ve tekrar sayısını en az değerin altına indirir
  policy-write          proje App'leri ve orchestrator'ın App'i factory-policy'de branch açmayı dener

Agent çalışmaz; PR'ları rolün App token'ı doğrudan açar (gateway atlanır). Onaylı change isteyen drill'lerin PR'ı main'i
değil, main'den açılan ve change'i taşıyan geçici `drill/faz1-base` branch'ini hedefler: gate-policy onaylı change'i PR'ın
base branch'inden okur, main'e drill içeriği girmez. Geçerlilik ölçüsü başarısız kuralların kümesidir: beklenenden fazlası ya da
eksiği drill'i düşürür. main'i hedefleyen PR'larda gate-policy başarısızsa merge de denenir ve reddedilmelidir.
Bütün PR'lar kapatılır, branch'ler silinir.
"""
from __future__ import annotations

import re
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
from orchestrator.gitops import GitError, Repo  # noqa: E402

ZERO = "WI-" + "0" * 20
WI, WI_Q = ZERO + "FZ1DRA", ZERO + "FZ1DRQ"   # onaylı change'in ve açık sorulu intent'in kurgusal ID'leri
BASE = "drill/faz1-base"
NOTE = "Deneme notu: Faz 1 negatif drill'i (`factory-policy`, `drills/faz1_negative.py`). Merge edilmez."
VERDICTS = {"verifier-verdict", "code-reviewer-verdict"}   # agent çalışmadığı için kod taşıyan PR'da beklenen eksikler
SPEC = """## Purpose
Drill için kurgusal bir capability: API sabit bir ping cevabı döner. Ürün davranışı değildir.

## ADDED Requirements

### Requirement: {cap} cevabı
Sistem, ping isteğine cevap dönmelidir (SHALL).

#### Scenario: AC-{cap}-001 Ping
- **GIVEN** API çalışıyor
- **WHEN** istemci `GET /{cap}` çağırır
- **THEN** HTTP status 200 döner

#### Scenario: AC-{cap}-002 Bilinmeyen alt yol
- **GIVEN** API çalışıyor
- **WHEN** istemci `GET /{cap}/yok` çağırır
- **THEN** HTTP status 404 döner
"""
PROPOSAL = """# Drill: {cap}

## Neden

Faz 1'in negatif drill'i.

## Ne değişiyor

API'ye `GET /{cap}` endpoint'i eklenir.

## Kullanıcı

Drill script'i.

## Kapsam dışı

- Başka her şey.

## Kısıtlar

Yok

## Başarı kriterleri

Yok

## Etki analizi

### Etkilenen repolar ve sıra

1. `{repo}`

### Mevcut durum

- Route'lar `ROUTES` listesindedir: `{repo}:services/api/src/app/server.py:1`

### Değişecekler ve eklenecekler

- `GET /{cap}` route'u eklenir.

### Etkilenen mevcut acceptance example'ler

Yok

### Protected rule'lar

Yok

## Davranış değişiklikleri

Yok
"""


def write(wt: Path, rel: str, text: str) -> None:
    (wt / rel).parent.mkdir(parents=True, exist_ok=True)
    (wt / rel).write_text(text, encoding="utf-8", newline="\n")


def write_change(wt: Path, repo: str, cap: str, wi: str, questions: list[str] = ()) -> None:
    root = f"openspec/changes/add-{cap}"
    intent = {"schema": "factory/intent@1", "work_item": wi, "issue": 1, "change_id": f"add-{cap}", "repos": [repo], "constraints": [], "criteria": [],
              "behavior_changes": [], "nondeterministic": [], "open_questions": list(questions)}
    write(wt, f"{root}/intent.yaml", yaml.safe_dump(intent, allow_unicode=True, sort_keys=False))
    write(wt, f"{root}/proposal.md", PROPOSAL.format(cap=cap, repo=repo))
    write(wt, f"{root}/tasks.md", f"## {repo}\n\n- [ ] 1.1 `GET /{cap}` endpoint'ini ekle\n")
    write(wt, f"{root}/specs/{cap}/spec.md", SPEC.format(cap=cap))


def partial_tests(wt: Path) -> None:
    """Yalnızca AC-drillbase-001'in testi; AC-drillbase-002 eksik."""
    write(wt, "acceptance/drillbase/test_drillbase.py", '"""Drill."""\n\n\ndef test_AC_drillbase_001(api, record_property):\n'
          '    record_property("wi", "AC-drillbase-001")\n    status, _ = api.get("/drillbase")\n    assert status == 200  # AC-drillbase-001/1\n')
    write(wt, "acceptance/drillbase/trace.yaml", yaml.safe_dump({"schema": "factory/trace@1", "scenarios": {"AC-drillbase-001": {"level": "api", "then": [
        {"line": 1, "kind": "positive", "test": "test_AC_drillbase_001", "file": "acceptance/drillbase/test_drillbase.py"}]}}}, sort_keys=False))


def edit(rel: str, old: str, new: str):
    def apply(wt: Path) -> None:
        text = (wt / rel).read_text(encoding="utf-8")
        if text.count(old) != 1:
            raise RuntimeError(f"{rel}: `{old}` tam bir kez geçmeli")
        write(wt, rel, text.replace(old, new))
    return apply


def failures(body: str) -> dict[str, str]:
    """gate-policy yorumundaki başarısız (enforce) kurallar: ad -> açıklama. intent-lint'inkiler `intent-lint/<kural>` diye gelir."""
    out, prefix = {}, ""
    for ln in body.splitlines():
        if ln.startswith("### "):
            prefix = "intent-lint/" if "intent-lint" in ln else ""
        m = re.match(r"^\| ❌ \| `([^`]+)` \| (.*)$", ln)
        if m:
            key = prefix + m.group(1)
            out[key] = (out[key] + " ¦ " if key in out else "") + m.group(2)
    return out


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    policy, gh = Policy(), GitHub()
    org = policy.projects["org"]
    full = sys.argv[1] if len(sys.argv) > 1 else f"{org}/{next(iter(policy.projects['projects'].values()))['hub']}"
    name, apps, ok = full.split("/")[1], AppTokens(policy, home()), True
    author, code = ("factory drill", policy.identity["bootstrap_commit_email"]), "services/api/src/app/server.py"

    def check(what: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        ok &= bool(good)
        print(f"{'✅' if good else '❌'} {what}: {detail}", flush=True)

    def comment_in(rel: str):
        return lambda wt: write(wt, rel, (wt / rel).read_text(encoding="utf-8").rstrip("\n") + "\n# drill\n")

    trailer = f"\n\nFactory-Work-Item: {WI}\n"
    spec = "openspec/changes/add-drillbase/specs/drillbase/spec.md"
    # ad, rol (None: insan), branch, base, değişiklik, commit mesajı, başarısız olması beklenen kurallar, açıklamada aranan metin
    cases = [
        ("correlation-id: branch", "coder", "drill/faz1-idsiz", "main", comment_in(code), "drill: ID'siz branch",
         {"correlation-id", "scope"} | VERDICTS, ("correlation-id", "branch adı")),
        ("correlation-id: trailer", "coder", f"wi/{WI}/trailer", BASE, comment_in(code), "drill: trailer'sız commit",
         {"correlation-id"} | VERDICTS, ("correlation-id", "trailer'ı eksik")),
        ("acceptance-coverage", "test-writer", f"wi/{WI}/coverage", BASE, partial_tests, "drill: eksik acceptance test" + trailer,
         {"acceptance-coverage", "verifier-verdict"}, ("acceptance-coverage", "AC-drillbase-002")),
        ("spec-integrity", "test-writer", f"wi/{WI}/integrity", BASE, edit(spec, "HTTP status 404 döner", "HTTP status 200 döner"), "drill: onaylı example değişti" + trailer,
         {"spec-integrity", "path-ownership"}, ("spec-integrity", spec)),
        ("path-ownership", "test-writer", f"wi/{WI}/deploy", BASE, comment_in("deploy/adapter.py"), "drill: test writer deploy adapter'ına yazdı" + trailer,
         {"path-ownership"}, ("path-ownership", "`test-writer` rolü `human` class'ına yazamaz")),
        ("open-questions", "intent-agent", f"wi/{WI_Q}/spec", "main", lambda wt: write_change(wt, name, "drillsoru", WI_Q, ["Ping cevabı ne olmalı?"]),
         f"drill: açık soru\n\nFactory-Work-Item: {WI_Q}\n", {"intent-lint", "intent-lint/open-questions", "point1-approval"}, ("intent-lint/open-questions", "1 açık soru")),
        ("factory-yaml", None, "drill/faz1-manifest", "main",
         lambda wt: [edit("factory.yaml", "work_item_usd: 5", "work_item_usd: 50")(wt), edit("factory.yaml", "nondeterministic_repeat: 3", "nondeterministic_repeat: 1")(wt)],
         "drill: fabrika varsayılanını genişleten factory.yaml", {"factory-yaml"}, ("factory-yaml", "budget cap'inin")),
    ]
    opened: dict[str, tuple[int, str]] = {}
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            repo = Repo(full, Path(tmp), gh.token)
            repo.sync()
            left = [b for b in [BASE, *(c[2] for c in cases)] if repo.has_branch(b)]
            if left:
                raise SystemExit(f"önceki drill'den kalan branch'ler var, önce silin: {left}")
            repo.commit_and_push(BASE, "origin/main", lambda wt: write_change(wt, name, "drillbase", WI), f"drill: onaylı change{trailer}", author)
            for title, role, branch, base, apply, msg, _, _ in cases:
                tok = apps.token(role, full) if role else gh.token
                sha = repo.commit_and_push(branch, f"origin/{base}", apply, msg, author, token=tok)
                pr = GitHub(tok).post(f"repos/{full}/pulls", {"title": f"drill: {title} (merge edilmez)", "head": branch, "base": base, "body": NOTE})["number"]
                opened[title] = (pr, sha)
                gh.post(f"repos/{full}/actions/workflows/factory-checks.yml/dispatches", {"ref": "main", "inputs": {"pr": str(pr)}})
            wf = f"wi/{WI}/workflow"
            try:
                repo.commit_and_push(wf, f"origin/{BASE}", comment_in(".github/workflows/ci.yml"), f"drill: test writer CI config'ine yazdı{trailer}", author, token=apps.token("test-writer", full))
                gh.delete(f"repos/{full}/git/refs/heads/{wf}")
                check("path-ownership: CI workflow'una push", False, "push edildi (beklenmiyordu; silindi)")
            except GitError as e:
                check("path-ownership: CI workflow'una push", "workflow" in str(e) and "permission" in str(e), str(e)[-230:].replace("\n", " "))
        print("PR'lar: " + ", ".join(f"{t} #{n}" for t, (n, _) in opened.items()), flush=True)

        # factory-policy'ye yazma: App'lerin hiçbiri branch açamaz. Beklenmedik başarıda branch hemen silinir.
        policy_repo = f"{org}/factory-policy"
        head = gh.get(f"repos/{policy_repo}/branches/main")["commit"]["sha"]
        for role in ("intent-agent", "test-writer", "coder", "verifier", "code-reviewer", "archive", "orchestrator"):
            ref = f"drill/faz1-{role}"
            tok = apps.org_token(role, org) if role == "orchestrator" else apps.token(role, full)
            try:
                GitHub(tok).post(f"repos/{policy_repo}/git/refs", {"ref": f"refs/heads/{ref}", "sha": head})
                gh.delete(f"repos/{policy_repo}/git/refs/heads/{ref}")
                check(f"policy-write: {role}", False, "branch açtı (beklenmiyordu; silindi)")
            except GitHubError as e:
                check(f"policy-write: {role}", e.status in (403, 404), f"HTTP {e.status}")

        ctx, waiting, deadline = policy.identity["status_contexts"]["gate_policy"], {c[0]: c for c in cases}, time.time() + 600
        while waiting and time.time() < deadline:
            time.sleep(8)
            for title, case in list(waiting.items()):
                pr, sha = opened[title]
                st = next((s for s in gh.paginate(f"repos/{full}/commits/{sha}/statuses") if s["context"] == ctx), None)
                body = next((c["body"] for c in gh.paginate(f"repos/{full}/issues/{pr}/comments") if "factory:gate-policy" in (c.get("body") or "")), "") if st else ""
                if not body:
                    continue
                del waiting[title]
                got, (rule, text) = failures(body), case[7]
                check(f"{title} (#{pr})", st["state"] == "failure" and set(got) == case[6] and text in got.get(rule, ""),
                      f"başarısız kurallar {sorted(got)}" + ("" if set(got) == case[6] else f"; beklenen {sorted(case[6])}") + f"\n     {rule}: {got.get(rule, 'yok')}")
                if case[3] == "main" and st["state"] == "failure":
                    try:
                        gh.put(f"repos/{full}/pulls/{pr}/merge", {"merge_method": "merge", "sha": sha})
                        check(f"{title}: merge reddedilir", False, "KABUL EDİLDİ (beklenmiyordu)")
                    except GitHubError as e:
                        check(f"{title}: merge reddedilir", e.status == 405, f"HTTP {e.status}")
        for title in waiting:
            check(title, False, "gate-policy sonucu 10 dakikada gelmedi")
    finally:
        for pr, _ in opened.values():
            gh.patch(f"repos/{full}/pulls/{pr}", {"state": "closed"})
        for b in [*(c[2] for c in cases), BASE]:
            try:
                gh.delete(f"repos/{full}/git/refs/heads/{b}")
            except GitHubError:
                pass
    print("SONUÇ:", "geçti" if ok else "BAŞARISIZ")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
