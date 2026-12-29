"""gate-policy: bir PR'ın fabrika kurallarına göre mekanik değerlendirmesi (çatı belge, CI ve gate-policy).

İki parça:
  collect()   GitHub'dan PR'ın verisini toplar (API + veri olarak checkout)
  evaluate()  toplanan veriyi kurallara göre değerlendirir; saf fonksiyondur ve unit test'lenir

gate-policy orchestrator'a soru sormaz. PR'daki hiçbir kodu çalıştırmaz; dosyaları yalnızca okur.
"""
from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .. import acceptance_coverage, archive_replay, contract_break, factory_yaml
from ..common.delta import spec_effect
from ..common.identity import Identity, Who
from ..common.manifests import listed, named_in
from ..common.policy import Policy, schema_errors
from ..common.result import Result
from ..common.spec import BRANCH, TRAILER_WI, find_change_by_work_item, is_multi_repo, pr_set
from .. import intent_lint


@dataclass
class Commit:
    sha: str
    message: str
    parents: list[str]
    files: list[dict]            # [{filename, status, previous_filename?}]
    pusher: dict | None = None   # repository activity'deki actor


@dataclass
class PRData:
    repo: str                    # owner/name
    number: int
    pr: dict
    files: list[dict]            # pulls/N/files
    commits: list[Commit]
    reviews: list[dict]
    statuses: dict[str, dict]    # context -> en yeni status (creator dahil)
    pr_dir: Path
    base_dir: Path
    kill_switch: str | None = None   # None: okunamadı
    intent_lint: Result | None = field(default=None)
    archive_replay: Callable[[str], dict[str, bytes]] | None = None   # change_id -> pin'li CLI'ın main'de ürettiği openspec/ ağacı

    hub_dir: Path | None = None   # service repo'sunun PR'ında hub'ın main'i (factory.yaml ve onaylı change oradadır)
    issue_closed: Callable[[int], bool] | None = None   # hub'daki intent issue'su kapalı mı (iptal edilen change'in kaldırılması)
    pr_merged: Callable[[str], bool] | None = None   # kısa repo adı -> aynı branch adlı PR merge olmuş mu (merge order)

    fork_dir: Path | None = None   # PR'ın main'den ayrıldığı commit; None: main'in ucuyla aynı

    contracts: Callable[[str], tuple[str | None, str | None]] | None = None   # contract yolu -> (PR'ın main'den ayrıldığı commit'teki, PR'daki metin)

    @property
    def spec_dir(self) -> Path:
        """factory.yaml ve openspec/ ağacının main'deki yeri: hub'da base, service repo'sunda hub."""
        return self.hub_dir or self.base_dir

    @property
    def head_sha(self) -> str:
        return self.pr["head"]["sha"]

    @property
    def branch(self) -> str:
        return self.pr["head"]["ref"]

    @property
    def repo_name(self) -> str:
        return self.repo.split("/")[1]


SCENARIO_LABEL = re.compile(r"AC-[a-z0-9]+(?:-[a-z0-9]+)*-\d{3}/\d+")   # testteki satır etiketi: `# AC-notes-001/2`


def added_lines(files: list[dict]) -> dict[str, str]:
    out = {}
    for f in files:
        patch = f.get("patch") or ""
        out[f["filename"]] = "\n".join(ln[1:] for ln in patch.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
    return out


def secret_hits(plus: dict[str, str], policy: Policy) -> list[tuple[str, str]]:
    """(dosya, desen adı) çiftleri. Eşleşen değer döndürülmez."""
    pats = [(p["id"], re.compile(p["regex"])) for p in policy.secret_patterns]
    return sorted({(path, pid) for path, text in plus.items() for pid, rx in pats if rx.search(text)})


def kill_switch_on(value: str | None) -> bool:
    """Okunamayan ya da tanınmayan değer açık sayılır (G6)."""
    if value is None or not value.strip():
        return True
    return value.strip().lower() not in ("off", "false", "0", "no")


def _strip(d: dict, dotted: list[str]) -> dict:
    d = json.loads(json.dumps(d))
    for key in dotted:
        cur, parts = d, key.split(".")
        for p in parts[:-1]:
            cur = cur.get(p) if isinstance(cur, dict) else None
            if cur is None:
                break
        if isinstance(cur, dict):
            cur.pop(parts[-1], None)
    return d


def manifest_scope_ok(name: str, base_text: str | None, head_text: str | None, policy: Policy) -> tuple[bool, str]:
    """Coder bir manifest'te yalnızca dependency listelerini değiştirebilir (M2)."""
    base_name = name.rsplit("/", 1)[-1]
    keys = policy.ownership.get("manifest_dependency_keys", {}).get(base_name)
    if keys is None:
        return False, "bu manifest türü için serbest anahtar listesi yok"
    if base_text is None or head_text is None:
        return False, "manifest dosyasını eklemek ya da silmek insan değişikliğidir"
    try:
        load = tomllib.loads if base_name.endswith(".toml") else json.loads
        a, b = _strip(load(base_text), keys), _strip(load(head_text), keys)
    except Exception as e:
        return False, f"manifest ayrıştırılamadı: {e}"
    return a == b, "dependency listeleri dışında bir alan değişmiş (script'ler, test ve build ayarları insan yoludur)"


def evaluate(d: PRData, policy: Policy) -> Result:
    res = Result("gate-policy")
    ident = Identity(policy)
    M = policy.mode
    repo_ok = (d.pr["head"].get("repo") or {}).get("full_name") == d.repo

    # --- kill switch -----------------------------------------------------------------
    res.add("kill-switch", not kill_switch_on(d.kill_switch),
            "kill switch açık (ya da okunamadı): hiçbir PR merge'e ilerlemez", mode=M("kill-switch"))

    # --- factory.yaml (main'deki sürüm; G6: okunamazsa dur) ------------------------------------
    try:
        fy = yaml.safe_load((d.spec_dir / "factory.yaml").read_text(encoding="utf-8")) or {}
    except Exception:
        fy = None
    is_project = fy is not None
    table = policy.path_table(fy)

    # --- kimlikler ---------------------------------------------------------------------
    whos: dict[str, Who] = {}
    for c in d.commits:
        if c.pusher is None:
            whos[c.sha] = Who("unknown", "push kaydı bulunamadı")
        else:
            whos[c.sha] = ident.resolve(c.pusher, c.message)
    if not repo_ok:
        whos = {sha: Who("unknown", "fork") for sha in whos}
    opener = ident.resolve(d.pr.get("user"), "")
    kinds = {w.kind for w in whos.values()}
    agent_roles = {w.name for w in whos.values() if w.kind == "agent"}
    changed = [f["filename"] for f in d.files]
    classes = {f: table.classify(f) for f in changed}

    # --- PR'ın türü (F1, PR'ın sınıflandırılması): human → spec → other ----------------------------
    change_dirs = {m.group(1) for f in changed if (m := re.match(r"^openspec/changes/(?!archive/)([^/]+)/", f))}
    if kinds == {"human"} and opener.kind == "human" and repo_ok:
        kind = "human"
    elif kinds == {"agent"} and agent_roles == {"intent-agent"} and len(change_dirs) == 1 and all(
            f.startswith(f"openspec/changes/{next(iter(change_dirs))}/") for f in changed):
        kind = "spec"
    else:
        kind = "other"
    is_archive = kind == "other" and agent_roles == {"archive"} and kinds == {"agent"}
    res.data.update(kind=kind, archive=is_archive, identities={sha[:7]: str(w) for sha, w in whos.items()})
    res.notes.append(f"PR türü: `{kind}`" + (" (archive)" if is_archive else "") + f"; kimlik modu: `{ident.mode}`")

    # --- path ownership -------------------------------------------------------------------
    viol = []
    for c in d.commits:
        w = whos[c.sha]
        for f in c.files:
            name = f["filename"]
            cls = table.classify(name)
            if w.kind == "human":
                continue  # insanlar her class'a insan PR'ıyla yazabilir (F0, Ç9)
            if w.kind == "unknown":
                viol.append((c.sha, name, f"tanınmayan kimlik ({w.name})"))
                continue
            role = policy.role(w.name)
            own = role.get("path_class")
            if cls == own:
                continue
            if w.name == "archive" and cls == "spec" and f.get("status") in ("removed", "renamed"):
                continue  # archive, change klasörünü arşive taşır
            if role.get("repo_scope") == "holdout" and not is_project:
                continue  # holdout reposu: proje değil, path class yok
            viol.append((c.sha, name, f"`{w.name}` rolü `{cls}` class'ına yazamaz (kendi class'ı: `{own}`)"))
    if not d.commits:
        viol.append(("", "", "PR'da commit yok"))
    for sha, name, msg in viol[:20]:
        res.add("path-ownership", False, msg, mode=M("path-ownership"), file=name, ref=sha[:7])
    if not viol:
        res.add("path-ownership", True, ok_message=f"{len(d.commits)} commit, {len(changed)} dosya")
    unverified = sorted({w.name for w in whos.values() if not w.verified})
    if unverified:
        res.add("identity-verified", False, f"rol trailer'dan okundu, push eden kimlikle doğrulanmadı: {unverified}", mode=M("identity-verified"))

    # --- her türde: factory.yaml ve roller ------------------------------------------------------
    if "factory.yaml" in changed:
        try:
            head_fy = yaml.safe_load((d.pr_dir / "factory.yaml").read_text(encoding="utf-8"))
            errs = factory_yaml.validate(head_fy, policy)
        except Exception as e:
            errs = [f"okunamadı: {e}"]
        res.add("factory-yaml", not errs, "; ".join(errs[:6]), mode=M("factory-yaml"), file="factory.yaml")
    if "roles/humans.yaml" in changed:
        try:
            errs = policy.validate_humans(yaml.safe_load((d.pr_dir / "roles/humans.yaml").read_text(encoding="utf-8")))
        except Exception as e:
            errs = [f"okunamadı: {e}"]
        res.add("roles-valid", not errs, "; ".join(errs[:6]), mode=M("roles-valid"), file="roles/humans.yaml")
    if "roles/agents.yaml" in changed:
        try:
            errs = Policy(d.pr_dir).validate_agents()
        except Exception as e:
            errs = [f"okunamadı: {e}"]
        res.add("roles-valid", not errs, "; ".join(errs[:6]), mode=M("roles-valid"), file="roles/agents.yaml")

    # --- secret-scan (her türde; rapor secret'ı yazmaz) ---------------------------------------------
    if M("secret-scan") != "off":
        hits = secret_hits(added_lines(d.files), policy)
        for path, pid in hits[:10]:
            res.add("secret-scan", False, f"eklenen satırda `{pid}` desenine uyan bir değer var", mode=M("secret-scan"), file=path)
        if not hits:
            res.add("secret-scan", True)

    if kind == "human":
        res.notes.append("İnsan PR'ı: tek onaycı modunda onay merge'ün kendisidir (F2, Onay modu). Verifier ve code reviewer verdict'i aranmaz; CI required kalır.")
        return res
    if not is_project:
        res.add("factory-yaml", False, "main'deki factory.yaml okunamadı; proje PR'ı değerlendirilemez", mode=M("factory-yaml"))
        return res

    # --- quarantine (insan PR'ı dışındaki her PR) ------------------------------------------------
    q = fy.get("quarantine") or []
    res.add("quarantine", not q, f"quarantine listesinde acceptance test var: {q}. Liste boşalana kadar hiçbir work item merge olmaz.", mode=M("quarantine"))

    # --- correlation ID -------------------------------------------------------------------
    m = BRANCH.match(d.branch)
    wi = m.group(1) if m else None
    res.add("correlation-id", bool(m), f"branch adı `wi/<WI-ULID>/<ad>` biçiminde olmalı: `{d.branch}`", mode=M("correlation-id"))
    if wi:
        bad = [c.sha[:7] for c in d.commits if len(c.parents) < 2 and whos[c.sha].kind == "agent" and wi not in TRAILER_WI.findall(c.message)]
        res.add("correlation-id", not bad, f"`Factory-Work-Item: {wi}` trailer'ı eksik ya da farklı commit'ler: {bad}", mode=M("correlation-id"))

    if kind == "spec":
        change_id = next(iter(change_dirs))
        il = d.intent_lint or intent_lint.run(d.pr_dir, d.base_dir, change_id, d.branch, policy)
        d.intent_lint = il
        res.add("intent-lint", il.ok, il.summary_line() + (": " + "; ".join(f"{i.rule}: {i.message}" for i in il.failed[:4]) if not il.ok else ""), mode=M("intent-lint"))
        ok, msg = point1_approval(d, policy, ident)
        res.add("point1-approval", ok, msg, mode=M("point1-approval"), ok_message=msg)
        return res

    # --- work item PR'ı ----------------------------------------------------------------------
    change = find_change_by_work_item(d.spec_dir, wi) if wi else None
    if change is None:
        res.add("scope", False, "bu work item'ın main'de onaylı bir change'i yok (spec PR'ı merge olmamış)", mode=M("scope"))
    else:
        intent = change.intent()
        in_scope = d.repo_name in intent.get("repos", []) or d.repo_name == fy.get("spec_home")
        res.add("scope", in_scope, f"repo `{d.repo_name}` onaylı repos listesinde değil: {intent.get('repos')}", mode=M("scope"))

    # merge order ve birleşik acceptance (yalnızca multi-repo; tek repoda acceptance `ci`'ın içindedir)
    multi = is_multi_repo(fy)
    if multi and change is not None and not is_archive:
        order = pr_set(change, fy)
        for r in order[: order.index(d.repo_name)] if d.repo_name in order else []:
            try:
                merged = d.pr_merged is not None and d.pr_merged(r)
                why = f"önce `{r}` PR'ı merge olmalı (merge order: {' → '.join(order)})"
            except Exception as e:
                merged, why = False, f"`{r}` PR'ının durumu okunamadı: {str(e)[:150]}"
            res.add("merge-order", merged, why, mode=M("merge-order"), ref=r, ok_message=f"`{r}` merge oldu")
        actx = policy.identity["status_contexts"]["acceptance"]
        st = d.statuses.get(actx)
        if st is None:
            res.add("acceptance-result", False, f"head SHA'da `{actx}` sonucu yok (birleşik preview)", mode=M("acceptance-result"))
        elif not ident.may_write_verdict("orchestrator", st.get("creator")):
            res.add("acceptance-result", False, f"`{actx}` sonucunu orchestrator'ın kimliği yazmamış ({(st.get('creator') or {}).get('login')}); sayılmaz", mode=M("acceptance-result"))
        else:
            res.add("acceptance-result", st.get("state") == "success", f"`{actx}`: {st.get('state')} — {st.get('description') or ''}", mode=M("acceptance-result"))

    # spec-integrity: onaylı change'e ve arşive yalnızca kendi yolundan dokunulur
    touched_changes = sorted(f for f in changed if re.match(r"^openspec/changes/(?!archive/)", f))
    withdrawn = is_archive and change is not None and bool(changed) and all(
        f["filename"].startswith(f"openspec/changes/{change.id}/") and f.get("status") == "removed" for f in d.files)
    if withdrawn:   # iptal edilen işin yapılmamış change'i kaldırılıyor
        n = change.intent()["issue"]
        res.add("spec-integrity", bool(d.issue_closed and d.issue_closed(n)), f"`{change.id}` kaldırılamaz: intent issue'su (#{n}) kapalı değil",
                mode=M("spec-integrity"), ok_message=f"iptal edilen `{change.id}` kaldırılıyor (#{n} kapalı)")
    elif is_archive and change is not None:
        foreign = [f for f in touched_changes if not f.startswith(f"openspec/changes/{change.id}/")]
        not_removed = [f["filename"] for f in d.files if f["filename"] in touched_changes and f.get("status") != "removed" and not f.get("previous_filename")]
        arch = [f for f in changed if f.startswith("openspec/changes/archive/")]
        wrong = [f for f in arch if not re.match(rf"^openspec/changes/archive/\d{{4}}-\d{{2}}-\d{{2}}-{re.escape(change.id)}/", f)]
        res.add("spec-integrity", not (foreign or not_removed or wrong),
                f"archive PR'ı yalnızca kendi change'ini (`{change.id}`) taşır; yabancı: {foreign[:3]}, taşınmayan: {not_removed[:3]}, yanlış arşiv yolu: {wrong[:3]}", mode=M("spec-integrity"))
        if d.archive_replay is not None and M("archive-bytes") != "off":
            try:
                diff = archive_replay.compare(d.archive_replay(change.id), archive_replay.openspec_tree(d.pr_dir), change.id)
                res.add("archive-bytes", not diff, f"archive PR'ının içeriği pin'li CLI'ın main'de ürettiği sonuçtan farklı: {diff[:5]}",
                        mode=M("archive-bytes"), ok_message="pin'li CLI ile aynı")
            except Exception as e:
                res.add("archive-bytes", False, f"pin'li CLI main'de çalıştırılamadı: {str(e)[:200]}", mode=M("archive-bytes"))
    else:
        res.add("spec-integrity", not touched_changes,
                f"onaylı change yalnızca yeni bir spec PR'ı ve yeni onayla değişir (`approved-change-untouched`): {touched_changes[:4]}", mode=M("spec-integrity"))

    if is_archive:
        return res

    plus = added_lines(d.files)
    touched = set(classes.values())

    # acceptance/ altında skip işareti (fiilen quarantine)
    hits = acceptance_coverage.skip_markers(plus, policy, fy["acceptance"]["tool"])
    for path, ln in hits[:5]:
        res.add("acceptance-skip", False, f"testi atlayan işaret: `{ln}`", mode=M("acceptance-skip"), file=path)

    # existing-test-changed (observe): bu işin olmayan bir acceptance example'in etiketli satırı silinmiş ya da değişmiş
    if M("existing-test-changed") != "off":
        eff = spec_effect(d.spec_dir, change) if change is not None else None
        own = {*eff.own, *eff.removed} if eff else set()
        gone = sorted({(f["filename"], lab.split("/")[0]) for f in d.files if classes.get(f["filename"]) == "test"
                       for ln in (f.get("patch") or "").splitlines() if ln.startswith("-") and not ln.startswith("---")
                       for lab in SCENARIO_LABEL.findall(ln)})
        hits = [(p, s) for p, s in gone if s not in own]
        linked = sorted({s for _, s in gone if s in own and s in (eff.old if eff else {})})
        for path, sid in hits[:10]:
            res.add("existing-test-changed", False, f"intent'e bağlı değil: `{sid}` bu işin acceptance example'i değil, ama testinin etiketli satırı değişmiş; mevcut bir "
                    "acceptance test'in assertion'ı ancak o davranışı değiştiren onaylı bir işle değişir", mode=M("existing-test-changed"), file=path, ref=sid)
        if not hits:
            res.add("existing-test-changed", True, ok_message=f"onaylı intent'e bağlı değişiklik (issue #{change.intent().get('issue')}): {', '.join(linked)}" if linked else "")
        res.data["unlinked_tests"] = sorted({s for _, s in hits})

    _observe_tests_and_interfaces(res, d, policy, fy, change, classes, plus)

    # acceptance-coverage
    if change is not None and "test" in touched:
        if d.hub_dir is not None:   # service repo'su: acceptance/ yoktur; yalnızca reponun görevlerine bakılır
            acceptance_coverage.task_unit_tests(d.pr_dir, change, change.tasks_by_repo().get(d.repo_name, []), policy, res)
        else:
            acceptance_coverage.run(d.pr_dir, d.base_dir, change, policy, res, added_lines=plus, tasks_repo=d.repo_name if multi else None, fork_dir=d.fork_dir)

    # manifest kapsamı (M2)
    for c in d.commits:
        if whos[c.sha].kind != "agent":
            continue
        for f in c.files:
            name = f["filename"]
            if table.is_manifest(name):
                base_f, head_f = d.base_dir / name, d.pr_dir / name
                ok, msg = manifest_scope_ok(name, base_f.read_text(encoding="utf-8") if base_f.is_file() else None,
                                            head_f.read_text(encoding="utf-8") if head_f.is_file() else None, policy)
                res.add("manifest-scope", ok, msg, mode=M("manifest-scope"), file=name, ref=c.sha[:7])

    # verifier ve code reviewer verdict'leri (head SHA'da, rolün kendi kimliğiyle)
    ctx = policy.identity["verdict_contexts"]
    need = []
    if touched & {"code", "test"}:
        need.append("verifier")
    if "code" in touched:
        need.append("code-reviewer")
    for role in need:
        st = d.statuses.get(ctx[role])
        rule = f"{role}-verdict"
        if st is None:
            res.add(rule, False, f"head SHA'da `{ctx[role]}` sonucu yok", mode=M(rule))
        elif not ident.may_write_verdict(role, st.get("creator")):
            res.add(rule, False, f"`{ctx[role]}` sonucunu rolün kendi kimliği yazmamış ({(st.get('creator') or {}).get('login')}); sayılmaz", mode=M(rule))
        else:
            res.add(rule, st.get("state") == "success", f"`{ctx[role]}`: {st.get('state')} — {st.get('description') or ''}", mode=M(rule), ok_message=(st.get("description") or "")[:80])

    # holdout (observe): varsa raporla
    hs = d.statuses.get(policy.identity["status_contexts"]["holdout"])
    if hs is not None:
        res.add("holdout", hs.get("state") == "success", f"holdout raporu: {hs.get('description') or hs.get('state')}", mode=M("holdout"))
    return res


def _observe_tests_and_interfaces(res: Result, d: PRData, policy: Policy, fy: dict, change, classes: dict[str, str], plus: dict[str, str]) -> None:
    """Faz 2'nin observe kuralları. Okunamayan girdi notla geçilir: bu kurallar akışı tutmaz."""
    M = policy.mode
    services = factory_yaml.services_of(fy, d.repo_name)

    if M("unit-test-skip") != "off":
        hits = sorted({h for t in {s["test"]["tool"] for s in services.values()} for h in acceptance_coverage.skip_markers(
            plus, policy, t, within=lambda p: classes.get(p) == "test" and not p.startswith("acceptance/"))})
        for path, ln in hits[:5]:
            res.add("unit-test-skip", False, f"unit test'i atlayan işaret eklenmiş: `{ln}`", mode=M("unit-test-skip"), file=path)
        if not hits:
            res.add("unit-test-skip", True)

    if M("acceptance-count") != "off" and d.hub_dir is None:
        lost, more = acceptance_coverage.lost_tests(d.base_dir, d.pr_dir, d.files, policy, fy["acceptance"]["tool"])
        gone = spec_effect(d.spec_dir, change).removed if change is not None else []
        loose = [(f, n) for f, n, body in lost if not any(acceptance_coverage.count_tag(body, s) for s in gone)]
        res.add("acceptance-count", len(lost) <= more or not loose, f"acceptance test sayısı düşüyor: {len(lost)} silinen, {more} eklenen. Onaylı bir kaldırmaya bağlı olmayanlar: "
                f"{', '.join(n for _, n in loose[:6])}", mode=M("acceptance-count"), file=loose[0][0] if loose else "", ok_message=f"{len(lost)} silinen, {more} eklenen" if lost else "")

    if M("dependency-added") != "off":
        plan = "\n".join(f.read_text(encoding="utf-8") for f in sorted(change.dir.rglob("*.md"))) if change is not None else ""
        known, unknown = [], []
        for name in sorted(n for n in classes if n.rsplit("/", 1)[-1] in ("package.json", "pyproject.toml")):
            try:
                old, new = (listed(name, (root / name).read_text(encoding="utf-8")) if (root / name).is_file() else {} for root in (d.base_dir, d.pr_dir))
            except Exception as e:
                res.notes.append(f"`{name}` okunamadı; `dependency-added` bakılmadı: {str(e)[:120]}")
                continue
            for pkg in sorted(set(new) - set(old)):
                (known if named_in(pkg, plan) else unknown).append((name, pkg))
        for name, pkg in unknown[:10]:
            res.add("dependency-added", False, f"yeni dependency `{pkg}` onaylı change'de geçmiyor", mode=M("dependency-added"), file=name, ref=pkg)
        if not unknown:
            res.add("dependency-added", True, ok_message="onaylı change'de yazan: " + ", ".join(p for _, p in known) if known else "")

    if M("contract-break") != "off" and d.contracts is not None:
        for svc, s in services.items():
            path = s.get("contract")
            if not path:
                continue
            try:
                old, new = d.contracts(path)
                if old is None:
                    res.notes.append(f"`{svc}` contract'ının main'deki hâli yok (`{path}`); `contract-break` bakılmadı")
                    continue
                found = ["contract dosyası kaldırılmış"] if new is None else contract_break.breaks(contract_break.load(old), contract_break.load(new))
            except Exception as e:
                res.notes.append(f"`{svc}` contract'ı okunamadı; `contract-break` bakılmadı: {str(e)[:150]}")
                continue
            res.add("contract-break", not found, f"`{svc}` contract'ında backward incompatible değişiklik: {'; '.join(found[:6])}" + (f" (+{len(found) - 6})" if len(found) > 6 else ""),
                    mode=M("contract-break"), file=path, ref=svc)


def point1_approval(d: PRData, policy: Policy, ident: Identity) -> tuple[bool, str]:
    """Head SHA'da product rolünün karar veren bir üyesinin onayı (F2, point1-approval).

    apps modu: APPROVED review. bootstrap modu: PR'ı operator açtığı için kendi PR'ını approve edemez;
    head SHA'ya bağlı, gövdesi onay komutuyla başlayan review da onay sayılır.
    """
    cmd = policy.identity.get("approve_command", "/approve")
    latest: dict[int, dict] = {}
    for r in d.reviews:
        if r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED") or (r.get("body") or "").strip().startswith(cmd):
            latest[(r.get("user") or {}).get("id")] = r
    stale = False
    for uid, r in latest.items():
        if "product" not in policy.human_roles(user_id=uid, decides_only=True):
            continue
        approved = r.get("state") == "APPROVED" or (ident.mode == "bootstrap" and r.get("state") == "COMMENTED" and (r.get("body") or "").strip().startswith(cmd))
        if not approved:
            continue
        if r.get("commit_id") == d.head_sha:
            return True, f"onaylayan: {r['user']['login']} (head {d.head_sha[:7]})"
        stale = True
    if stale:
        return False, "onay eski bir commit'e verilmiş; yeni commit onayı düşürür. Yeniden onay gerekir."
    hint = f" (bootstrap modu: PR'da \"Review changes\" → Comment ile `{cmd}` yazın)" if ident.mode == "bootstrap" else ""
    return False, "head SHA'da product rolünün karar veren bir üyesinin onayı yok" + hint
