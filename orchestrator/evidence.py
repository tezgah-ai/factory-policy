"""Biten işin kanıtı: senaryo başına ekran görüntüsü ya da API cevabı, intent issue'sunda.

Görüntüler merge edilen kodun son yeşil acceptance koşusundan gelir (`checks/evidence/factory_evidence.py`), hub'ın `evidence`
branch'ine yazılır ve issue yorumundan commit SHA'sıyla gösterilir: GitHub API'si yoruma dosya ekletmez. Repoya operator'ın kimliği
yazar; hiçbir rol App'i kullanılmaz. Hata hiçbir işi tutmaz, sonraki tick'lerde yeniden denenir.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import time
from pathlib import Path

from checks.common.github import GitHub, GitHubError

from .gitops import Repo
from .records import RETRY_SECONDS, runs
from .store import WorkItem, now

BRANCH = "evidence"
OPEN_IMAGES = 6         # yorumda açık duran görüntü; kalanı katlanır
LIMIT = 60_000          # GitHub yorum sınırı 65.536 karakterdir


def code(value) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return (text[:500] + " …" if len(text) > 500 else text).replace("```", "'''")


def render(own: dict[str, str], rows: list[dict], url: str, run: str) -> str:
    by = {i: [r for r in rows if i in r["scenarios"]] for i in own}
    passed = [i for i, rs in by.items() if rs and all(r["outcome"] == "passed" for r in rs)]
    out = [f"📸 **Kanıt.** Bu işin {len(own)} senaryosundan {len(passed)} tanesi test edildi ve geçti ([koşu]({run})). "
           "Görüntü, testin bittiği andaki ekrandır; veriler test verisidir.\n"]
    missing = [i for i, rs in by.items() if not rs]
    if missing:
        out.append("⚠️ Kanıtı bulunmayan senaryolar: " + ", ".join(f"`{i}`" for i in missing) + "\n")
    shown, more, api, seen = [], [], [], set()
    for i, rs in by.items():
        for r in rs:
            mark = "✅" if r["outcome"] == "passed" else "❌"
            for img in r["images"]:
                if img not in seen:
                    seen.add(img)
                    names = "<br>".join(f"{mark} <code>{s}</code> {own[s]}" for s in r["scenarios"] if s in own)
                    (shown if len(shown) < OPEN_IMAGES else more).append(f"{names}\n\n<img src=\"{url}/{img}\" width=\"560\">\n")
            if not r["images"]:
                last = r["calls"][-1] if r["calls"] else None
                api.append(f"{mark} `{i}` {own[i]}" + (f"\n```\n{last['method']} {last['path']}" + (f"\n{code(last['body'])}" if last.get("body") is not None else "")
                                                         + f"\n→ {last['status']} {code(last['answer'])}\n```" if last else f" (test: `{r['test']}`)"))
    out += shown
    for title, items in ((f"{len(more)} görüntü daha", more), (f"Ekranı olmayan {len(api)} senaryo: son istek ve cevap", api)):
        if items:
            body, left = "", len(items)
            for x in items:
                if len("\n".join(out)) + len(body) + len(x) > LIMIT - 500:
                    break
                body, left = body + x + "\n\n", left - 1
            out.append(f"<details><summary>{title}</summary>\n\n{body}" + (f"… ve {left} tane daha (koşunun raporunda).\n\n" if left else "") + "</details>\n")
    return "\n".join(out)


def screens(reports: Path, own: dict[str, str], limit: int) -> dict[str, bytes | str]:
    """İncelenen commit'in ekranları, code reviewer'ın girdisi olarak: `screens/<n>.jpg` ve hangi ekranın hangi senaryo olduğunu yazan liste.
    Sınır aşılırsa senaryolar listeye eşit aralıkla dağıtılarak seçilir; aynı görüntü bir kez verilir."""
    seen, rows = set(), []
    for p in sorted((reports / "evidence").glob("*.json")):
        row = json.loads(p.read_text(encoding="utf-8"))
        ids = [i for i in row["scenarios"] if i in own]
        for img in row["images"] if ids and row["outcome"] == "passed" else []:
            f = reports / "evidence" / img
            if f.is_file() and (h := hashlib.sha256(f.read_bytes()).hexdigest()) not in seen:
                seen.add(h)
                rows.append((ids, f))
    rows.sort(key=lambda r: r[0])
    if limit <= 0 or not rows:
        return {}
    if len(rows) > limit:
        rows = [rows[i * len(rows) // limit] for i in range(limit)]
    out: dict[str, bytes | str] = {f"screens/{n}.jpg": f.read_bytes() for n, (_, f) in enumerate(rows, 1)}
    out["screens.md"] = "\n".join(f"- `input/screens/{n}.jpg`: " + "; ".join(f"`{i}` {own[i]}" for i in ids) for n, (ids, _) in enumerate(rows, 1)) + "\n"
    return out


class Evidence:
    def __init__(self, o, gh: GitHub | None = None):
        self.o, self._gh, self._next = o, gh, {}

    @property
    def gh(self) -> GitHub:
        if self._gh is None:
            self._gh = GitHub()   # operator
        return self._gh

    def pending(self) -> list[WorkItem]:
        return [w for w in self.o.store.all() if w.state == "deployed_test" and w.step == "done" and w.data.get("evidence") == "pending" and time.time() >= self._next.get(w.id, 0)]

    def publish(self) -> int:
        """Tick başına en çok bir işin kanıtını yayımlar."""
        for w in self.pending()[:1]:
            tmp = Path(tempfile.mkdtemp(prefix="factory-evidence-"))
            try:
                w.data["evidence"] = self.one(w, tmp)
                self.o.store.save(w)
                self.o.store.audit(w.id, "orchestrator", "evidence.published", w.data["evidence"])
                return 1
            except Exception as e:
                tries = w.data["evidence_tries"] = w.data.get("evidence_tries", 0) + 1
                self._next[w.id] = time.time() + RETRY_SECONDS
                if tries >= 5:
                    w.data["evidence"] = {"error": str(e)[:300]}
                self.o.store.save(w)
                self.o.store.audit(w.id, "orchestrator", "error", {"where": "evidence", "error": f"{type(e).__name__}: {e}"[:300]})
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        return 0

    def one(self, w: WorkItem, tmp: Path) -> dict:
        own = w.data.get("own_scenarios") or {}
        got = self.collect(w, tmp)
        if not own or not got:
            return {"images": 0, "scenarios": len(own), "at": now(), "skipped": "koşunun raporunda kanıt yok" if own else "işin kendi senaryosu yok"}
        run, folder, repo_run = got
        rows = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("*.json"))]
        rows = [r for r in rows if set(r["scenarios"]) & set(own)]
        images = sorted({i for r in rows for i in r["images"] if (folder / i).is_file()})
        for r in rows:
            r["images"] = [i for i in r["images"] if i in images]
        at, sha = f"{w.issue:04d}", ""
        if images:
            repo = Repo(w.repo, self.o.home / "evidence", self.gh.token)
            repo.sync()
            first = not repo.has_branch(BRANCH)

            def apply(wt: Path) -> None:
                if first:   # branch yalnızca kanıt taşır, ürün kodunun kopyasını değil
                    for p in wt.iterdir():
                        if p.name != ".git":
                            shutil.rmtree(p) if p.is_dir() else p.unlink()
                    (wt / "README.md").write_text("Biten işlerin ekran görüntüleri. Fabrika yazar; klasör adı intent issue'sunun numarasıdır.\n", encoding="utf-8")
                shutil.rmtree(wt / at, ignore_errors=True)
                (wt / at).mkdir()
                for i in images:
                    shutil.copy(folder / i, wt / at / i)
            sha = repo.commit_and_push(BRANCH, "origin/main", apply, f"kanıt: #{w.issue}\n", ("factory evidence", self.o.policy.identity["bootstrap_commit_email"])) or repo.sha(f"origin/{BRANCH}")
        self.o.comment(w.repo, w.issue, render(own, rows, f"https://raw.githubusercontent.com/{w.repo}/{sha}/{at}", f"https://github.com/{repo_run}/actions/runs/{run}"))
        covered = {i for r in rows for i in r["scenarios"]} & set(own)
        return {"images": len(images), "scenarios": len(own), "covered": len(covered), "run": run, "commit": sha, "at": now()}

    def collect(self, w: WorkItem, tmp: Path) -> tuple[int, Path, str] | None:
        """Merge edilen kodun son koşusu; kanıt taşımayan koşular (arşiv, unit test) atlanır."""
        for n, (repo, kind, run, name) in enumerate(reversed(runs(w, self.o.store.audit_rows(w.id, 1_000_000)))):
            if kind not in ("ci", "acceptance") or repo != w.repo:
                continue
            dest = tmp / str(n)
            try:
                ok = self.o.reports(repo, run, dest, name=name)
            except GitHubError as e:
                if e.status not in (404, 410):
                    raise
                ok = False
            if ok and list((dest / "evidence").glob("*.json")):
                return run, dest / "evidence", repo
        return None
