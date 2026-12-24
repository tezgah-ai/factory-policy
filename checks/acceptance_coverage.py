"""acceptance-coverage (F1, Kapsam kontrolü; Traceability).

Kontrol metin aramasıdır; test aracına özel ayrıştırma yapmaz. Girdi: PR head checkout'u (veri),
base checkout'u, işin change'i.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

from .common.policy import Policy, schema_errors
from .common.result import Result
from .common.spec import SCENARIO_ID, Change, main_spec_scenarios


def count_tag(text: str, tag: str) -> int:
    """Etiketten sonra rakam olmayan bir karakter ya da satır sonu gelmeli: `AC-x-001/2`, `AC-x-001/21` içinde eşleşmez."""
    return len(re.findall(re.escape(tag) + r"(?!\d)", text))


def run(pr_dir: Path, base_dir: Path, change: Change, policy: Policy, res: Result, *, added_lines: dict[str, str] | None = None, tasks_repo: str | None = None) -> None:
    # tasks_repo: multi-repo'da hub'ın adı; görevlerin unit test'leri service repo'larındadır ve burada aranmaz
    mode = policy.mode("acceptance-coverage")
    add = lambda ok, msg, **kw: res.add("acceptance-coverage", ok, msg, mode=mode, **kw)  # noqa: E731
    scenarios = change.scenarios()
    by_cap: dict[str, list[str]] = {}
    for sid in scenarios:
        by_cap.setdefault(SCENARIO_ID.match(sid).group(1), []).append(sid)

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
        # Küme eşitliği: dosyadaki ID'ler = main spec'teki ID'ler ∪ işin ID'leri
        expected = {i for i, c in main_spec_scenarios(base_dir, cap).items()} | set(ids)
        add(set(entries) == expected, f"trace.yaml'daki ID'ler beklenen kümeyle aynı olmalı; eksik: {sorted(expected - set(entries))}, fazla: {sorted(set(entries) - expected)}", file=rel)
        # Önceki işlerin kayıtları değişmez
        base_f = base_dir / rel
        if base_f.is_file():
            old = (yaml.safe_load(base_f.read_text(encoding="utf-8")) or {}).get("scenarios", {})
            changed = sorted(i for i in old if i not in ids and entries.get(i) != old[i])
            add(not changed, f"işin change'inde olmayan ID'lerin kayıtları bu PR'da değişemez: {changed}", file=rel)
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
    if added_lines:
        tasks = set(change.task_numbers())
        for path, text in added_lines.items():
            for sid in set(re.findall(r"AC-[a-z0-9]+(?:-[a-z0-9]+)*-\d{3}", text)):
                if path.endswith("trace.yaml"):
                    continue
                add(sid in scenarios, "eklenen etiket change'de olmayan bir senaryo ID'si taşıyor", file=path, ref=sid)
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


def skip_markers(added_lines: dict[str, str], policy: Policy, tool: str) -> list[tuple[str, str]]:
    """acceptance/ altına eklenen satırlardaki skip işaretleri (fiilen quarantine)."""
    pats = [re.compile(p) for p in policy.tool(tool).get("skip_markers", [])]
    hits = []
    for path, text in added_lines.items():
        if not path.startswith("acceptance/"):
            continue
        for ln in text.splitlines():
            if any(p.search(ln) for p in pats):
                hits.append((path, ln.strip()[:80]))
    return hits
