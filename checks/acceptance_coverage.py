"""acceptance-coverage (F1, Kapsam kontrolü; Traceability).

Kontrol metin aramasıdır; test aracına özel ayrıştırma yapmaz. Girdi: PR head checkout'u (veri),
base checkout'u, işin change'i.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

from .common.delta import spec_effect
from .common.policy import Policy, schema_errors
from .common.result import Result
from .common.spec import SCENARIO_ID, Change, main_spec_scenarios


def count_tag(text: str, tag: str) -> int:
    """Etiketten sonra rakam olmayan bir karakter ya da satır sonu gelmeli: `AC-x-001/2`, `AC-x-001/21` içinde eşleşmez."""
    return len(re.findall(re.escape(tag) + r"(?!\d)", text))


def run(pr_dir: Path, base_dir: Path, change: Change, policy: Policy, res: Result, *, added_lines: dict[str, str] | None = None, tasks_repo: str | None = None,
        fork_dir: Path | None = None) -> None:
    # fork_dir: PR'ın main'den ayrıldığı commit. Önceki işlerin kayıtları onunla karşılaştırılır: main'e sonradan giren işin kaydını bu PR silmiş sayılmaz (conduit-hub#490)
    fork_dir = fork_dir or base_dir
    # tasks_repo: multi-repo'da hub'ın adı; görevlerin unit test'leri service repo'larındadır ve burada aranmaz
    mode = policy.mode("acceptance-coverage")
    add = lambda ok, msg, **kw: res.add("acceptance-coverage", ok, msg, mode=mode, **kw)  # noqa: E731
    effect = spec_effect(base_dir, change)
    scenarios = {i: effect.new[i] for i in effect.own}   # MODIFIED bloğunda değişmeden taşınan senaryo işin senaryosu değildir
    by_cap: dict[str, list[str]] = {}
    for sid in [*scenarios, *effect.removed]:
        by_cap.setdefault(SCENARIO_ID.match(sid).group(1), [])
    for sid in scenarios:
        by_cap[SCENARIO_ID.match(sid).group(1)].append(sid)

    for cap, ids in sorted(by_cap.items()):
        rel = f"acceptance/{cap}/trace.yaml"
        f = pr_dir / rel
        if not f.is_file():
            add(False, "traceability dosyası yok", file=rel)
            continue
        try:
            trace = yaml.safe_load(f.read_text(encoding="utf-8"))
            errs = schema_errors("trace", trace, policy.root)
        except Exception as e:
            add(False, f"okunamadı: {e}", file=rel)
            continue
        if errs:
            add(False, "; ".join(errs[:5]), file=rel)
            continue
        entries = trace["scenarios"]
        fork_f = fork_dir / rel
        old = (yaml.safe_load(fork_f.read_text(encoding="utf-8")) or {}).get("scenarios", {}) if fork_f.is_file() else {}
        # Küme eşitliği: dosyadaki ID'ler = (main spec'teki ID'ler ∪ işin ID'leri) − işin kaldırdığı ID'ler. PR ayrıldıktan sonra main spec'e
        # giren ya da ondan çıkan ID'nin kaydı PR'da aranmaz; ayrıldığı main'de zaten duran kayıt (işi henüz arşivlenmemiş) fazla sayılmaz.
        gone = {i for i in effect.removed if SCENARIO_ID.match(i).group(1) == cap}
        now, then = set(main_spec_scenarios(base_dir, cap)), set(main_spec_scenarios(fork_dir, cap))
        missing = (((now & then) | set(ids)) - gone) - set(entries)
        extra = set(entries) - ((now | then | set(old) | set(ids)) - gone)
        add(not missing and not extra, f"trace.yaml'daki ID'ler beklenen kümeyle aynı olmalı; eksik: {sorted(missing)}, fazla: {sorted(extra)}", file=rel)
        # Önceki işlerin kayıtları değişmez
        if fork_f.is_file():
            changed = sorted(i for i in old if i not in ids and i not in gone and entries.get(i) != old[i])
            add(not changed, f"işin change'inde olmayan ID'lerin kayıtları bu PR'da değişemez: {changed}", file=rel)
        for sid in sorted(gone):
            left = sorted(p.relative_to(pr_dir).as_posix() for p in (pr_dir / "acceptance" / cap).rglob("*") if p.is_file() and p.name != "trace.yaml"
                          and count_tag(p.read_text(encoding="utf-8", errors="replace"), sid))
            add(not left, "bu işin kaldırdığı acceptance example'in testi duruyor", file=", ".join(left), ref=sid)
        for sid in ids:
            want = len(scenarios[sid].then_lines)
            ent = entries.get(sid)
            if not ent:
                add(False, "acceptance example'in testi yok (trace.yaml'da kayıt yok)", file=rel, ref=sid)
                continue
            lines = [t["line"] for t in ent["then"]]
            add(lines == list(range(1, want + 1)), f"her THEN/AND satırı bir teste bağlanmalı; beklenen satırlar 1..{want}, bulunan {lines}", file=rel, ref=sid)
            for t in ent["then"]:
                tf = pr_dir / t["file"]
                tag = f"{sid}/{t['line']}"
                if not tf.is_file():
                    add(False, f"test dosyası yok: {t['file']}", file=rel, ref=tag)
                    continue
                text = tf.read_text(encoding="utf-8", errors="replace")
                n = count_tag(text, tag)
                add(n == 1, f"satır etiketi `{tag}` dosyada tam bir kez geçmeli (bulunan: {n})", file=t["file"], ref=tag)
                add(t["test"] in text, f"bağlanan test dosyada bulunamadı: {t['test']}", file=t["file"], ref=tag)

    # PR'ın eklediği etiketlerde change'de olmayan ID / görev olamaz
    # mevcut bir senaryoya yorumda atıf etiket değildir: etiket satır numarası taşır (`AC-x-001/2`) ya da tırnak ya da köşeli ayraç içindedir
    if added_lines:
        existing = main_spec_scenarios(base_dir)
        tasks = set(change.task_numbers())
        for path, text in added_lines.items():
            for sid in set(re.findall(r"AC-[a-z0-9]+(?:-[a-z0-9]+)*-\d{3}", text)):
                if path.endswith("trace.yaml"):
                    continue
                # main'deki testin satırı değiştiyse etiket yeni değildir; onu `existing-test-changed` gösterir (conduit-hub#97)
                old = base_dir / path
                known = old.is_file() and count_tag(old.read_text(encoding="utf-8", errors="replace"), sid) > 0
                mention = sid in existing and not re.search(rf"{re.escape(sid)}/\d|[\"'\[]{re.escape(sid)}(?!\d)", text)
                add(sid in scenarios or sid in effect.carried or known or mention, "eklenen etiket change'de olmayan bir senaryo ID'si taşıyor", file=path, ref=sid)
            for num in set(re.findall(re.escape(change.id) + r"#(\d+(?:\.\d+)+)", text)):
                add(num in tasks, "eklenen etiket tasks.md'de olmayan bir görev numarası taşıyor", file=path, ref=f"{change.id}#{num}")

    if tasks_repo is None:
        task_unit_tests(pr_dir, change, change.task_numbers(), policy, res)


def task_unit_tests(pr_dir: Path, change: Change, tasks: list[str], policy: Policy, res: Result) -> None:
    """Her görevin en az bir unit test'i (Faz 1'de observe). Multi-repo'da `tasks` yalnızca o reponun görevleridir."""
    tmode = policy.mode("task-unit-tests")
    if tmode != "off":
        tagged = set()
        for p in pr_dir.rglob("*"):
            if p.is_file() and "/tests/" in p.as_posix() + "/" and p.suffix in (".py", ".ts", ".js", ".tsx"):
                try:
                    tagged |= set(re.findall(re.escape(change.id) + r"#(\d+(?:\.\d+)+)", p.read_text(encoding="utf-8", errors="replace")))
                except OSError:
                    pass
        missing = [t for t in tasks if t not in tagged]
        res.add("task-unit-tests", not missing, f"unit test'i olmayan görevler: {missing}", mode=tmode)


def lost_tests(base_dir: Path, pr_dir: Path, files: list[dict], policy: Policy, tool: str) -> tuple[list[tuple[str, str, str]], int]:
    """(PR'ın sildiği acceptance test'ler: (dosya, ad, gövde), eklediği test sayısı). Silinen test PR'ın diff'inde de aranır: branch
    main'den gerideyse main'e sonradan eklenen test silinmiş sayılmaz."""
    rx = policy.tool(tool).get("test_definition")
    if not rx:
        return [], 0
    rx = re.compile(rx)

    def tests(root: Path) -> dict[tuple[str, str], str]:
        out: dict[tuple[str, str], str] = {}
        for p in sorted((root / "acceptance").rglob("*")):
            if not p.is_file() or p.suffix not in (".py", ".ts", ".tsx", ".js"):
                continue
            cur = None
            for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if m := rx.match(ln):
                    cur = (p.relative_to(root).as_posix(), m.group(1))
                    out[cur] = ""
                if cur:
                    out[cur] += ln + "\n"
        return out
    old, new = tests(base_dir), tests(pr_dir)
    minus = {f.get("previous_filename") or f["filename"]: None if f.get("patch") is None else [ln[1:] for ln in f["patch"].splitlines() if ln.startswith("-")] for f in files}

    def deleted(path: str, name: str) -> bool:
        if path not in minus:
            return False
        return minus[path] is None or any((m := rx.match(ln)) and m.group(1) == name for ln in minus[path])   # GitHub büyük diff'i vermez
    return [(f, n, body) for (f, n), body in old.items() if (f, n) not in new and deleted(f, n)], len(set(new) - set(old))


def skip_markers(added_lines: dict[str, str], policy: Policy, tool: str, within=lambda path: path.startswith("acceptance/")) -> list[tuple[str, str]]:
    """Eklenen satırlardaki skip işaretleri; varsayılan kapsam acceptance/ (fiilen quarantine)."""
    pats = [re.compile(p) for p in policy.tool(tool).get("skip_markers", [])]
    hits = []
    for path, text in added_lines.items():
        if not within(path):
            continue
        for ln in text.splitlines():
            if any(p.search(ln) for p in pats):
                hits.append((path, ln.strip()[:80]))
    return hits
