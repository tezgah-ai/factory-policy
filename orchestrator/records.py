"""Biten işlerin kalıcı kaydı: private kayıt reposuna iş başına audit log, CI raporları ve kayıt veritabanının kopyası.

  jobs/<hub>/<issue>-<change>/work-item.json      iş kaydı
  jobs/<hub>/<issue>-<change>/audit.jsonl         işin audit log'u
  jobs/<hub>/<issue>-<change>/reports/<n>-<repo>-<tür>-<koşu>/   CI artifact'inin dosyaları
  db/factory.db                                   son kopya; eskileri git geçmişindedir

GitHub artifact'leri 14 günde siler. Hata hiçbir işi tutmaz; aktarım sonraki tick'lerde yeniden denenir.
Repoya operator'ın kimliği yazar: hiçbir rol App'i bu repoya erişmez.
"""
from __future__ import annotations

import json
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from checks.common.github import GitHub, GitHubError

from .gitops import Repo
from .store import WorkItem, now

RETRY_SECONDS = 600


def job_dir(wi: WorkItem) -> str:
    change = re.sub(r"[^A-Za-z0-9._-]", "-", wi.data.get("change_id") or "")
    return f"jobs/{wi.repo.split('/')[1]}/{wi.issue:04d}" + (f"-{change}" if change else "")


def runs(wi: WorkItem, rows: list[dict]) -> list[tuple[str, str, int, str]]:
    """Audit log'daki CI koşuları, sırayla: (repo, tür, koşu ID'si, artifact adı)."""
    out = []
    for r in rows:
        d, kind = r["detail"], {"ci.result": "ci", "acceptance.result": "acceptance", "holdout.result": "holdout"}.get(r["event"])
        if kind and d.get("run"):
            repo = d.get("repo") or wi.repo
            if kind == "holdout":
                repo = (wi.data.get("holdout") or {}).get("repo") or repo
            out.append((repo, kind, int(str(d["run"]).rstrip("/").split("/")[-1]), "holdout-reports" if kind == "holdout" else "factory-reports"))
    if wi.data.get("deploy_run"):
        out.append((wi.repo, "deploy", int(wi.data["deploy_run"].rstrip("/").split("/")[-1]), "factory-deploy"))
    return list(dict.fromkeys(out))


def export(o, wi: WorkItem, dest: Path) -> dict:
    """İşin kaydını `dest` klasörüne yazar. Silinmiş artifact'ler `missing` listesine girer; başka hata yükselir."""
    rows = o.store.audit_rows(wi.id, 1_000_000)
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    (dest / "audit.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    o.gh.token   # App token'ı thread'lerden önce hazırlanır

    def fetch(job) -> str | None:
        i, (repo, kind, run, name) = job
        sub = f"{i:02d}-{repo.split('/')[1]}-{kind}-{run}"
        try:
            ok = o.reports(repo, run, dest / "reports" / sub, name=name)
            shutil.rmtree(dest / "reports" / sub / "evidence", ignore_errors=True)   # görüntüler issue'dadır; kayıt reposunu büyütmez
        except GitHubError as e:
            if e.status not in (404, 410):
                raise
            ok = False
        return None if ok else sub
    todo = list(enumerate(runs(wi, rows), 1))
    with ThreadPoolExecutor(4) as pool:
        missing = [m for m in pool.map(fetch, todo) if m]
    info = {k: getattr(wi, k) for k in ("id", "project", "repo", "issue", "state", "step", "cost_usd", "policy_sha", "created", "updated")}
    (dest / "work-item.json").write_text(json.dumps(info | {"data": wi.data, "missing_reports": missing}, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"reports": len(todo) - len(missing), "missing": missing}


class Records:
    def __init__(self, o, gh: GitHub | None = None):
        self.o, self._gh, self._next, self._error = o, gh, 0.0, ""

    @property
    def gh(self) -> GitHub:
        if self._gh is None:
            self._gh = GitHub()   # operator
        return self._gh

    def pending(self) -> list[WorkItem]:
        return [w for w in self.o.store.all() if ((w.state == "cancelled" and not w.step) or (w.state == "deployed_test" and w.step == "done")) and not w.data.get("records")]

    def publish(self) -> int:
        """Bekleyen kayıtları tek commit'te aktarır; aktarılan iş sayısını döndürür. Tick başına en çok `records_per_tick` iş."""
        lim = self.o.policy.limits["orchestrator"]
        todo = self.pending()[:lim["records_per_tick"]] if lim["records_repo"] and time.time() >= self._next else []
        if not todo:
            return 0
        full = f"{self.o.org}/{lim['records_repo']}"
        try:
            if not self.gh.get(f"repos/{full}")["private"]:   # kayıtlar holdout senaryolarının adlarını taşır
                raise RuntimeError(f"{full} private değil; kayıt yazılmadı")
            repo, done = Repo(full, self.o.home, self.gh.token), {}
            repo.sync()

            def apply(wt: Path) -> None:
                for w in todo:
                    done[w.id] = export(self.o, w, wt / job_dir(w))
                (wt / "db").mkdir(exist_ok=True)
                self.o.store.copy_to(wt / "db" / "factory.db")
            sha = repo.commit_and_push("main", "origin/main", apply, "kayıt: " + ", ".join(f"{w.repo.split('/')[1]}#{w.issue}" for w in todo) + "\n",
                                       ("factory records", self.o.policy.identity["bootstrap_commit_email"]))
        except Exception as e:
            self._next, err = time.time() + RETRY_SECONDS, f"{type(e).__name__}: {e}"[:300]
            if err != self._error:   # aynı hata ardı ardına bir kez yazılır
                self.o.store.audit(None, "orchestrator", "error", {"where": "records", "error": err})
            self._error = err
            return 0
        self._error = ""
        for w in todo:
            w.data["records"] = {"commit": sha, "at": now()}
            self.o.store.save(w)
            self.o.store.audit(w.id, "orchestrator", "records.published", {"repo": full, "commit": sha, "path": job_dir(w)} | done[w.id])
        return len(todo)
