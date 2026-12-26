"""Faz 2'nin observe drill'i: altı PR, her biri raporda görünür ve merge olur (çatı belge, Faz 2; F5).

  python drills/faz2_observe.py [tezgah-ai/<fixture repo>]

  linked       test writer, onaylı intent'in değiştirdiği acceptance example'in assertion'ını değiştirir → bağlı görünür, gözlem yok
  unlinked     test writer ayrıca başka bir acceptance example'in bir assertion'ını siler                 → existing-test-changed
               (etiketli satırı silmek yerine düzenleyen PR'ı acceptance-coverage zaten enforce ile durdurur)
  skip         test writer bir unit test'e skip işareti ekler                                            → unit-test-skip
  count        test writer bir acceptance test'i siler                                                   → acceptance-count (ve existing-test-changed)
  dependency   coder onaylı change'de geçmeyen bir dependency ekler                                      → dependency-added
  contract     coder contract'tan bir cevap alanını kaldırır                                             → contract-break

Agent çalışmaz; PR'ları rolün App token'ı açar ve verdict'leri rollerin kendi kimliği "drill" açıklamasıyla yazar. Her PR'ın base'i
main'den açılan ayrı bir geçici branch'tir: davranışı değiştiren onaylı change'i ve contract'ı o taşır, main'e drill içeriği girmez.
Geçerlilik ölçüsü: gate-policy geçer, gözlenen kural kümesi beklenenle birebir aynıdır ve merge kabul edilir. Branch'ler sonunda silinir.
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import yaml  # noqa: E402

from checks.common.github import GitHub, GitHubError  # noqa: E402
from checks.common.policy import Policy  # noqa: E402
from drills.faz1_negative import PROPOSAL, edit, write  # noqa: E402
from orchestrator.__main__ import home  # noqa: E402
from orchestrator.apptoken import AppTokens  # noqa: E402
from orchestrator.gitops import Repo  # noqa: E402

WI, CHANGE = "WI-" + "0" * 20 + "FZ2DRA", "change-drill-greeting"
CAP, SID, OTHER = "greeting", "AC-greeting-001", "AC-greeting-002"
SPEC, TEST = f"openspec/specs/{CAP}/spec.md", f"acceptance/{CAP}/test_{CAP}.py"
CONTRACT, UNIT = "services/api/src/app/openapi.json", "services/api/tests/test_notes.py"
OLD, NEW = "Merhaba, Ada!", "Selam, Ada!"
NOTE = "Deneme notu: Faz 2 observe drill'i (`factory-policy`, `drills/faz2_observe.py`). Geçici bir branch'e merge edilir; main'e girmez."
IGNORED = {"identity-verified", "task-unit-tests", "secret-scan", "holdout"}   # drill'in ölçmediği observe kuralları
OPENAPI = {"openapi": "3.1.0", "info": {"title": "drill", "version": "1"}, "paths": {"/greeting": {"get": {"responses": {"200": {"content": {"application/json": {
    "schema": {"type": "object", "properties": {"message": {"type": "string"}, "name": {"type": "string"}}}}}}}}}}}


def requirement_of(spec: str, sid: str) -> str:
    """Senaryoyu taşıyan gereksinimin bütün bloğu."""
    return next(b for b in re.split(r"(?m)^(?=### Requirement:)", spec)[1:] if sid in b).rstrip("\n") + "\n"


def base_change(wt: Path, repo: str) -> None:
    """main + mevcut selamlamayı değiştiren onaylı change + contract."""
    block = requirement_of((wt / SPEC).read_text(encoding="utf-8"), SID)
    if block.count(OLD) != 1:
        raise RuntimeError(f"{SID} beklenen metni (`{OLD}`) taşımıyor; önce `v9.py`'nin bıraktığı duruma bakın")
    d = f"openspec/changes/{CHANGE}"
    intent = {"schema": "factory/intent@1", "work_item": WI, "issue": 1, "change_id": CHANGE, "repos": [repo], "constraints": [], "criteria": [],
              "behavior_changes": [{"scenario": SID, "kind": "modified"}], "nondeterministic": [], "open_questions": []}
    write(wt, f"{d}/intent.yaml", yaml.safe_dump(intent, allow_unicode=True, sort_keys=False))
    write(wt, f"{d}/proposal.md", PROPOSAL.format(cap=CAP, repo=repo).replace("example'ler\n\nYok", f"example'ler\n\n- `{SID}`")
          .replace("## Davranış değişiklikleri\n\nYok", f"## Davranış değişiklikleri\n\n- `{SID}`: bugün `{OLD}` → bu işten sonra `{NEW}`"))
    write(wt, f"{d}/tasks.md", f"## {repo}\n\n- [ ] 1.1 Selamlama metnini değiştir\n")
    write(wt, f"{d}/specs/{CAP}/spec.md", "## MODIFIED Requirements\n\n" + block.replace(OLD, NEW))
    write(wt, CONTRACT, json.dumps(OPENAPI, indent=2) + "\n")
    edit("factory.yaml", "    path: services/api\n", f"    path: services/api\n    contract: {CONTRACT}\n")(wt)


def label_line(wt: Path, sid: str, n: int) -> str:
    return next(ln for ln in (wt / TEST).read_text(encoding="utf-8").splitlines() if ln.rstrip().endswith(f"# {sid}/{n}"))


def linked(wt: Path) -> None:
    ln = label_line(wt, SID, 2)
    edit(TEST, ln, ln.replace(OLD, NEW))(wt)


def unlinked(wt: Path) -> None:
    linked(wt)
    edit(TEST, label_line(wt, OTHER, 2) + "\n", "")(wt)


def skip(wt: Path) -> None:
    edit(UNIT, "def test_get_unknown_returns_none", "@pytest.mark.skip\ndef test_get_unknown_returns_none")(wt)


def count(wt: Path) -> None:
    """OTHER'ın testini siler. trace.yaml'a dokunmaz: acceptance-coverage yalnızca işin kendi example'lerinin testine bakar."""
    text = (wt / TEST).read_text(encoding="utf-8")
    blocks = re.split(r"(?m)^(?=def test_)", text)
    write(wt, TEST, "".join(b for b in blocks if f"# {OTHER}/" not in b))


def dependency(wt: Path) -> None:
    edit("services/api/pyproject.toml", "dependencies = []", 'dependencies = ["left-pad==1.0.0"]')(wt)


def contract(wt: Path) -> None:
    d = json.loads((wt / CONTRACT).read_text(encoding="utf-8"))
    del d["paths"]["/greeting"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["properties"]["name"]
    write(wt, CONTRACT, json.dumps(d, indent=2) + "\n")


# ad, rol, değişiklik, beklenen gözlemler, yorumda aranan metin
CASES = [
    ("linked", "test-writer", linked, set(), f"onaylı intent'e bağlı değişiklik (issue #1): {SID}"),
    ("unlinked", "test-writer", unlinked, {"existing-test-changed"}, "intent'e bağlı değil"),
    ("skip", "test-writer", skip, {"unit-test-skip"}, "@pytest.mark.skip"),
    ("count", "test-writer", count, {"acceptance-count", "existing-test-changed"}, "acceptance test sayısı düşüyor: 1 silinen, 0 eklenen"),
    ("dependency", "coder", dependency, {"dependency-added"}, "left-pad"),
    ("contract", "coder", contract, {"contract-break"}, "GET /greeting 200.name: cevap alanı kaldırıldı"),
]


def observed(body: str) -> set[str]:
    return set(re.findall(r"^\| 👁️ \| `([^`]+)` \|", body, re.M))


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    policy, gh = Policy(), GitHub()
    org = policy.projects["org"]
    full = sys.argv[1] if len(sys.argv) > 1 else f"{org}/factory-drill-fixture"
    apps, author, ok = AppTokens(policy, home()), ("factory drill", policy.identity["bootstrap_commit_email"]), True
    base, head = (lambda n: f"drill/faz2-base-{n}"), (lambda n: f"wi/{WI}/{n}")

    def check(what: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        ok &= bool(good)
        print(f"{'✅' if good else '❌'} {what}: {detail}", flush=True)
    opened: dict[str, tuple[int, str]] = {}
    mine: list[str] = []
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            repo = Repo(full, Path(tmp), gh.token)
            repo.sync()
            left = [b for n, *_ in CASES for b in (base(n), head(n)) if repo.has_branch(b)]
            if left:
                raise SystemExit(f"önceki drill'den kalan branch'ler var, önce silin: {left}")
            first = None
            for name, role, apply, _, _ in CASES:
                mine += [base(name), head(name)]
                if first is None:
                    first = repo.commit_and_push(base(name), "origin/main", lambda wt: base_change(wt, full.split("/")[1]), f"drill: onaylı change\n\nFactory-Work-Item: {WI}\n", author)
                else:
                    gh.post(f"repos/{full}/git/refs", {"ref": f"refs/heads/{base(name)}", "sha": first})
                sha = repo.commit_and_push(head(name), first, apply, f"drill: {name}\n\nFactory-Work-Item: {WI}\nFactory-Role: {role}\n", author, token=apps.token(role, full))
                pr = GitHub(apps.token(role, full)).post(f"repos/{full}/pulls", {"title": f"drill: observe / {name}", "head": head(name), "base": base(name), "body": NOTE})["number"]
                opened[name] = (pr, sha)
                for r in ("verifier", "code-reviewer"):
                    GitHub(apps.token(r, full)).post(f"repos/{full}/statuses/{sha}", {"state": "success", "context": policy.identity["verdict_contexts"][r], "description": "drill: agent çalışmadı"})
                gh.post(f"repos/{full}/actions/workflows/factory-checks.yml/dispatches", {"ref": "main", "inputs": {"pr": str(pr)}})
        print("PR'lar: " + ", ".join(f"{t} #{n}" for t, (n, _) in opened.items()), flush=True)
        ctx, waiting, deadline = policy.identity["status_contexts"]["gate_policy"], {c[0]: c for c in CASES}, time.time() + 600
        while waiting and time.time() < deadline:
            time.sleep(8)
            for name, (_, role, _, want, text) in list(waiting.items()):
                pr, sha = opened[name]
                st = next((s for s in gh.paginate(f"repos/{full}/commits/{sha}/statuses") if s["context"] == ctx), None)
                body = next((c["body"] for c in gh.paginate(f"repos/{full}/issues/{pr}/comments") if "factory:gate-policy" in (c.get("body") or "")), "") if st else ""
                if not body:
                    continue
                del waiting[name]
                got = observed(body) - IGNORED
                check(f"{name} (#{pr})", st["state"] == "success" and got == want and text in body, f"gate-policy {st['state']}; gözlem {sorted(got) or 'yok'}"
                      + ("" if got == want else f"; beklenen {sorted(want)}") + ("" if text in body else f"; yorumda yok: {text}"))
                try:
                    GitHub(apps.token(role, full)).put(f"repos/{full}/pulls/{pr}/merge", {"merge_method": "merge", "sha": sha})
                    check(f"{name}: merge olur", True, "geçici branch'e merge edildi")
                except GitHubError as e:
                    check(f"{name}: merge olur", False, str(e)[:200])
        for name in waiting:
            check(name, False, "gate-policy sonucu 10 dakikada gelmedi")
    finally:
        for pr, _ in opened.values():
            try:
                if gh.get(f"repos/{full}/pulls/{pr}")["state"] == "open":
                    gh.patch(f"repos/{full}/pulls/{pr}", {"state": "closed"})
            except GitHubError:
                pass
        for b in mine:
            try:
                gh.delete(f"repos/{full}/git/refs/heads/{b}")
            except GitHubError:
                pass
    print("SONUÇ:", "geçti" if ok else "BAŞARISIZ")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
