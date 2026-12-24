"""Orchestrator: work item state machine'i (çatı belge, Faz 1; tek repolu işler).

  intent → spec → tests_red → build → verify → merged_test → deployed_test    (+ parked, cancelled)

Orchestrator GitHub'ı poll eder; her `tick` her iş için en çok bir adım atar. İş akışı mantığı buradadır;
rol, izin, sınır ve mod kararları factory-policy verisinden okunur. Her transition audit log'a yazılır.
"""
from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import yaml

from checks import factory_yaml, tests_red
from checks.common.github import GitHub, GitHubError
from checks.common.policy import Policy
from checks.common.spec import BRANCH, Change, find_change_by_work_item, list_changes
from checks.gate_policy import kill_switch_on

from . import sessions
from .gitops import Repo
from .store import Store, WorkItem

MARK = "<!-- factory:orchestrator -->"
SEVERITY = ["low", "medium", "high", "critical"]


def ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class Orchestrator:
    def __init__(self, home: Path, policy: Policy | None = None, gh: GitHub | None = None):
        self.home = Path(home)
        self.policy = policy or Policy()
        self.store = Store(self.home)
        self.org = self.policy.projects["org"]
        self._apps = None
        # Orchestrator'ın kendi kimliği: kendi App'i (identity.yaml, orchestrator_identity: app) ya da operator token'ı.
        self.as_app = gh is None and self.policy.identity.get("mode") == "apps" and self.policy.identity.get("orchestrator_identity") == "app"
        self.gh = gh or (GitHub(lambda: self.apps.org_token("orchestrator", self.org)) if self.as_app else GitHub())
        self._repos: dict[str, Repo] = {}
        self._kill: tuple[float, bool] = (0.0, True)
        self._untracked_gate: dict[str, float] = {}   # head SHA -> gate-policy'nin istendiği an
        self._discover_error = ""
        self.policy_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.policy.root, capture_output=True, text=True).stdout.strip()

    # --- yardımcılar ---------------------------------------------------------------------
    def repo(self, full: str) -> Repo:
        if full not in self._repos:
            self._repos[full] = Repo(full, self.home, lambda: self.gh.token)
        return self._repos[full]

    def kill_switch(self) -> bool:
        lim = self.policy.limits["orchestrator"]
        if time.time() - self._kill[0] > lim["kill_switch_cache_seconds"]:
            try:
                val = self.gh.get(f"orgs/{self.org}/actions/variables/{lim['kill_switch_variable']}")["value"]
            except Exception:
                val = None  # okunamayan değer açık sayılır (G6)
            on = kill_switch_on(val)
            last = self.store.last_event("kill_switch")
            prev = last["detail"].get("on") if last else None
            if prev != on:   # yalnızca değişiklik yazılır: son kaydın zamanı switch'in son değiştiği andır
                self.store.audit(None, "orchestrator", "kill_switch", {"on": on, "value": val})
                if prev is not None and on:
                    self.regate_open_prs("kill switch açıldı")
                if not on:
                    self._untracked_gate.clear()
            self._kill = (time.time(), on)
        return self._kill[1]

    def kill_off_at(self) -> str:
        """Kill switch'in en son kapandığı an (ISO); açıkken ya da kayıt yoksa ''."""
        last = self.store.last_event("kill_switch")
        return last["ts"] if last and last["detail"].get("on") is False else ""

    def stale_after_kill(self, st: dict | None) -> bool:
        """Sonuç başarısız ve kill switch kapanmadan önce yazılmış: switch yüzünden başarısız olmuş olabilir, yenilenir."""
        off = self.kill_off_at()
        return bool(st and off and st.get("state") != "success" and st.get("created_at") and ts(st["created_at"]) < ts(off))

    def regate_open_prs(self, reason: str) -> int:
        """Bütün açık PR'larda gate-policy'yi yeniden ister. Kill switch açılınca çağrılır: check'i önceden geçmiş PR'ın
        sonucu da başarısıza döner ve required check merge'ü tutar (M4)."""
        n = 0
        for _, full in self.project_repos():
            for pr in self.gh.paginate(f"repos/{full}/pulls", params={"state": "open"}):
                try:
                    self.gh.post(f"repos/{full}/actions/workflows/factory-checks.yml/dispatches", {"ref": "main", "inputs": {"pr": str(pr["number"])}})
                    n += 1
                except GitHubError as e:
                    self.store.audit(None, "orchestrator", "error", {"where": "regate_open_prs", "pr": pr["number"], "error": str(e)[:200]})
        self.store.audit(None, "orchestrator", "gate_policy.redispatched", {"reason": reason, "prs": n})
        return n

    def role_token(self, role: str, repo: str) -> str | None:
        """apps modunda rolün App token'ı; bootstrap modunda None (operator token'ı kullanılır)."""
        if self.policy.identity.get("mode") != "apps":
            return None
        return self.apps.token(role, repo)

    @property
    def apps(self):
        if self._apps is None:
            from .apptoken import AppTokens
            self._apps = AppTokens(self.policy, self.home)
        return self._apps

    def role_gh(self, role: str, repo: str) -> GitHub:
        """Rolün kimliğiyle GitHub istemcisi (apps modu); bootstrap modunda operator istemcisi. PR'ı rolün App'i açar (F3):
        operator hesabı kendi açmadığı spec PR'ına Approve verebilir."""
        tok = self.role_token(role, repo)
        return GitHub(tok) if tok else self.gh

    def comment(self, repo: str, number: int, body: str) -> None:
        self.gh.post(f"repos/{repo}/issues/{number}/comments", {"body": f"{MARK}\n{body}"})

    def label(self, repo: str, number: int, add: list[str] = (), remove: list[str] = ()) -> None:
        if add:
            self.gh.post(f"repos/{repo}/issues/{number}/labels", {"labels": list(add)})
        for name in remove:
            try:
                self.gh.delete(f"repos/{repo}/issues/{number}/labels/{name}")
            except GitHubError:
                pass

    def status(self, repo: str, sha: str, context: str) -> dict | None:
        for s in self.gh.paginate(f"repos/{repo}/commits/{sha}/statuses"):
            if s["context"] == context:
                return s
        return None

    def set_status(self, repo: str, sha: str, context: str, ok: bool, description: str, role: str | None = None) -> None:
        tok = self.role_token(role, repo) if role else None   # verdict'i rolün kendi kimliği yazar (apps modu)
        (GitHub(tok) if tok else self.gh).post(f"repos/{repo}/statuses/{sha}", {"state": "success" if ok else "failure", "context": context, "description": description[:140]})

    def ci_run(self, repo: str, sha: str, workflow: str = "ci") -> dict | None:
        runs = self.gh.get(f"repos/{repo}/actions/runs", params={"head_sha": sha, "per_page": 50})["workflow_runs"]
        runs = [r for r in runs if r["name"] == workflow]
        return max(runs, key=lambda r: r["run_number"] * 100 + r["run_attempt"]) if runs else None

    def reports(self, repo: str, run_id: int, dest: Path, name: str = "factory-reports") -> bool:
        arts = self.gh.get(f"repos/{repo}/actions/runs/{run_id}/artifacts")["artifacts"]
        art = next((a for a in arts if a["name"] == name), None)
        if not art:
            return False

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        req = urllib.request.Request(art["archive_download_url"], headers={"Authorization": f"Bearer {self.gh.token}", "User-Agent": "factory-policy"})
        try:
            urllib.request.build_opener(NoRedirect).open(req, timeout=60)
            return False
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location")
            if e.code not in (301, 302, 303, 307) or not loc:
                return False
        with urllib.request.urlopen(loc, timeout=120) as r:  # imzalı URL; Authorization gönderilmez
            zipfile.ZipFile(io.BytesIO(r.read())).extractall(dest)
        return True

    def dispatch_gate(self, wi: WorkItem, pr: int) -> None:
        self.gh.post(f"repos/{wi.repo}/actions/workflows/factory-checks.yml/dispatches", {"ref": "main", "inputs": {"pr": str(pr)}})
        wi.data["gate_dispatched"] = datetime.now(timezone.utc).isoformat()
        self.store.audit(wi.id, "orchestrator", "gate_policy.dispatched", {"pr": pr})

    def gate_ok(self, wi: WorkItem, sha: str, pr: int | None = None) -> bool | None:
        """Dispatch'ten sonra yazılmış gate-policy sonucu. None: henüz yok."""
        st = self.status(wi.repo, sha, self.policy.identity["status_contexts"]["gate_policy"])
        since = wi.data.get("gate_dispatched")
        if st is None or (since and ts(st["created_at"]) < ts(since).replace(microsecond=0)):
            return None
        if pr and self.stale_after_kill(st):   # kill switch açıkken yazılmış başarısız sonuç kendiliğinden yenilenir
            self.dispatch_gate(wi, pr)
            self.store.save(wi)
            return None
        return st["state"] == "success"

    def checks_green(self, repo: str, sha: str) -> bool | None:
        run = self.ci_run(repo, sha)
        if run is None or run["status"] != "completed":
            return None
        return run["conclusion"] == "success"

    def merge(self, wi: WorkItem, pr: int, title: str, role: str) -> str | None:
        """PR'ı açan rolün kimliğiyle merge eder (apps modu; F3): orchestrator'ın App'i `contents:write` taşımaz."""
        if self.kill_switch():
            return None
        gh = self.role_gh(role, wi.repo)
        try:
            r = gh.put(f"repos/{wi.repo}/pulls/{pr}/merge", {"merge_method": "merge", "commit_title": f"{title} (#{pr})",
                                                                  "commit_message": f"Factory-Work-Item: {wi.id}"})
        except GitHubError as e:
            self.store.audit(wi.id, "orchestrator", "merge.refused", {"pr": pr, "error": str(e)[:300]})
            return None
        self.store.audit(wi.id, "orchestrator", "pr.merged", {"pr": pr, "sha": r["sha"]})
        try:
            ref = self.gh.get(f"repos/{wi.repo}/pulls/{pr}")["head"]["ref"]
            gh.delete(f"repos/{wi.repo}/git/refs/heads/{ref}")
        except GitHubError:
            pass
        return r["sha"]

    def merged_elsewhere(self, wi: WorkItem, pr: int) -> str | None:
        """PR merge olmuşsa merge commit'inin SHA'sı; değilse ya da okunamadıysa None."""
        try:
            data = self.gh.get(f"repos/{wi.repo}/pulls/{pr}")
        except Exception:
            return None
        return data.get("merge_commit_sha") if data.get("merged") else None

    def park(self, wi: WorkItem, reason: str, need: str = "technical") -> None:
        wi.parked_from, wi.parked_reason = wi.state, reason
        self.store.transition(wi, "parked", "", reason)
        self.label(wi.repo, wi.issue, add=[f"needs:{need}"])
        self.comment(wi.repo, wi.issue, f"⏸️ **İş park edildi** (`{wi.parked_from}` state'inde).\n\n**Sebep:** {reason}\n\n"
                     f"Devam ettirmek için sorunu giderip issue'ya `resume` label'ını ekleyin. Kapatmak için issue'yu kapatın.")

    def cancel(self, wi: WorkItem, reason: str) -> None:
        """İşi iptal eder. Spec PR'ı merge olduysa onaylı change main'de kalır ve capability'ye yeni iş açılmasını tutar
        (one-change-per-capability); orchestrator onu silmez, issue'ya yazar (2026-12-23 drill'i)."""
        spec_merged = wi.state in ("tests_red", "build", "verify") or (wi.state == "parked" and wi.parked_from in ("tests_red", "build", "verify"))
        self.store.transition(wi, "cancelled", "", reason)
        if spec_merged and wi.data.get("change_id"):
            left = {"change": wi.data["change_id"], "work_pr": wi.data.get("work_pr"), "holdout_branch": (wi.data.get("holdout") or {}).get("branch")}
            self.store.audit(wi.id, "orchestrator", "cancelled.leftovers", left)
            try:
                self.comment(wi.repo, wi.issue, f"🛑 **İş iptal edildi** ({reason}). Geride kalanlar:\n\n"
                             f"- Onaylı change main'de duruyor: `openspec/changes/{left['change']}/`. Aynı capability'ye yeni iş açılabilmesi için "
                             f"bir insan PR'ıyla silin (ya da issue'yu yeniden açmadan önce bırakın).\n"
                             + (f"- Work item PR'ı: #{left['work_pr']} (açıksa kapatın).\n" if left["work_pr"] else "")
                             + (f"- Holdout branch'i: `{left['holdout_branch']}`.\n" if left["holdout_branch"] else ""))
            except GitHubError:
                pass

    def bump(self, wi: WorkItem, counter: str, feedback: str) -> bool:
        """Tur sayacını artırır. Sınır aşılırsa işi park eder ve False döner (loop detection)."""
        rounds = wi.data.setdefault("rounds", {})
        rounds[counter] = rounds.get(counter, 0) + 1
        wi.data["feedback"] = feedback
        limit = self.policy.limits["rounds"][counter]
        if rounds[counter] >= limit:
            self.park(wi, f"`{counter}` döngüsü {limit} turda sonuçlanmadı (loop detection). Son geri bildirim:\n\n{feedback[:1500]}")
            return False
        self.store.save(wi)
        return True

    def waited_too_long(self, wi: WorkItem, key: str) -> bool:
        started = wi.data.setdefault("waits", {}).setdefault(key, time.time())
        return time.time() - started > self.policy.limits["orchestrator"]["ci_wait_minutes"] * 60

    def clear_wait(self, wi: WorkItem) -> None:
        wi.data.pop("waits", None)

    def factory_yaml(self, repo: Repo) -> dict:
        return yaml.safe_load(repo.git("show", "origin/main:factory.yaml"))

    def session(self, wi: WorkItem, role: str, task: str, inputs: dict[str, str], branch: str | None = None, *,
                table=None, optional: bool = False) -> sessions.SessionResult | None:
        """Bir agent session'ı çalıştırır. Budget cap ve kill switch burada uygulanır.
        optional: session başarısız olursa iş park edilmez ve yeniden denenmez (observe adımları: holdout)."""
        repo = self.repo(wi.repo)
        repo.sync()
        fy = self.factory_yaml(repo)
        budget = factory_yaml.effective_budget(fy, self.policy)
        if wi.cost_usd >= budget:
            if not optional:
                self.park(wi, f"budget cap aşıldı: {wi.cost_usd:.2f} / {budget:.2f} USD")
            return None
        self.store.audit(wi.id, role, "session.started", {"branch": branch, "model": self.policy.role(role)["models"][0]})
        res = sessions.run_session(policy=self.policy, home=self.home, repo=repo, table=table or self.policy.path_table(fy), role_name=role,
                                   work_item=wi.id, task=task, inputs=inputs, branch=branch)
        wi.cost_usd += res.cost_usd
        self.store.save(wi)
        self.store.audit(wi.id, role, "session.finished", {"ok": res.ok, "request": res.request.get("type"), "changed": res.changed, "deleted": res.deleted,
                                                           "violations": res.violations, "cost_usd": round(res.cost_usd, 4), "turns": res.turns,
                                                           "seconds": res.seconds, "error": res.error, "total_cost_usd": round(wi.cost_usd, 4)})
        if not res.ok and optional:
            return None
        if not res.ok:
            fails = wi.data["session_failures"] = wi.data.get("session_failures", 0) + 1
            if fails >= self.policy.limits["session"]["lost_session_restarts"]:
                self.park(wi, f"`{role}` session'ı {fails} kez başarısız oldu: {res.error}")
            else:
                self.store.save(wi)  # geri bildirim korunur; aynı görev yeniden denenir
            return None
        wi.data["session_failures"] = 0
        return res

    # --- keşif -------------------------------------------------------------------------
    def project_repos(self) -> list[tuple[str, str]]:
        """(proje, repo) çiftleri. Faz 1: tek repolu işler; intent issue'ları projenin hub reposunda açılır."""
        return [(name, f"{self.org}/{p['hub']}") for name, p in self.policy.projects["projects"].items()]

    def discover(self) -> None:
        for project_name, full in self.project_repos():
            for issue in self.gh.paginate(f"repos/{full}/issues", params={"labels": "intent", "state": "open"}):
                if "pull_request" in issue or self.store.by_issue(full, issue["number"]):
                    continue
                if not self.policy.human_roles(user_id=issue["user"]["id"]):
                    continue  # yalnızca rol dosyasındaki insanlar intent açar
                wi = self.store.create(project_name, full, issue["number"], self.policy_sha)
                self.comment(full, issue["number"], f"🏭 Work item açıldı: `{wi.id}`. Intent agent spec'i hazırlıyor.")

    def watch_untracked_prs(self) -> None:
        """Bir work item'a ait olmayan açık PR'larda (insan PR'ı, drill) gate-policy'yi ister.

        Public repoda pull_request_target engelli olduğu için kontrol kendiliğinden koşmaz; required check olduğundan
        PR onsuz merge olamaz. Head SHA'da sonuç varsa yeniden istenmez. Kimin PR'ı için isteneceği veridir.
        """
        lim = self.policy.limits["orchestrator"]
        mode = lim.get("human_pr_gate", "members")
        if mode == "off" or self.kill_switch():
            return
        ctx = self.policy.identity["status_contexts"]["gate_policy"]
        tracked = {w.id for w in self.store.all(active_only=True)}
        for _, full in self.project_repos():
            for pr in self.gh.paginate(f"repos/{full}/pulls", params={"state": "open"}):
                m = BRANCH.match(pr["head"]["ref"])
                if m and m.group(1) in tracked:
                    continue
                if mode == "members" and not self.policy.human_roles(user_id=pr["user"]["id"]):
                    continue
                sha = pr["head"]["sha"]
                if time.time() - self._untracked_gate.get(sha, 0) < lim["ci_wait_minutes"] * 60:
                    continue
                st = self.status(full, sha, ctx)
                if st is not None and not self.stale_after_kill(st):
                    continue
                self.gh.post(f"repos/{full}/actions/workflows/factory-checks.yml/dispatches", {"ref": "main", "inputs": {"pr": str(pr["number"])}})
                self._untracked_gate[sha] = time.time()
                self.store.audit(None, "orchestrator", "gate_policy.dispatched", {"repo": full, "pr": pr["number"], "sha": sha, "untracked": True})

    # --- tick --------------------------------------------------------------------------
    def tick(self) -> None:
        try:
            self.discover()
        except Exception as e:   # ağ ya da GitHub'a erişim yok: süreç düşmez, bu tick atlanır; aynı hata ardı ardına bir kez yazılır
            err = f"{type(e).__name__}: {e}"[:500]
            if err != self._discover_error:
                self.store.audit(None, "orchestrator", "error", {"where": "discover", "error": err})
            self._discover_error = err
            return
        self._discover_error = ""
        try:
            self.watch_untracked_prs()
        except Exception as e:
            self.store.audit(None, "orchestrator", "error", {"where": "watch_untracked_prs", "error": f"{type(e).__name__}: {e}"[:500]})
        for wi in self.store.all(active_only=True):
            try:
                self.advance(wi)
            except Exception as e:  # tek işin hatası döngüyü durdurmaz; görünür olur
                self.store.audit(wi.id, "orchestrator", "error", {"state": f"{wi.state}/{wi.step}", "error": f"{type(e).__name__}: {e}"[:500]})

    def advance(self, wi: WorkItem) -> None:
        issue = self.gh.get(f"repos/{wi.repo}/issues/{wi.issue}")
        labels = {lb["name"] for lb in issue["labels"]}
        if wi.state == "deployed_test" and wi.step == "done":
            return
        if issue["state"] == "closed" and wi.state not in ("merged_test", "deployed_test"):   # merge olmuş iş iptal edilmez: deploy ve arşiv sürer
            return self.cancel(wi, "issue kapatıldı")
        if wi.state == "parked":
            if "resume" in labels:
                self.label(wi.repo, wi.issue, remove=["resume", "needs:product", "needs:technical"])
                wi.data["rounds"], wi.data["session_failures"] = {}, 0
                self.clear_wait(wi)
                self.store.transition(wi, wi.parked_from or "intent", "", "resume")
            return
        if self.kill_switch():
            return  # hiçbir session başlamaz, hiçbir PR merge olmaz
        getattr(self, f"s_{wi.state}")(wi, issue)

    # --- intent ------------------------------------------------------------------------
    def human_comments(self, wi: WorkItem, since_id: int = 0) -> list[dict]:
        out = []
        for c in self.gh.paginate(f"repos/{wi.repo}/issues/{wi.issue}/comments"):
            if c["id"] > since_id and MARK not in (c["body"] or "") and self.policy.human_roles(user_id=c["user"]["id"]):
                out.append(c)
        return out

    def s_intent(self, wi: WorkItem, issue: dict) -> None:
        branch = f"wi/{wi.id}/spec"
        if wi.step == "waiting_answer":
            new = self.human_comments(wi, wi.data.get("asked_after", 0))
            if new:
                self.label(wi.repo, wi.issue, remove=["needs:product"])
                self.store.transition(wi, "intent", "", "cevap geldi")
            return
        if wi.step == "lint":
            sha = wi.data["spec_head"]
            st = self.status(wi.repo, sha, self.policy.identity["status_contexts"]["intent_lint"])
            if st is None:
                if self.waited_too_long(wi, "lint"):
                    self.park(wi, "intent-lint sonucu beklenen sürede gelmedi (factory-checks workflow'una bakın)")
                else:
                    self.store.save(wi)
                return
            self.clear_wait(wi)
            if st["state"] == "success":
                self.store.transition(wi, "spec", "", "intent-lint geçti")
                self.label(wi.repo, wi.issue, add=["needs:product"])
                cmd = self.policy.identity["approve_command"]
                how = "*Review changes → Approve* seçin" if self.policy.identity.get("mode") == "apps" else f"*Review changes → Comment* ile `{cmd}` yazın"
                self.comment(wi.repo, wi.issue, f"📝 Spec hazır: #{wi.data['spec_pr']}. **Nokta 1 onayı bekleniyor.**\n\n"
                             f"- Onaylamak için PR'da {how}.\n"
                             f"- Düzeltme istemek için PR'a ya da bu issue'ya `/revise <istenen değişiklik>` yazın.")
                return
            fb = self.gate_comment(wi.repo, wi.data["spec_pr"]) or st.get("description", "")
            if self.bump(wi, "intent", "intent-lint başarısız. Rapor:\n\n" + fb):
                self.store.transition(wi, "intent", "", "intent-lint başarısız")
            return
        # step '': intent agent session'ı
        comments = self.human_comments(wi)
        issue_md = f"# {issue['title']}\n\n{issue['body'] or ''}\n" + "".join(f"\n---\n**{c['user']['login']} yorumu:**\n\n{c['body']}\n" for c in comments)
        repo = self.repo(wi.repo)
        repo.sync()
        existing = wi.data.get("change_id")
        task = (f"Work item: `{wi.id}`. Issue numarası: {wi.issue}. Proje reposu: `{wi.repo.split('/')[1]}`.\n"
                f"Issue metni `input/issue.md` dosyasında. Proposal şablonu `input/proposal-template.md` dosyasında.\n"
                + (f"Bu iş için change klasörü zaten var: `repo/openspec/changes/{existing}/`. Onu düzelt; yeni klasör açma.\n" if existing else "")
                + (f"\n## Product rolünün düzeltme isteği (onaya kadar geçerli)\n\n{wi.data['revise']}\n" if wi.data.get("revise") else "")
                + (f"\n## Önceki turdan geri bildirim\n\n{wi.data['feedback']}\n" if wi.data.get("feedback") else ""))
        res = self.session(wi, "intent-agent", task, {"issue.md": issue_md, "proposal-template.md": self.policy.template("openspec/proposal.md")},
                           branch=branch)
        if res is None:
            return
        if res.request["type"] == "blocked":
            qs = res.request.get("questions") or [res.request.get("reason", "(soru yazılmadı)")]
            last = max([c["id"] for c in self.gh.paginate(f"repos/{wi.repo}/issues/{wi.issue}/comments")] or [0])
            self.comment(wi.repo, wi.issue, "❓ **Intent agent'ın soruları var.** Cevapları bu issue'ya yorum olarak yazın:\n\n" + "\n".join(f"{i}. {q}" for i, q in enumerate(qs, 1)))
            wi.data["asked_after"] = last + 1
            self.label(wi.repo, wi.issue, add=["needs:product"])
            return self.store.transition(wi, "intent", "waiting_answer", "açık soru")
        if res.violations or not res.changed:
            msg = ("Yazma iznin olmayan yollara dokundun: " + ", ".join(res.violations)) if res.violations else "Hiçbir dosya değişmedi."
            if self.bump(wi, "intent", msg):
                self.store.save(wi)
            return
        ids = {m.group(1) for p in res.changed if (m := re.match(r"^openspec/changes/([^/]+)/", p))}
        if len(ids) != 1 or (existing and ids != {existing}):
            if self.bump(wi, "intent", f"Tek bir change klasörüne yazmalısın; dokunulan klasörler: {sorted(ids)}"):
                self.store.save(wi)
            return
        wi.data["change_id"] = ids.pop()
        sha = sessions.push(res, repo, branch=branch, base_ref="origin/main", work_item=wi.id, summary=f"spec: {wi.data['change_id']}", policy=self.policy, token=self.role_token(res.role, wi.repo))
        if sha is None:
            sha = repo.sha(f"origin/{branch}")
        if not wi.data.get("spec_pr"):
            body = (res.pr_body or f"`{wi.data['change_id']}` change'i.") + f"\n\nIntent: #{wi.issue}\nWork item: `{wi.id}`\n"
            pr = self.role_gh(res.role, wi.repo).post(f"repos/{wi.repo}/pulls", {"title": f"spec: {issue['title']}", "head": branch, "base": "main", "body": body})
            wi.data["spec_pr"] = pr["number"]
        wi.data["spec_head"], wi.data["feedback"] = sha, ""
        self.dispatch_gate(wi, wi.data["spec_pr"])  # public repoda pull_request_target engellidir; kontrolleri orchestrator ister
        self.clear_wait(wi)
        self.store.transition(wi, "intent", "lint", f"spec push edildi ({sha[:7]})")

    def gate_comment(self, repo: str, pr: int) -> str:
        for c in self.gh.paginate(f"repos/{repo}/issues/{pr}/comments"):
            if "<!-- factory:gate-policy -->" in (c["body"] or ""):
                return c["body"]
        return ""

    # --- spec: nokta 1 onayı ------------------------------------------------------------------
    def s_spec(self, wi: WorkItem, issue: dict) -> None:
        pr_no, sha = wi.data["spec_pr"], wi.data["spec_head"]
        pr = self.gh.get(f"repos/{wi.repo}/pulls/{pr_no}")
        if pr["merged"]:
            wi.data.update(feedback="", revise="", gate_dispatched=None)
            self.label(wi.repo, wi.issue, remove=["needs:product"])
            return self.store.transition(wi, "tests_red", "", "spec PR'ı merge oldu")
        if pr["state"] == "closed":
            return self.store.transition(wi, "cancelled", "", "spec PR'ı merge edilmeden kapatıldı")
        cmd = self.policy.identity["approve_command"]
        if wi.step == "gate":
            ok = self.gate_ok(wi, sha, pr_no)
            green = self.checks_green(wi.repo, sha)
            if ok is None or green is None:
                if self.waited_too_long(wi, "gate"):
                    self.park(wi, "gate-policy ya da ci sonucu beklenen sürede gelmedi")
                else:
                    self.store.save(wi)
                return
            self.clear_wait(wi)
            if ok and green:
                self.store.audit(wi.id, f"human:{wi.data.get('approved_by')}", "point1.approved", {"pr": pr_no, "sha": sha})
                if self.merge(wi, pr_no, f"spec: {wi.data['change_id']}", "intent-agent"):
                    self.store.save(wi)
                return
            return self.park(wi, f"onaydan sonra spec PR'ı merge edilemedi: gate-policy={'geçti' if ok else 'başarısız'}, ci={'geçti' if green else 'başarısız'} (#{pr_no})")
        # onay ya da düzeltme isteği
        events = [(r["submitted_at"], r) for r in self.gh.paginate(f"repos/{wi.repo}/pulls/{pr_no}/reviews") if r.get("submitted_at")]
        events += [(c["created_at"], c) for c in self.gh.paginate(f"repos/{wi.repo}/issues/{pr_no}/comments")]
        events += [(c["created_at"], c) for c in self.human_comments(wi)]
        seen = wi.data.get("spec_seen", "")
        for when, ev in sorted(events, key=lambda e: e[0]):
            body = (ev.get("body") or "").strip()
            if when <= seen or MARK in body or "product" not in self.policy.human_roles(user_id=ev["user"]["id"], decides_only=True):
                continue
            if body.startswith("/revise"):
                wi.data["spec_seen"] = when
                wi.data["rounds"] = {}
                wi.data["revise"] = (wi.data.get("revise", "") + f"\n- ({ev['user']['login']}) {body[len('/revise'):].strip()}").strip()
                wi.data["feedback"] = ""
                self.label(wi.repo, wi.issue, remove=["needs:product"])
                return self.store.transition(wi, "intent", "", "düzeltme istendi")
            approved = ev.get("state") == "APPROVED" or (body.startswith(cmd) and ev.get("commit_id"))
            if approved and ev.get("commit_id") == sha:
                wi.data["spec_seen"], wi.data["approved_by"] = when, ev["user"]["login"]
                self.dispatch_gate(wi, pr_no)
                self.clear_wait(wi)
                return self.store.transition(wi, "spec", "gate", f"onay: {ev['user']['login']}")

    # --- tests_red ---------------------------------------------------------------------------
    def change(self, wi: WorkItem, ref: str = "origin/main") -> tuple[Path, Change]:
        """ref'in dosyalarını geçici bir klasöre çıkarır ve işin change'ini döndürür."""
        tmp = Path(tempfile.mkdtemp(prefix="factory-"))
        self.repo(wi.repo).export(ref, tmp)
        ch = find_change_by_work_item(tmp, wi.id) or Change(tmp, wi.data["change_id"])
        return tmp, ch

    def junit_digest(self, report_dir: Path, fy: dict) -> str:
        lines = []
        for rel in [s["test"]["report"] for s in fy["services"].values()] + [fy["acceptance"]["report"]]:
            f = report_dir / Path(rel).name
            if not f.is_file():
                lines.append(f"- `{rel}`: rapor yok")
                continue
            try:
                root = ET.parse(f).getroot()
            except Exception:
                lines.append(f"- `{rel}`: rapor okunamadı")
                continue
            cases = list(root.iter("testcase"))
            bad = [c for c in cases if c.find("failure") is not None or c.find("error") is not None]
            lines.append(f"- `{rel}`: {len(cases)} test, {len(bad)} başarısız")
            for c in bad[:15]:
                el = c.find("failure") if c.find("failure") is not None else c.find("error")
                detail = ((el.get("message") or "") + "\n" + (el.text or "")).strip()[-900:]
                lines.append(f"\n  **{c.get('classname')}::{c.get('name')}**\n\n```\n{detail}\n```")
        return "\n".join(lines)

    def ci_result(self, wi: WorkItem, sha: str, key: str) -> tuple[dict, Path] | None:
        """Tamamlanan CI koşusunu ve raporlarını döndürür; henüz bitmediyse None (gerekirse park eder)."""
        run = self.ci_run(wi.repo, sha)
        if run is None or run["status"] != "completed":
            if self.waited_too_long(wi, key):
                self.park(wi, f"ci sonucu beklenen sürede gelmedi (commit {sha[:7]})")
            else:
                self.store.save(wi)
            return None
        self.clear_wait(wi)
        dest = Path(tempfile.mkdtemp(prefix="factory-reports-"))
        self.reports(wi.repo, run["id"], dest)
        if wi.data.get("ci_audited") != f"{run['id']}/{run.get('run_attempt')}":   # her koşu bir kez yazılır (M6: flaky oranı)
            flaky = []
            try:
                flaky = json.loads((dest / "ci-summary.json").read_text(encoding="utf-8")).get("acceptance", {}).get("flaky", [])
            except Exception:
                pass
            wi.data["ci_audited"] = f"{run['id']}/{run.get('run_attempt')}"
            self.store.audit(wi.id, "orchestrator", "ci.result", {"sha": sha, "state": f"{wi.state}/{wi.step}", "conclusion": run["conclusion"], "flaky": flaky, "run": run["id"]})
        return run, dest

    def s_tests_red(self, wi: WorkItem, issue: dict) -> None:
        branch = f"wi/{wi.id}/work"
        repo = self.repo(wi.repo)
        if wi.step == "ci":
            sha = wi.data["work_head"]
            got = self.ci_result(wi, sha, "tests_red")
            if got is None:
                return
            run, rdir = got
            repo.sync()
            fy = self.factory_yaml(repo)
            table = self.policy.path_table(fy)
            head_dir, ch = self.change(wi, sha)
            tags = set(ch.scenarios()) | {f"{ch.id}#{n}" for n in ch.task_numbers()}
            changed = repo.changed_files("origin/main", sha)
            classes = {table.classify(f) for f in changed}
            wi_files = set()
            for f in changed:
                p = head_dir / f
                if p.is_file() and table.classify(f) == "test" and p.suffix == ".py":
                    text = p.read_text(encoding="utf-8", errors="replace")
                    if any(t in text for t in tags):
                        wi_files.add(f)
            summary = {}
            try:
                summary = json.loads((rdir / "ci-summary.json").read_text(encoding="utf-8"))
            except Exception:
                pass
            reports = [(self.policy.tool(s["test"]["tool"]), rdir / Path(s["test"]["report"]).name, "") for s in fy["services"].values()]
            reports.append((self.policy.tool(fy["acceptance"]["tool"]), rdir / Path(fy["acceptance"]["report"]).name, ""))
            result = tests_red.classify_pr(reports=reports, work_item_tags=tags, work_item_files=wi_files,
                                           project_mods=tests_red.project_modules(head_dir, [s["path"] for s in fy["services"].values()]),
                                           diff_classes=classes, health_ok=bool(summary.get("preview", {}).get("health", False)))
            shutil.rmtree(head_dir, ignore_errors=True)
            value = result["value"]
            self.store.audit(wi.id, "orchestrator", "tests_red.classified", {"sha": sha, "value": value, "reason": result.get("reason"),
                                                                             "tests": [f"{t['name']}={t['class']}" for t in result["tests"]]})
            self.set_status(wi.repo, sha, self.policy.identity["status_contexts"]["tests_red"], value == "valid_red", value + (": " + result["reason"] if result.get("reason") else ""))
            wi.data["tests_red"] = {"sha": sha, **result}
            if value == "valid_red":
                wi.data["feedback"] = ""
                return self.store.transition(wi, "build", "", "valid red")
            if value == "environment_unavailable":
                return self.park(wi, "preview environment sağlıksız; tests-red değerlendirilemedi")
            rows = "\n".join(f"- `{t['file']}` {t['name']}: {t['class']} {t['reason']}" for t in result["tests"])
            fb = (f"tests-red sonucu: `{value}`. {result.get('reason', '')}\n\n{rows}\n\n"
                  "Beklenen: işin her testi çalışmalı ve yalnızca ürün davranışı henüz yazılmadığı için başarısız olmalı (assertion ya da eksik proje sembolü). "
                  "Skip, sözdizimi hatası, eksik fixture, yanlış import ya da zaten geçen test kabul edilmez.\n\n" + self.junit_digest(rdir, fy))
            if self.bump(wi, "tests_fix", fb):
                self.store.transition(wi, "tests_red", "", value)
            return
        repo.sync()
        if self.holdout_repo(wi) and "holdout" not in wi.data:
            return self.write_holdout(wi)   # bir tick'te bir session: test writer sonraki tick'te başlar
        _, ch = self.change(wi)
        task = (f"Work item: `{wi.id}`. Change: `repo/openspec/changes/{ch.id}/`.\n"
                f"Bu change'in bütün acceptance example'leri için acceptance test'leri ve `tasks.md`'deki görevler için unit test'leri yaz.\n"
                + (f"\n## Önceki turdan geri bildirim\n\n{wi.data['feedback']}\n" if wi.data.get("feedback") else ""))
        res = self.session(wi, "test-writer", task, {}, branch=branch)
        if res is None:
            return
        if res.request["type"] != "done" or res.violations or not (res.changed or res.deleted):
            why = ("Yazma iznin olmayan yollara dokundun: " + ", ".join(res.violations)) if res.violations else \
                  (f"Request: {json.dumps(res.request, ensure_ascii=False)}" if res.request["type"] != "done" else "Hiçbir dosya değişmedi.")
            if res.request["type"] != "done":
                return self.park(wi, f"test writer `{res.request['type']}` talebi gönderdi: {json.dumps(res.request, ensure_ascii=False)[:800]}", need="product")
            if self.bump(wi, "tests_fix", why):
                self.store.save(wi)
            return
        sha = sessions.push(res, repo, branch=branch, base_ref="origin/main", work_item=wi.id, summary=f"test: {ch.id}", policy=self.policy, token=self.role_token(res.role, wi.repo))
        if not wi.data.get("work_pr"):
            body = f"`{ch.id}` change'inin testleri ve kodu.\n\nIntent: #{wi.issue}\nSpec: #{wi.data['spec_pr']}\nWork item: `{wi.id}`\n"
            wi.data["work_pr"] = self.role_gh(res.role, wi.repo).post(f"repos/{wi.repo}/pulls", {"title": f"{ch.id}: {issue['title']}", "head": branch, "base": "main", "body": body})["number"]
        wi.data["work_head"], wi.data["feedback"] = sha, ""
        self.clear_wait(wi)
        self.store.transition(wi, "tests_red", "ci", f"testler push edildi ({sha[:7]})")

    # --- holdout (M5; observe) ---------------------------------------------------------------------
    # Holdout senaryoları projenin private holdout reposunda durur; test writer, coder, verifier ve code reviewer görmez.
    # Holdout hiçbir adımı tutmaz: session ya da koşu başarısız olursa audit log'a yazılır ve iş devam eder.
    def holdout_repo(self, wi: WorkItem) -> str | None:
        if self.policy.mode("holdout") == "off":
            return None
        name = self.factory_yaml(self.repo(wi.repo)).get("holdout_repo")
        return f"{self.org}/{name}" if name else None

    def write_holdout(self, wi: WorkItem) -> None:
        full = self.holdout_repo(wi)
        hrepo = self.repo(full)
        branch = f"wi/{wi.id}/holdout"
        lim = self.policy.limits["holdout"]
        wi.data["holdout"] = {"repo": full}
        try:
            hrepo.sync()
            _, ch = self.change(wi)
            guide = {"holdout-" + n: hrepo.git("show", f"origin/main:{n}", check=False) for n in ("README.md", "conftest.py")}
            task = (f"Work item: `{wi.id}`. Change: `repo/openspec/changes/{ch.id}/`.\n"
                    f"Testlerini `repo/holdout/{ch.id}/` klasörüne yaz. Sınırlar: acceptance example başına en çok {lim['per_example']}, "
                    f"toplamda en çok {lim['per_work_item']} holdout senaryosu.\n"
                    "Holdout reposunun kuralları `input/holdout-README.md`, testlerin kullanacağı fixture'lar `input/holdout-conftest.py` dosyasında.")
            res = self.session(wi, "holdout-writer", task, guide, table=sessions.HoldoutTable(self.policy.path_table(self.factory_yaml(self.repo(wi.repo)))), optional=True)
            if res is None or res.request.get("type") != "done" or res.violations or not res.changed:
                why = "session başarısız" if res is None else (", ".join(res.violations) or json.dumps(res.request, ensure_ascii=False)[:300] or "değişiklik yok")
                wi.data["holdout"]["skipped"] = why
                self.store.audit(wi.id, "holdout-writer", "holdout.skipped", {"reason": why})
            else:
                count = sum(len(re.findall(r"^def test_", (res.workspace / "repo" / f).read_text(encoding="utf-8"), re.M)) for f in res.changed if f.endswith(".py"))
                sha = sessions.push(res, hrepo, branch=branch, base_ref="origin/main", work_item=wi.id, summary=f"holdout: {ch.id}", policy=self.policy, token=self.role_token(res.role, hrepo.full_name))
                wi.data["holdout"].update(branch=branch, sha=sha, tests_dir=f"holdout/{ch.id}", scenarios=count)
                self.store.audit(wi.id, "holdout-writer", "holdout.written", {"repo": full, "branch": branch, "sha": sha, "scenarios": count,
                                                                             "over_limit": count > lim["per_work_item"]})
        except Exception as e:
            wi.data["holdout"]["skipped"] = f"{type(e).__name__}: {e}"[:300]
            self.store.audit(wi.id, "orchestrator", "holdout.skipped", {"reason": wi.data["holdout"]["skipped"]})
        self.store.save(wi)

    def dispatch_holdout(self, wi: WorkItem, sha: str) -> None:
        h = wi.data.get("holdout") or {}
        if not h.get("branch") or self.policy.mode("holdout") == "off":
            return
        try:
            self.gh.post(f"repos/{h['repo']}/actions/workflows/holdout.yml/dispatches",
                         {"ref": "main", "inputs": {"project_repo": wi.repo, "sha": sha, "branch": h["branch"], "tests": h["tests_dir"], "work_item": wi.id}})
            h.update(run_sha=sha, dispatched=datetime.now(timezone.utc).isoformat())
            self.store.audit(wi.id, "orchestrator", "holdout.dispatched", {"sha": sha, "repo": h["repo"]})
        except GitHubError as e:
            self.store.audit(wi.id, "orchestrator", "holdout.skipped", {"reason": f"koşu istenemedi: {e}"[:300]})

    def holdout_result(self, wi: WorkItem, sha: str) -> bool:
        """Holdout koşusunun sonucunu PR'ın head SHA'sına `factory/holdout` status'ü olarak yazar. True: beklemek bitti.
        Public PR'a yalnızca sayılar yazılır; başarısız senaryoların adları audit log'da kalır (agent'lara verilmez)."""
        h = wi.data["holdout"]
        title = f"holdout {wi.id} {sha}"
        runs = self.gh.get(f"repos/{h['repo']}/actions/runs", params={"event": "workflow_dispatch", "per_page": 30})["workflow_runs"]
        run = next((r for r in runs if r.get("display_title") == title), None)
        if run is None or run["status"] != "completed":
            waited = time.time() - ts(h["dispatched"]).timestamp() > self.policy.limits["holdout"].get("wait_minutes", 10) * 60
            if waited:
                self.store.audit(wi.id, "orchestrator", "holdout.skipped", {"reason": "koşu beklenen sürede bitmedi", "sha": sha})
                h["run_sha"] = None
                self.store.save(wi)
            return waited
        dest = Path(tempfile.mkdtemp(prefix="factory-holdout-"))
        summary = {}
        try:
            self.reports(h["repo"], run["id"], dest, name="holdout-reports")
            summary = json.loads((dest / "holdout-summary.json").read_text(encoding="utf-8"))
        except Exception:
            pass
        total, failed = summary.get("total", 0), summary.get("failed", [])
        ok = bool(summary) and summary.get("preview", {}).get("health", False) and total > 0 and not failed
        desc = f"{total - len(failed)}/{total} holdout senaryosu geçti" if summary and total else "holdout çalıştırılamadı"
        self.set_status(wi.repo, sha, self.policy.identity["status_contexts"]["holdout"], ok, desc + " (observe)")
        h.update(result={"sha": sha, "ok": ok, "total": total, "failed": len(failed)}, run_sha=None)
        self.store.audit(wi.id, "orchestrator", "holdout.result", {"sha": sha, "ok": ok, "total": total, "failed": failed, "run": run["html_url"]})
        self.store.save(wi)
        return True

    # --- build -----------------------------------------------------------------------------
    def s_build(self, wi: WorkItem, issue: dict) -> None:
        branch = f"wi/{wi.id}/work"
        repo = self.repo(wi.repo)
        if wi.step == "ci":
            sha = wi.data["work_head"]
            got = self.ci_result(wi, sha, "build")
            if got is None:
                return
            run, rdir = got
            if run["conclusion"] == "success":
                wi.data["feedback"] = ""
                self.dispatch_holdout(wi, sha)
                return self.store.transition(wi, "verify", "", "ci yeşil")
            repo.sync()
            fb = f"CI başarısız (commit {sha[:7]}).\n\n" + self.junit_digest(rdir, self.factory_yaml(repo))
            try:
                s = json.loads((rdir / "ci-summary.json").read_text(encoding="utf-8"))
                if s.get("acceptance", {}).get("flaky"):
                    fb += f"\n\nFlaky testler (aynı commit'te sonuç değişti): {s['acceptance']['flaky']}"
                if not s.get("preview", {}).get("health", True):
                    fb += f"\n\nPreview environment ayağa kalkmadı: {s['preview'].get('steps')}"
            except Exception:
                fb += "\n\n(ci-summary.json okunamadı; CI job'ı raporlardan önce başarısız olmuş olabilir.)"
            if self.bump(wi, "build", fb):
                self.store.transition(wi, "build", "", "ci kırmızı")
            return
        repo.sync()
        _, ch = self.change(wi)
        task = (f"Work item: `{wi.id}`. Change: `repo/openspec/changes/{ch.id}/`.\n"
                f"Testleri geçirecek ürün kodunu yaz. Başarısız testler ve nedenleri aşağıda.\n"
                + (f"\n## Geri bildirim\n\n{wi.data['feedback']}\n" if wi.data.get("feedback") else
                   "\n## tests-red\n\n" + "\n".join(f"- `{t['file']}` {t['name']}: {t['reason']}" for t in wi.data.get("tests_red", {}).get("tests", []))))
        res = self.session(wi, "coder", task, {}, branch=branch)
        if res is None:
            return
        if res.request["type"] != "done":
            return self.park(wi, f"coder `{res.request['type']}` talebi gönderdi: {json.dumps(res.request, ensure_ascii=False)[:800]}",
                             need="product" if res.request["type"] in ("scope_change", "example_change") else "technical")
        if res.violations or not (res.changed or res.deleted):
            why = ("Yazma iznin olmayan yollara dokundun (hiçbir şey push edilmedi): " + ", ".join(res.violations)) if res.violations else "Hiçbir dosya değişmedi."
            if self.bump(wi, "build", why + ("\n\n" + wi.data.get("feedback", ""))):
                self.store.save(wi)
            return
        sha = sessions.push(res, repo, branch=branch, base_ref="origin/main", work_item=wi.id, summary=f"code: {ch.id}", policy=self.policy, token=self.role_token(res.role, wi.repo))
        wi.data["work_head"] = sha
        self.clear_wait(wi)
        self.store.transition(wi, "build", "ci", f"kod push edildi ({sha[:7]})")

    # --- verify ----------------------------------------------------------------------------
    def s_verify(self, wi: WorkItem, issue: dict) -> None:
        branch, sha, pr_no = f"wi/{wi.id}/work", wi.data["work_head"], wi.data["work_pr"]
        repo = self.repo(wi.repo)
        ctx = self.policy.identity["verdict_contexts"]
        merged = self.merged_elsewhere(wi, pr_no)
        if merged:   # PR'ı orchestrator dışında biri merge etmiş: kayıt GitHub'a uydurulur, deploy ve arşiv sürer
            wi.data["merge_sha"] = merged
            self.store.audit(wi.id, "orchestrator", "reconciled", {"pr": pr_no, "merge_sha": merged, "was": f"{wi.state}/{wi.step}"})
            return self.store.transition(wi, "merged_test", "", "work item PR'ı orchestrator dışında merge edilmiş")
        if wi.step == "gate":
            ok, green = self.gate_ok(wi, sha, pr_no), self.checks_green(wi.repo, sha)
            if ok is None or green is None:
                if self.waited_too_long(wi, "gate"):
                    self.park(wi, "gate-policy sonucu beklenen sürede gelmedi")
                else:
                    self.store.save(wi)
                return
            self.clear_wait(wi)
            if not (ok and green):
                return self.park(wi, f"gate-policy başarısız (#{pr_no}):\n\n{self.gate_comment(wi.repo, pr_no)[:2500]}")
            merged = self.merge(wi, pr_no, f"{wi.data['change_id']}: {issue['title']}", "test-writer")
            if merged:
                wi.data["merge_sha"] = merged
                self.store.transition(wi, "merged_test", "", "work item PR'ı merge oldu")
            return
        if wi.step == "holdout":
            if not self.holdout_result(wi, sha):
                return
            self.dispatch_gate(wi, pr_no)
            self.clear_wait(wi)
            return self.store.transition(wi, "verify", "gate", "holdout raporu yazıldı")
        if wi.step == "test_fix":
            # Verify yalnızca testleri reddetti: test writer bulguları giderir (kodu görmez). tests_red'den sonraki
            # test değişikliğidir; audit log'a ayrı event olarak yazılır ve verify baştan çalışır.
            repo.sync()
            _, ch = self.change(wi)
            task = (f"Work item: `{wi.id}`. Change: `repo/openspec/changes/{ch.id}/`.\n"
                    "Bu işin testlerini daha önce yazdın; ürün kodu da yazıldı (kodu göremezsin). Verifier ya da code reviewer testleri "
                    "aşağıdaki bulgularla reddetti. Yalnızca bu bulguları gider; başka testi değiştirme, `trace.yaml` kayıtlarını tutarlı bırak.\n"
                    f"\n## Bulgular\n\n{wi.data.get('feedback', '')}\n")
            res = self.session(wi, "test-writer", task, {}, branch=branch)
            if res is None:
                return
            if res.request["type"] != "done" or res.violations or not (res.changed or res.deleted):
                return self.park(wi, "test düzeltme turu sonuçsuz: " + (", ".join(res.violations) or json.dumps(res.request, ensure_ascii=False)[:600] or "değişiklik yok"))
            new = sessions.push(res, repo, branch=branch, base_ref="origin/main", work_item=wi.id, summary=f"test-fix: {ch.id}", policy=self.policy, token=self.role_token(res.role, wi.repo))
            self.store.audit(wi.id, "test-writer", "tests.changed_after_red", {"sha": new, "previous": sha, "changed": res.changed, "deleted": res.deleted})
            wi.data["work_head"], wi.data["feedback"] = new, ""
            self.clear_wait(wi)
            return self.store.transition(wi, "build", "ci", f"testler düzeltildi ({new[:7]})")
        repo.sync()
        fy = self.factory_yaml(repo)
        table = self.policy.path_table(fy)
        got = self.ci_result(wi, sha, "verify")
        if got is None:
            return
        run, rdir = got
        _, ch = self.change(wi)
        ci_md = f"CI sonucu: **{run['conclusion']}** (commit {sha[:7]})\n\n" + self.junit_digest(rdir, fy)
        tr = wi.data.get("tests_red", {})
        red_md = f"tests-red (test writer'ın commit'i {tr.get('sha', '')[:7]}): `{tr.get('value')}`\n\n" + "\n".join(
            f"- `{t['file']}` {t['name']}: {t['class']} {t['reason']}" for t in tr.get("tests", []))
        failures = []
        for role in ("verifier", "code-reviewer"):
            inputs = {"ci.md": ci_md, "tests-red.md": red_md}
            if role == "code-reviewer":
                changed = [f for f in repo.changed_files("origin/main", sha) if table.classify(f) in ("code", "test")]
                inputs["diff.patch"] = repo.diff("origin/main", sha, changed)
            task = (f"Work item: `{wi.id}`. Change: `repo/openspec/changes/{ch.id}/`. İncelenen commit: `{sha}`.\n"
                    f"CI sonucu `input/ci.md`, tests-red sonucu `input/tests-red.md` dosyasında."
                    + (" Değişikliğin diff'i `input/diff.patch` dosyasında." if role == "code-reviewer" else ""))
            res = self.session(wi, role, task, inputs, branch=branch)
            if res is None:
                return
            if res.request["type"] != "done" or res.verdict is None:
                return self.park(wi, f"{role} `{res.request['type']}` talebi gönderdi: {json.dumps(res.request, ensure_ascii=False)[:800]}", need="product")
            v = res.verdict
            passed = v["verdict"] == "pass"
            if role == "code-reviewer":  # eşik veridir
                floor = SEVERITY.index(self.policy.limits["code_reviewer"]["fail_severity"])
                passed = not any(SEVERITY.index(f["severity"]) >= floor and f["category"] != "out_of_scope_note" for f in v["findings"])
            self.set_status(wi.repo, sha, ctx[role], passed, v["summary"], role=role)
            rows = "\n".join(f"| {f['severity']} | {f['category']} | {f.get('target', '')} | `{f.get('path', '')}`{':' + str(f['line']) if f.get('line') else ''} | {f['summary']} |" for f in v["findings"])
            self.comment(wi.repo, pr_no, f"### {'✅' if passed else '❌'} {role}: {v['summary']}\n\n" + (
                "| Seviye | Kategori | Hedef | Yer | Bulgu |\n| :-- | :-- | :-- | :-- | :-- |\n" + rows if rows else "Bulgu yok.") + f"\n\n<sub>commit `{sha[:7]}`</sub>")
            self.store.audit(wi.id, role, "verdict", {"sha": sha, "pass": passed, "summary": v["summary"], "findings": len(v["findings"])})
            if not passed:
                failures.append((role, v))
        if not failures:
            self.clear_wait(wi)
            if (wi.data.get("holdout") or {}).get("run_sha") == sha:
                return self.store.transition(wi, "verify", "holdout", "verifier ve code reviewer geçti; holdout raporu bekleniyor")
            self.dispatch_gate(wi, pr_no)
            return self.store.transition(wi, "verify", "gate", "verifier ve code reviewer geçti")
        fb = "\n\n".join(f"### {role} reddetti: {v['summary']}\n" + "\n".join(
            f"- [{f['severity']}/{f['category']}/{f.get('target', 'code')}] `{f.get('path', '')}`: {f['summary']}" for f in v["findings"]) for role, v in failures)
        targets = {f.get("target", "code") for _, v in failures for f in v["findings"]}
        if targets == {"test"}:
            rounds = wi.data.setdefault("rounds", {})
            if rounds.get("verify_test_fix", 0) >= self.policy.limits["rounds"].get("verify_test_fix", 0):
                return self.park(wi, "bulgular yalnızca testleri hedefliyor ve test düzeltme turu sınırı doldu (`rounds.verify_test_fix`):\n\n" + fb)
            rounds["verify_test_fix"] = rounds.get("verify_test_fix", 0) + 1
            wi.data["feedback"] = fb
            return self.store.transition(wi, "verify", "test_fix", "verify reddi yalnızca testleri hedefliyor")
        if self.bump(wi, "build", fb):
            self.store.transition(wi, "build", "", "verify reddi")

    # --- merged_test → deployed_test → archive ---------------------------------------------------
    def s_merged_test(self, wi: WorkItem, issue: dict) -> None:
        run = self.ci_run(wi.repo, wi.data["merge_sha"], workflow="deploy")
        if run is None or run["status"] != "completed":
            if self.waited_too_long(wi, "deploy"):
                self.park(wi, "test deploy'u beklenen sürede tamamlanmadı")
            else:
                self.store.save(wi)
            return
        self.clear_wait(wi)
        if run["conclusion"] != "success":
            return self.park(wi, f"test environment'a deploy başarısız: {run['html_url']}. Geri alma yolu: merge commit'ini revert eden insan PR'ı.")
        wi.data["deploy_run"] = run["html_url"]
        self.store.transition(wi, "deployed_test", "archive", "test deploy'u ve health geçti")

    def s_deployed_test(self, wi: WorkItem, issue: dict) -> None:
        branch = f"wi/{wi.id}/archive"
        repo = self.repo(wi.repo)
        if wi.step == "archive":
            repo.sync()
            change_id = wi.data["change_id"]
            if change_id not in list_changes(self.change(wi)[0]):
                return self.finish(wi)
            cli = self.policy.versions["openspec"]
            npx = shutil.which("npx")

            def apply(wt: Path) -> None:
                p = subprocess.run([npx, "-y", f"@fission-ai/openspec@{cli}", "archive", change_id, "-y"], cwd=wt, capture_output=True, text=True, encoding="utf-8", errors="replace")
                if p.returncode != 0 or (wt / "openspec" / "changes" / change_id).exists():
                    raise RuntimeError(f"openspec archive başarısız: {(p.stdout + p.stderr)[-600:]}")
            try:
                sha = repo.commit_and_push(branch, "origin/main", apply, f"archive: {change_id}\n\nFactory-Work-Item: {wi.id}\nFactory-Role: archive\n",
                                           ("factory archive", self.policy.identity["bootstrap_commit_email"]), token=self.role_token("archive", wi.repo))
            except Exception as e:
                if self.bump(wi, "archive", str(e)):
                    self.store.save(wi)
                return
            pr = self.role_gh("archive", wi.repo).post(f"repos/{wi.repo}/pulls", {"title": f"archive: {change_id}", "head": branch, "base": "main",
                                                         "body": f"`{change_id}` change'i arşive taşınır ve spec'i `openspec/specs/` altına işlenir.\n\nIntent: #{wi.issue}\nWork item: `{wi.id}`\n"})
            wi.data.update(archive_pr=pr["number"], archive_head=sha)
            self.dispatch_gate(wi, pr["number"])
            self.clear_wait(wi)
            return self.store.transition(wi, "deployed_test", "archive_ci", f"archive PR'ı açıldı (#{pr['number']})")
        if wi.step == "archive_ci":
            sha, pr_no = wi.data["archive_head"], wi.data["archive_pr"]
            if self.gh.get(f"repos/{wi.repo}/pulls/{pr_no}")["merged"]:
                return self.finish(wi)
            ok, green = self.gate_ok(wi, sha, pr_no), self.checks_green(wi.repo, sha)
            if ok is None or green is None:
                if self.waited_too_long(wi, "archive"):
                    self.park(wi, f"archive PR'ının kontrolleri beklenen sürede gelmedi (#{pr_no})")
                else:
                    self.store.save(wi)
                return
            self.clear_wait(wi)
            if not (ok and green):
                return self.park(wi, f"archive PR'ı kontrolleri geçemedi (#{pr_no}). Ürün test environment'ta çalışıyor; yalnızca arşiv adımı kaldı.")
            if self.merge(wi, pr_no, f"archive: {wi.data['change_id']}", "archive"):
                self.finish(wi)

    def finish(self, wi: WorkItem) -> None:
        self.store.transition(wi, "deployed_test", "done", "arşivlendi")
        self.label(wi.repo, wi.issue, remove=["needs:product", "needs:technical"])
        self.comment(wi.repo, wi.issue, f"✅ **İş tamamlandı** (`deployed_test`).\n\n- Spec: #{wi.data.get('spec_pr')}\n- Kod ve testler: #{wi.data.get('work_pr')}\n"
                     f"- Archive: #{wi.data.get('archive_pr')}\n- Test deploy'u: {wi.data.get('deploy_run')}\n- Maliyet: {wi.cost_usd:.2f} USD\n\n"
                     "Geri alma yolu: work item PR'ının merge commit'ini revert eden insan PR'ı.")
        self.gh.patch(f"repos/{wi.repo}/issues/{wi.issue}", {"state": "closed", "state_reason": "completed"})

    def s_cancelled(self, wi: WorkItem, issue: dict) -> None:
        return
