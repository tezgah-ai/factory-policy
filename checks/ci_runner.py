"""Proje CI'ının fabrikaya ait kısmı: factory.yaml'daki komutları çalıştırır.

  python -m checks.ci_runner ci      --work-item <id> --commit <sha>   # unit test'ler + preview + acceptance
  python -m checks.ci_runner deploy  --env test --commit <sha>          # build → deploy → seed → health → url

Fabrika projenin altyapısını bilmez: test komutları ve deploy adapter'ı factory.yaml'dan gelir.
Çıktı: reports/ci-summary.json. Test raporları factory.yaml'daki yollara yazılır; tests-red ilk koşunun
raporunu okur.

Flakiness kuralı (F1): başarısız olan acceptance koşusu aynı commit'te bir kez daha çalıştırılır;
sonuç değişirse test flaky'dir ve CI başarısız sayılır. Kod yazılmadan önceki koşuda (tests_red) testlerin
başarısız olması beklenir; orchestrator orada ikinci koşuyu istemez (`--no-rerun`).
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

from .common.policy import Policy
from .common.spec import find_change_by_work_item

FLAKY_MAX, FLAKY_TIMEOUT = 5, 180   # bundan çok test birden değiştiyse neden tek bir test değildir; tekrar koşusu yapılmaz


def sh(command: str, env: dict | None = None, timeout: int = 1200) -> int:
    print(f"$ {command}", flush=True)
    argv = shlex.split(command)
    if argv and argv[0] in ("python", "python3"):
        argv[0] = sys.executable  # çalıştırıcının kendi yorumlayıcısı (Windows'ta venv için de gerekli)
    child = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"} | (env or {})  # fabrika kodu projenin testlerine sızmaz
    try:
        return subprocess.run(argv, env=child, timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        print("timeout", flush=True)
        return 124


def adapter(fy: dict, command: str, env_name: str, work_item: str, commit: str, out_dir: Path) -> dict:
    path = fy["deploy"]["adapter"]
    out = out_dir / f"deploy-{command}.json"
    cmd = ([sys.executable, path] if path.endswith(".py") else [path]) + [command, "--env", env_name, "--work-item", work_item, "--commit", commit, "--out", str(out)]
    print("$ " + " ".join(cmd), flush=True)
    try:
        rc = subprocess.run(cmd, timeout=600).returncode
    except subprocess.TimeoutExpired:
        rc = 124
    try:
        data = json.loads(out.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    data["ok"] = rc == 0 and data.get("ok", True)  # yalnızca çıkış koduna ve çıktı dosyasına bakılır (G7)
    return data


def failed_tests(report: Path) -> set[str] | None:
    try:
        root = ET.parse(report).getroot()
    except Exception:
        return None
    return {f"{c.get('classname')}::{c.get('name')}" for c in root.iter("testcase") if c.find("failure") is not None or c.find("error") is not None}


def flaky_detail(acc: dict, env: dict, flaky: list[str], report: Path, reports: Path, results: list[set[str] | None]) -> list[dict]:
    """Aralıklı düşen testleri birkaç kez daha koşar; kaç kez düştüğünü, düşen ve geçen birer denemenin izini döndürür. CI sonucunu değiştirmez."""
    repeats = Policy().limits.get("flaky_repeats", 0)
    if not (env.get("FACTORY_TRACE_DIR") and 0 < len(flaky) <= FLAKY_MAX):
        return []
    names = " or ".join(sorted({f.rsplit("::", 1)[1].split("[")[0] for f in flaky}))
    for n in range(3, 3 + repeats):
        report.unlink(missing_ok=True)
        sh(acc["command"], trace_env(env, reports, n) | {"FACTORY_TRACE_ALL": "1", "PYTEST_ADDOPTS": f"{env['PYTEST_ADDOPTS']} -k '{names}'"}, timeout=FLAKY_TIMEOUT)
        results.append(failed_tests(report))
    known = [r for r in results if r is not None]
    rows = []
    for f in sorted((reports / "trace").glob("*/*.json")):
        try:
            rows.append(json.loads(f.read_text(encoding="utf-8")))
        except Exception:
            pass
    return [{"test": t, "runs": len(known), "failed": sum(t in r for r in known),
             **{key: {"trace": row["trace"], "calls": row["calls"]} for key, want in (("failing", "failed"), ("passing", "passed"))
                if (row := next((x for x in rows if x["test"] == t and x["outcome"] == want), None))}} for t in flaky]


def trace_env(env: dict, reports: Path, run: int) -> dict:
    return env | ({"FACTORY_TRACE_DIR": str((reports / "trace" / str(run)).resolve())} if env.get("FACTORY_EVIDENCE_DIR") else {})


def evidence_env(acc: dict, work_item: str, reports: Path) -> dict[str, str]:
    """İşin senaryolarını sınayan testlerin ekranını ve API cevaplarını `reports/evidence`'a yazan pytest eklentisi. Başka araçta kanıt alınmaz."""
    ch = find_change_by_work_item(Path("."), work_item) if work_item and acc["tool"] == "pytest" else None
    if ch is None:
        return {}
    return {"PYTHONPATH": str((Path(__file__).parent / "evidence").resolve()), "FACTORY_EVIDENCE_DIR": str((reports / "evidence").resolve()), "FACTORY_EVIDENCE_IDS": " ".join(ch.scenarios()),
            "PYTEST_ADDOPTS": (os.environ.get("PYTEST_ADDOPTS", "") + " -p factory_evidence").strip()}


def run_ci(fy: dict, work_item: str, commit: str, reports: Path, branch: str, rerun: bool = True) -> dict:
    summary: dict = {"schema": "factory/ci-summary@1", "commit": commit, "work_item": work_item, "unit": {}, "preview": {}, "acceptance": {}, "ok": True}
    if branch.endswith("/archive"):
        # Archive PR'ı ürün koduna dokunmaz; preview kurulmaz ve acceptance çalışmaz (F1, R3-M8)
        summary["skipped"] = "archive PR'ı"
        return summary
    for name, svc in fy["services"].items():
        if svc.get("repo") and svc["repo"] != fy["spec_home"]:
            continue   # service repo'sunun unit test'leri kendi CI'ında koşar (multi-repo)
        rc = sh(svc["test"]["command"])
        summary["unit"][name] = {"rc": rc, "report": svc["test"]["report"]}
        summary["ok"] &= rc == 0
    env_name = f"preview-{work_item or 'ci'}"
    steps = {}
    healthy = True
    url = ""
    for step in ("build", "deploy", "seed", "health", "url"):
        r = adapter(fy, step, env_name, work_item, commit, reports)
        steps[step] = r.get("ok", False)
        if step == "url":
            url = r.get("url", "")
        if not r.get("ok"):
            healthy = False
            steps["reason"] = r.get("reason", "")
            break
    summary["preview"] = {"environment": env_name, "health": healthy, "steps": steps}
    if not healthy:
        summary["ok"] = False
        summary["acceptance"] = {"skipped": "environment_unavailable"}
    else:
        acc = fy["acceptance"]
        report = Path(acc["report"])
        env = trace_env({"PREVIEW_URL": url, **evidence_env(acc, work_item, reports)}, reports, 1)
        detail: list[dict] = []
        rc = sh(acc["command"], env)
        flaky: list[str] = []
        if rc != 0 and rerun and report.is_file():
            first = failed_tests(report)
            keep = report.with_suffix(".first.xml")
            shutil.copy(report, keep)
            env = trace_env(env, reports, 2)
            rc2 = sh(acc["command"], env)
            second = failed_tests(report)
            shutil.copy(report, report.with_suffix(".rerun.xml"))
            if first is not None and second is not None:
                flaky = sorted(first ^ second)
            if rc2 == 0 and not flaky:
                flaky = sorted(first or [])
            try:
                detail = flaky_detail(acc, env, flaky, report, reports, [first, second])
            except Exception as e:   # iz yalnızca yardımcıdır; CI sonucunu değiştirmez
                print(f"flaky izi alınamadı: {type(e).__name__}: {e}", flush=True)
            shutil.copy(keep, report)  # tests-red her zaman ilk koşuyu okur
        summary["acceptance"] = {"rc": rc, "report": acc["report"], "flaky": flaky, "flaky_detail": detail}
        summary["ok"] &= rc == 0 and not flaky
    adapter(fy, "destroy", env_name, work_item, commit, reports)
    return summary


def run_holdout(fy: dict, tests: str, work_item: str, commit: str, reports: Path) -> dict:
    """Holdout senaryolarını projenin bu commit'ine karşı çalıştırır (M5). Testler başka bir repodan gelir; proje onları görmez."""
    summary: dict = {"schema": "factory/holdout-summary@1", "commit": commit, "work_item": work_item, "total": 0, "failed": [], "preview": {}}
    env_name = f"preview-holdout-{work_item or 'ci'}"
    healthy, url, steps = True, "", {}
    for step in ("build", "deploy", "seed", "health", "url"):
        r = adapter(fy, step, env_name, work_item, commit, reports)
        steps[step] = r.get("ok", False)
        url = r.get("url", url)
        if not r.get("ok"):
            healthy = False
            break
    summary["preview"] = {"environment": env_name, "health": healthy, "steps": steps}
    if healthy:
        report = reports / "holdout.xml"
        summary["rc"] = sh(f'python -m pytest "{Path(tests).as_posix()}" -p no:cacheprovider -o junit_family=xunit1 --junitxml={report.as_posix()}', {"PREVIEW_URL": url})
        try:
            cases = list(ET.parse(report).getroot().iter("testcase"))
        except Exception:
            cases = []
        summary["total"] = len(cases)
        for c in cases:
            if c.find("failure") is not None or c.find("error") is not None or c.find("skipped") is not None:
                src = next((p.get("value") for p in c.iter("property") if p.get("name") == "holdout"), "")
                summary["failed"].append({"test": c.get("name"), "example": src})
    adapter(fy, "destroy", env_name, work_item, commit, reports)
    summary["ok"] = healthy and summary["total"] > 0 and not summary["failed"]
    return summary


def run_deploy(fy: dict, env_name: str, commit: str, reports: Path, kill_switch: str | None) -> dict:
    from .gate_policy import kill_switch_on
    summary: dict = {"schema": "factory/deploy-summary@1", "environment": env_name, "commit": commit, "ok": False}
    if kill_switch_on(kill_switch):
        summary["reason"] = "kill switch açık (ya da okunamadı); hiçbir komut çağrılmadı"
        return summary
    for step in ("build", "deploy", "seed", "health", "url"):
        r = adapter(fy, step, env_name, "", commit, reports)
        if not r.get("ok"):
            summary["reason"] = f"{step}: {r.get('reason', 'başarısız')}"
            return summary
        if step == "url":
            summary["url"] = r.get("url", "")
            summary["ephemeral"] = r.get("ephemeral", False)
    summary["ok"] = True
    return summary


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="ci-runner")
    ap.add_argument("mode", choices=["ci", "deploy", "holdout"])
    ap.add_argument("--tests", default="", help="holdout modunda testlerin klasörü")
    ap.add_argument("--work-item", default="")
    ap.add_argument("--commit", default=os.environ.get("GITHUB_SHA", ""))
    ap.add_argument("--branch", default=os.environ.get("GITHUB_HEAD_REF", ""))
    ap.add_argument("--no-rerun", action="store_true", help="başarısız acceptance koşusu yeniden çalıştırılmaz")
    ap.add_argument("--env", default="test")
    ap.add_argument("--kill-switch", default=os.environ.get("FACTORY_KILL_SWITCH"))
    a = ap.parse_args(argv)
    fy = yaml.safe_load(Path("factory.yaml").read_text(encoding="utf-8"))
    reports = Path("reports")
    reports.mkdir(exist_ok=True)
    if a.mode == "ci":
        wi = a.work_item
        if not wi and a.branch.startswith("wi/"):
            wi = a.branch.split("/")[1]
        summary = run_ci(fy, wi, a.commit, reports, a.branch, not a.no_rerun)
        (reports / "ci-summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    elif a.mode == "holdout":
        summary = run_holdout(fy, a.tests, a.work_item, a.commit, reports)
        (reports / "holdout-summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0   # observe: holdout sonucu job'ı kırmızı yapmaz; orchestrator özeti okur
    else:
        summary = run_deploy(fy, a.env, a.commit, reports, a.kill_switch)
        (reports / "deploy-summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
