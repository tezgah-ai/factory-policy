"""intent-lint: spec PR'ının mekanik olgunluk kontrolü (F1, Olgunluk).

Girdi: PR head'inin checkout'u (veri olarak; hiçbir şey çalıştırılmaz), base (main) checkout'u,
change ID ve head branch adı. Girdi okunamazsa sonuç başarısızdır (G6).
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote

import yaml

from .. import archive_replay
from ..common.delta import independent, OPS, Effect, main_requirements, scenario_key, spec_effect
from ..common.paths import any_match
from ..common.policy import Policy, schema_errors
from ..common.result import Result
from ..common.spec import (BRANCH, SCENARIO_ID, SCENARIO_ID_ANY, Change, all_ids_elsewhere, list_changes, main_spec_scenarios,
                           openspec_validate, parse_spec_md)

EVIDENCE = re.compile(r"(openspec/specs/\S+|[\w.-]+:[^\s:]+:\d+|AC-[a-z0-9-]+-\d{3}|\[tahmin\])")
IMPACT_SUBSECTIONS = ["Etkilenen repolar ve sıra", "Mevcut durum", "Değişecekler ve eklenecekler",
                      "Etkilenen mevcut acceptance example'ler", "Protected rule'lar"]


def md_sections(text: str, level: int = 2) -> dict[str, str]:
    """`## ` başlıklarını gövdeleriyle döndürür (sıra korunur)."""
    prefix = "#" * level + " "
    out, cur = {}, None
    for ln in text.splitlines():
        if ln.startswith(prefix):
            cur = ln[len(prefix):].strip()
            out[cur] = []
        elif cur is not None and not (ln.startswith("#" * (level - 1) + " ") and level > 1):
            out[cur].append(ln)
    return {k: "\n".join(v).strip() for k, v in out.items()}


def list_items(body: str) -> list[str]:
    items, cur = [], None
    for ln in body.splitlines():
        if ln.startswith("- "):
            if cur is not None:
                items.append(cur)
            cur = ln[2:]
        elif cur is not None:
            cur += "\n" + ln
    if cur is not None:
        items.append(cur)
    return [i.strip() for i in items]


def backtick_ids(body: str) -> list[str] | None:
    """Her kalem ``- `<ID>`: metin`` biçiminde olmalı; değilse None."""
    ids = []
    for it in list_items(body):
        m = re.match(r"^`([^`]+)`:\s*\S", it)
        if not m:
            return None
        ids.append(m.group(1))
    return ids


def named(body: str, names: set[str]) -> list[str] | None:
    """`backtick_ids` gibi, ama bilinen bir ad ters tırnaksız ya da kalın da yazılabilir (biçim değil bilgi denetlenir)."""
    known = {" ".join(n.split()).casefold(): n for n in names}
    ids = []
    for it in list_items(body):
        head, sep, text = it.partition(":")
        name = " ".join(head.replace("`", "").replace("**", "").strip(' "“”').split())
        if not sep or not text.strip():
            return None
        ids.append(known.get(name.casefold(), name))
    return ids


def run(pr_dir: Path, base_dir: Path, change_id: str, branch: str, policy: Policy, *, now: datetime | None = None,
        skip_openspec: bool = False) -> Result:
    res = Result("intent-lint")
    mode = policy.mode("intent-lint")
    add = lambda rule, ok, msg="", **kw: res.add(rule, ok, msg, mode=mode, **kw)  # noqa: E731
    ch = Change(pr_dir, change_id)
    rel = f"openspec/changes/{change_id}"

    # --- intent.yaml ------------------------------------------------------------------
    try:
        intent = ch.intent()
        errs = schema_errors("intent", intent, policy.root)
    except Exception as e:  # ayrıştırılamıyor
        add("intent-schema", False, f"intent.yaml okunamadı: {e}", file=f"{rel}/intent.yaml")
        return res
    add("intent-schema", not errs, "; ".join(errs[:5]), file=f"{rel}/intent.yaml")
    if errs:
        return res
    m = BRANCH.match(branch or "")
    add("intent-schema", bool(m) and m.group(1) == intent["work_item"],
        f"work_item ({intent['work_item']}) branch adındaki ID ile aynı olmalı (`{branch}`)", file=f"{rel}/intent.yaml")
    add("intent-schema", intent["change_id"] == change_id, "change_id klasör adıyla aynı olmalı", file=f"{rel}/intent.yaml")
    add("open-questions", not intent["open_questions"],
        f"{len(intent['open_questions'])} açık soru var; cevaplanmadan onaya gönderilemez", file=f"{rel}/intent.yaml")

    # --- factory.yaml'a göre (main'deki sürüm) -----------------------------------------------
    try:
        fy = yaml.safe_load((base_dir / "factory.yaml").read_text(encoding="utf-8"))
    except Exception as e:
        add("repos", False, f"factory.yaml okunamadı: {e}")
        return res
    known = set(fy.get("repos", []))
    bad = [r for r in intent["repos"] if r not in known or r == fy.get("holdout_repo")]
    add("repos", not bad, f"factory.yaml'da olmayan repo: {bad}", file=f"{rel}/intent.yaml")
    rule_ids = {r["id"] for r in fy.get("protected_rules") or []}
    bad = [c for c in intent["constraints"] if c not in rule_ids]
    add("constraints", not bad, f"protected_rules'ta olmayan ID: {bad}", file=f"{rel}/intent.yaml")

    # --- .openspec.yaml -------------------------------------------------------------------
    meta_raw = ch.read(".openspec.yaml")
    if meta_raw is not None:
        meta = yaml.safe_load(meta_raw) or {}
        extra = set(meta) - {"schema", "created"}
        add("openspec-meta", not extra, f".openspec.yaml yalnızca schema ve created taşır; fazlası: {sorted(extra)}", file=f"{rel}/.openspec.yaml")

    # --- change klasöründe yalnızca tanımlı dosyalar --------------------------------------------
    allowed = re.compile(r"^(intent\.yaml|proposal\.md|tasks\.md|design\.md|\.openspec\.yaml|specs/[a-z0-9]+(-[a-z0-9]+)*/spec\.md)$")
    extra = sorted(p.relative_to(ch.dir).as_posix() for p in ch.dir.rglob("*") if p.is_file() and not allowed.match(p.relative_to(ch.dir).as_posix()))
    add("change-files", not extra, f"change klasöründe tanımlı olmayan dosya: {extra}", file=rel)

    # --- spec delta'sı ----------------------------------------------------------------------
    caps = ch.capabilities()
    add("delta-present", bool(caps), "change en az bir capability için spec delta'sı taşımalı", file=f"{rel}/specs")
    ids_here: list[str] = []
    effect = spec_effect(base_dir, ch)
    elsewhere = all_ids_elsewhere(base_dir, change_id)
    for cap in caps:
        f = f"{rel}/specs/{cap}/spec.md"
        d = parse_spec_md((pr_dir / f).read_text(encoding="utf-8"))
        allowed_heads = [f"{op} Requirements" for op in OPS]
        extra = [s for s in d["sections"] if s not in (*allowed_heads, "Purpose")]
        add("delta-sections", not extra, f"yalnızca {', '.join(allowed_heads)} (ve yeni capability'de Purpose) bölümü olur; bulunan: {extra}", file=f)
        errs = [msg for c, msg in effect.errors if c == cap]
        add("delta-applies", not errs, "; ".join(errs[:4]), file=f)
        is_new = not (base_dir / "openspec" / "specs" / cap / "spec.md").is_file()
        if is_new:
            add("purpose", len(d["purpose"]) >= 50, "yeni capability en az 50 karakterlik `## Purpose` bölümü ister", file=f)
        elif effect.touched.get(cap):
            # MODIFIED ve REMOVED bugünkü metne göre yazılır; main'deki spec o arada değiştiyse delta eski metni geri getirebilir
            mine = pr_dir / "openspec" / "specs" / cap / "spec.md"
            fresh = mine.is_file() and _lines(mine) == _lines(base_dir / "openspec" / "specs" / cap / "spec.md")
            add("base-fresh", fresh, f"openspec/specs/{cap}/spec.md bu change yazıldıktan sonra main'de değişmiş; delta güncel spec'e göre yeniden yazılmalı", file=f)
        reqs = d["requirements"].get("ADDED Requirements", []) + d["requirements"].get("MODIFIED Requirements", [])
        other_ops = any(s in d["sections"] for s in ("REMOVED Requirements", "RENAMED Requirements"))
        add("requirement-scenarios", (bool(reqs) or other_ops) and all(c >= 1 for _, c in reqs),
            "her gereksinim en az bir senaryo içerir: " + ", ".join(n for n, c in reqs if c < 1), file=f)
        add("scenario-id", not d["bad_headings"], f"ID biçimine uymayan senaryo başlığı: {d['bad_headings']}", file=f)
        for s in d["sections"].get("ADDED Requirements", []) + d["sections"].get("MODIFIED Requirements", []):
            mm = SCENARIO_ID.match(s.id)
            if mm and mm.group(1) != cap:
                add("scenario-id", False, f"ID'nin capability parçası klasör adıyla (`{cap}`) aynı olmalı", file=f, ref=s.id)
            if not s.then_lines:
                add("scenario-then", False, "senaryoda en az bir THEN satırı olmalı", file=f, ref=s.id)
            ids_here.append(s.id)
        # capability başına tek change; yalnızca ayrı gereksinimler ekleyen iki change yan yana yürür. main'deki change'in düzeltmesi bundan muaftır: iki süren iş birbirinin konusuna girerse ikisi de
        # geçemezdi. Onların sırasını orchestrator tutar.
        others = [] if change_id in list_changes(base_dir) else [c for c in list_changes(base_dir) if c != change_id and (base_dir / "openspec" / "changes" / c / "specs" / cap).is_dir()]
        others = [c for c in others if not independent((pr_dir / f).read_text(encoding="utf-8"), Change(base_dir, c).read(f"specs/{cap}/spec.md") or "")]
        add("one-change-per-capability", not others, f"`{cap}` capability'sine dokunan arşivlenmemiş başka change var: {others}", file=f)
    _behavior_suspects(res, policy, base_dir, ch, caps, effect)
    dups = sorted({i for i in ids_here if ids_here.count(i) > 1})
    add("id-unique", not dups, f"change içinde yinelenen ID: {dups}")
    add("id-unique", not effect.duplicates, f"change uygulanınca birden çok gereksinimde geçen ID: {effect.duplicates}")
    kept = set(effect.modified) | set(effect.carried)   # mevcut senaryo: MODIFIED bloğunda kalan ya da başka bir gereksinime taşınan
    used = sorted(i for i in set(ids_here) - kept if i in elsewhere)
    add("id-unique", not used, "daha önce kullanılmış ID: " + ", ".join(f"{i} ({elsewhere[i]})" for i in used))
    bad = [i for i in intent["nondeterministic"] if i not in ids_here]
    add("nondeterministic", not bad, f"nondeterministic listesinde change'de olmayan ID: {bad}", file=f"{rel}/intent.yaml")
    _behavior_changes(add, intent, effect, base_dir, ch, policy, rel, skip_openspec)

    # --- tasks.md ------------------------------------------------------------------------
    repos_in_tasks = ch.task_repos()
    add("tasks-repos", sorted(repos_in_tasks) == sorted(intent["repos"]) and len(repos_in_tasks) == len(set(repos_in_tasks)),
        f"tasks.md repo başlıkları ({repos_in_tasks}) repos listesiyle ({intent['repos']}) birebir aynı olmalı", file=f"{rel}/tasks.md")
    nums = ch.task_numbers()
    add("tasks-repos", len(nums) == len(set(nums)), f"görev numaraları repolar arasında da tekrarsız olmalı: {sorted({n for n in nums if nums.count(n) > 1})}", file=f"{rel}/tasks.md")
    # merge order: tasks.md'nin repo sırası servis bağımlılıklarına uyar (provider önce)
    for name, svc in (fy.get("services") or {}).items():
        here = svc.get("repo") or fy.get("spec_home")
        for dep in svc.get("depends_on", []):
            there = (fy["services"].get(dep) or {}).get("repo") or fy.get("spec_home")
            if here != there and fy.get("spec_home") not in (here, there) and here in repos_in_tasks and there in repos_in_tasks:
                add("tasks-repos", repos_in_tasks.index(there) < repos_in_tasks.index(here),
                    f"`{there}` (`{dep}`) `{here}` reposundan önce gelmeli: `{name}` ona bağlı (merge order)", file=f"{rel}/tasks.md")
    add("tasks-repos", bool(ch.task_numbers()), "tasks.md en az bir numaralı görev taşımalı (`- [ ] 1.1 ...`)", file=f"{rel}/tasks.md")
    if (paths_mode := policy.mode("task-paths")) != "off":
        bad = human_task_paths(ch.read("tasks.md") or "", policy, fy)
        res.add("task-paths", not bad, "görev, hiçbir agent'ın yazamadığı dosyayı istiyor: " + ", ".join(f"{n} `{p}`" for n, p in bad)
                + ". Dosyayı görevden çıkarın ve `outbox/pr.md`'nin `## İnsandan beklenen` bölümüne yazın", mode=paths_mode, file=f"{rel}/tasks.md")

    # --- proposal.md ---------------------------------------------------------------------
    _proposal(res, add, ch, intent, policy, rel, effect)

    # --- etki analizi eski değil -----------------------------------------------------------
    stale_days = policy.limits.get("intent_lint", {}).get("stale_days", 14)
    last = _last_commit_time(pr_dir, rel)
    if last:
        age = ((now or datetime.now(timezone.utc)) - last).days
        add("impact-fresh", age <= stale_days, f"change'e dokunan son commit {age} gün önce; sınır {stale_days} gün")

    # --- OpenSpec doğrulaması ------------------------------------------------------------
    if skip_openspec:
        res.skip("openspec-validate", "atlandı")
    else:
        ok, msg = openspec_validate(pr_dir, change_id)
        add("openspec-validate", ok, msg)

    # --- onaylı hâl ile fark (yeniden giriş; bilgi) -----------------------------------------
    base_ch = Change(base_dir, change_id)
    if base_ch.exists():
        old, new = base_ch.scenarios(), ch.scenarios()
        diff = {"added": sorted(set(new) - set(old)), "removed": sorted(set(old) - set(new)),
                "modified": sorted(i for i in set(old) & set(new) if old[i].text != new[i].text)}
        res.data["approved_diff"] = diff
        res.notes.append(f"Onaylı change'e göre fark: eklenen {diff['added']}, değişen {diff['modified']}, silinen {diff['removed']}")
    res.data["scenarios"] = sorted(set(ids_here))
    res.data["behavior"] = {"modified": effect.modified, "removed": effect.removed, "carried": effect.carried, "statements": [n for n, _, _ in effect.statements]}
    return res


def human_task_paths(tasks: str, policy: Policy, fy: dict | None = None) -> list[tuple[str, str]]:
    """Görevlerde adı geçen, agent'ların yazamadığı dosyalar: (görev no, yol). Coder bu görevi yapamaz ve iş ancak kod aşamasında park edilir
    (conduit-hub#531, `vite.config.ts`). Yalnızca bağlanamayan yollar, projenin human yolları ve `intent_lint.human_files` desenleri aranır: sınıfı belirsiz
    her adı saymak (`api.ts`, `user.password`) 104 eski görev listesinde 25 yanlış uyarı veriyordu."""
    table = policy.path_table(fy)
    patterns = [*policy.ownership.get("unbindable", []), *(policy.limits.get("intent_lint", {}).get("human_files") or []),
                *(x for p in table.project_human for x in (p, f"{p}/**"))]
    out, repo = [], ""
    for ln in tasks.splitlines():
        if ln.startswith("## "):
            repo = ln[3:].strip()
        if not (m := re.match(r"^- \[[ xX]\] (\d+(?:\.\d+)+)\b", ln)):
            continue
        for name in re.findall(r"`([^`\s]+)`", ln):
            path = re.sub(r":\d+(-\d+)?$", "", name).removeprefix("./").removeprefix(f"{repo}/")
            if any_match(patterns, path) and table.classify(path) == "human" and (m[1], path) not in out:
                out.append((m[1], path))
    return out


def _lines(p: Path) -> list[str]:
    return p.read_text(encoding="utf-8").splitlines()


def _behavior_changes(add, intent: dict, e: Effect, base_dir: Path, ch: Change, policy: Policy, rel: str, skip_openspec: bool) -> None:
    """`behavior_changes`, delta'nın gerçekten değiştirdiği senaryolarla birebir aynıdır. Hesap, archive'ın pin'li CLI ile ürettiği
    spec'le de karşılaştırılır: archive farklı bir sonuç yazacaksa ya da reddedecekse onaya gidilmez."""
    kinds = {"modified": "değişen", "removed": "kaldırılan"}
    declared = {(b["scenario"], b["kind"]) for b in intent["behavior_changes"]}
    real = {(b["scenario"], b["kind"]) for b in e.listed()}
    show = lambda rows: ", ".join(f"{i} ({kinds[k]})" for i, k in sorted(rows)) or "yok"  # noqa: E731
    add("behavior-changes", declared == real, f"behavior_changes delta'nın değiştirdiği senaryolarla aynı olmalı; eksik: {show(real - declared)}, fazla: {show(declared - real)}",
        file=f"{rel}/intent.yaml")
    if skip_openspec or e.errors or not any(e.touched.values()):
        return
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(base_dir / "openspec", root / "openspec")
            dest = root / "openspec" / "changes" / ch.id
            shutil.rmtree(dest, ignore_errors=True)
            shutil.copytree(ch.dir, dest)
            after = Path(tmp) / "after"
            for name, data in archive_replay.replay(root, ch.id, str(policy.versions["openspec"])).items():
                (after / name).parent.mkdir(parents=True, exist_ok=True)
                (after / name).write_bytes(data)
            got = {s.id: scenario_key(s) for cap in ch.capabilities() for r in main_requirements(after, cap).values() for s in r.scenarios}
        want = {i: scenario_key(s) for i, s in e.new.items()}
        diff = sorted(i for i in set(got) | set(want) if got.get(i) != want.get(i))
        add("behavior-changes", not diff, f"OpenSpec archive'ının ürettiği spec beklenenden farklı: {diff[:6]}", file=rel)
    except Exception as x:
        add("behavior-changes", False, f"OpenSpec archive'ı bu change'i uygulayamadı: {str(x)[-300:]}", file=rel)


REQUEST = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE)\s+(/[^\s`?]*)")


def _when(s) -> list[str]:
    """Senaryonun WHEN satırı ve ona bağlı AND satırları."""
    out, on = [], False
    for ln in s.lines:
        m = re.match(r"^\s*-\s*\*\*(GIVEN|WHEN|THEN|AND)\*\*\s*(.*)$", ln)
        if not m:
            continue
        if m.group(1) != "AND":
            on = m.group(1) == "WHEN"
        if on:
            out.append(m.group(2))
    return out


def _requests(s) -> set[tuple[str, str]]:
    """Senaryonun WHEN'inde yazan istekler: (method, path). Path'teki değişken parçalar (sayı, `{id}`, `<id>`, `:id`) eşitlenir;
    query değerleri atılır."""
    out = set()
    for ln in _when(s):
        for method, path in REQUEST.findall(unquote(ln)):
            parts = ["{}" if re.fullmatch(r"\d+|\{[^}]*\}|<[^>]*>|:\w+", seg) else seg for seg in path.rstrip("/.,;").split("/")]
            out.add((method, "/".join(parts) or "/"))
    return out


def _behavior_suspects(res: Result, policy: Policy, base_dir: Path, ch: Change, caps: list[str], effect: Effect | None = None) -> None:
    """behavior-change-suspect (observe): ADDED olarak yazılmış bir senaryo, capability'nin mevcut bir senaryosuyla aynı
    isteği (method ve path) yapıyorsa raporlar. Yeni bir endpoint hiç işaretlenmez. Kanıt değildir; nokta 1 onaycısına
    işarettir: mevcut bir endpoint'in bir girdideki cevabı değişiyor olabilir (`trim-greeting-name` gözlemi). Change'in
    MODIFIED ya da REMOVED ile zaten bildirdiği senaryolar sayılmaz."""
    mode = policy.mode("behavior-change-suspect")
    if mode == "off":
        return
    told = set(effect.modified) | set(effect.removed) if effect else set()
    groups: dict[tuple, tuple[list[str], set[str]]] = {}   # istek kümesi -> (yeni senaryolar, mevcut senaryolar)
    for cap in caps:
        main = base_dir / "openspec" / "specs" / cap / "spec.md"
        if not main.is_file():
            continue
        old = [(o.id, _requests(o)) for scs in parse_spec_md(main.read_text(encoding="utf-8"))["sections"].values() for o in scs if o.id not in told]
        known = {i for i, _ in old} | told
        for new in ch.delta(cap)["sections"].get("ADDED Requirements", []):
            if new.id in known:   # başka bir gereksinime taşınan mevcut senaryo
                continue
            reqs = _requests(new)
            same = {oid for oid, r in old if r & reqs}
            if same:
                g = groups.setdefault(tuple(sorted(reqs)), ([], set()))
                g[0].append(new.id)
                g[1].update(same)
    for reqs, (new_ids, same) in groups.items():   # endpoint başına tek satır
        res.add("behavior-change-suspect", False, f"mevcut bir endpoint'e ({', '.join(f'{m} {p}' for m, p in reqs)}) {len(new_ids)} yeni senaryo: "
                f"{', '.join(new_ids[:8])}. Aynı isteği yapan mevcut senaryolar: {', '.join(sorted(same)[:4])}. Bu girdilerin bugünkü cevabı "
                f"değişiyorsa iş bir davranış değişikliğidir; onaylamadan önce bakın.", mode=mode, ref=new_ids[0])
    if not groups:
        res.add("behavior-change-suspect", True)


def _proposal(res: Result, add, ch: Change, intent: dict, policy: Policy, rel: str, effect: Effect) -> None:
    f = f"{rel}/proposal.md"
    text = ch.read("proposal.md")
    if text is None:
        add("proposal-sections", False, "proposal.md yok", file=f)
        return
    template_heads = [ln[3:].strip() for ln in policy.template("openspec/proposal.md").splitlines() if ln.startswith("## ")]
    secs = md_sections(text, 2)
    add("proposal-sections", list(secs) == template_heads,
        f"`## ` başlıkları şablonla aynı metin ve sırada olmalı. Beklenen: {template_heads}; bulunan: {list(secs)}", file=f)
    if list(secs) != template_heads:
        return
    add("proposal-sections", bool(secs["Kapsam dışı"]), "\"Kapsam dışı\" boş olamaz", file=f)
    impact = secs["Etki analizi"]
    sub = md_sections(impact, 3)
    add("proposal-sections", list(sub) == IMPACT_SUBSECTIONS, f"\"Etki analizi\" şu beş `### ` alt başlığını bu sırayla taşır: {IMPACT_SUBSECTIONS}", file=f)
    changed_ids = set(effect.modified) | set(effect.removed)
    body = secs["Davranış değişiklikleri"]
    if not effect.changes_behavior:
        add("proposal-sections", bool(body), "\"Davranış değişiklikleri\" boş olamaz; değişiklik yoksa `Yok` yazar", file=f)   # senaryosu olmayan bir etkinin açıklaması onaycıya bilgidir
    else:
        names = {n for n, _, _ in effect.statements}
        ids = named(body, changed_ids | names)
        # beklenen kalemlerin hepsi olmalı; onaycıya ek açıklama serbesttir, değişmeyen bir senaryoyu değişmiş göstermek değildir
        wrong = {i for i in ids or () if re.fullmatch(r"AC-[a-z0-9-]+-\d{3}", i)} - changed_ids
        ok = bool(ids) and not wrong and changed_ids <= set(ids) and (bool(changed_ids) or names <= set(ids))
        add("proposal-sections", ok, "\"Davranış değişiklikleri\" her değişen ya da kaldırılan senaryoyu (yalnızca gereksinim cümlesi değişiyorsa gereksinimin adını) "
            f"``- `<ID>`: bugün ... → bu işten sonra ...`` biçiminde yazar. Beklenen: {sorted(changed_ids or names)}", file=f)
    if list(sub) != IMPACT_SUBSECTIONS:
        return
    items = list_items(sub["Mevcut durum"])
    noev = [i.splitlines()[0][:60] for i in items if not EVIDENCE.search(i)]
    add("proposal-sections", bool(items) and not noev, "\"Mevcut durum\" kalemleri kanıt ya da `[tahmin]` taşımalı: " + "; ".join(noev), file=f)
    body = sub["Etkilenen mevcut acceptance example'ler"]
    add("affected-examples", body == "Yok" if not changed_ids else set(SCENARIO_ID_ANY.findall(body)) == changed_ids,
        f"bölüm delta'nın değiştirdiği ya da kaldırdığı senaryoları yazar, yoksa tam olarak `Yok`. Beklenen: {sorted(changed_ids) or 'Yok'}", file=f)
    # Kısıtlar ve Başarı kriterleri: ID kümeleri intent.yaml ile aynı
    for head, want in (("Kısıtlar", intent["constraints"]), ("Başarı kriterleri", [c["id"] for c in intent["criteria"]])):
        body = secs[head]
        if not want:
            add("proposal-ids", body == "Yok", f"\"{head}\" listesi boşsa bölüm tam olarak `Yok` yazar", file=f)
        else:
            ids = backtick_ids(body)
            add("proposal-ids", ids is not None and sorted(ids) == sorted(want),
                f"\"{head}\" kalemleri ``- `<ID>`: metin`` biçiminde ve intent.yaml'daki ID'lerle aynı olmalı ({want})", file=f)
    # Protected rule'lar
    body = sub["Protected rule'lar"]
    if body != "Yok":
        for it in list_items(body):
            m = re.match(r"^`([^`]+)`:\s*(korunuyor|çelişiyor)\b", it)
            add("constraints", bool(m), "kalem ``- `<ID>`: korunuyor`` ya da ``- `<ID>`: çelişiyor`` ile başlamalı", file=f)
            if m and m.group(2) == "çelişiyor":
                add("constraints", False, f"protected rule `{m.group(1)}` ile çelişiyor; kural ancak factory.yaml'ı değiştiren insan PR'ıyla değişir", file=f)


def _last_commit_time(repo_dir: Path, rel: str) -> datetime | None:
    try:
        p = subprocess.run(["git", "log", "-1", "--format=%cI", "--", rel], cwd=repo_dir, capture_output=True, text=True)
        return datetime.fromisoformat(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip() else None
    except Exception:
        return None
