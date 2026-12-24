"""OpenSpec change klasörünün ve spec'lerin okunması (F1)."""
from __future__ import annotations

import re
import subprocess
import shutil
import json
from pathlib import Path

import yaml

SCENARIO_ID = re.compile(r"^AC-([a-z0-9]+(?:-[a-z0-9]+)*)-(\d{3})$")
SCENARIO_ID_ANY = re.compile(r"AC-[a-z0-9]+(?:-[a-z0-9]+)*-\d{3}")
WORK_ITEM = re.compile(r"WI-[0-9A-HJKMNP-TV-Z]{26}")
BRANCH = re.compile(r"^wi/(WI-[0-9A-HJKMNP-TV-Z]{26})/([A-Za-z0-9._-]+)$")
TRAILER_WI = re.compile(r"^Factory-Work-Item:\s*(WI-[0-9A-HJKMNP-TV-Z]{26})\s*$", re.M)
TRAILER_ROLE = re.compile(r"^Factory-Role:\s*([a-z-]+)\s*$", re.M)


class Scenario:
    def __init__(self, sid: str, title: str, requirement: str, lines: list[str]):
        self.id, self.title, self.requirement, self.lines = sid, title, requirement, lines

    @property
    def then_lines(self) -> list[str]:
        """THEN ve onu izleyen AND satırları; GIVEN/WHEN'e bağlı AND sayılmaz."""
        out, in_then = [], False
        for ln in self.lines:
            m = re.match(r"^- \*\*(GIVEN|WHEN|THEN|AND)\*\*\s*(.*)$", ln.strip())
            if not m:
                continue
            kw = m.group(1)
            if kw == "THEN":
                in_then = True
                out.append(m.group(2))
            elif kw == "AND" and in_then:
                out.append(m.group(2))
            elif kw in ("GIVEN", "WHEN"):
                in_then = False
        return out

    @property
    def text(self) -> str:
        return "\n".join(self.lines).strip()


def parse_spec_md(text: str) -> dict:
    """-> {'sections': {başlık: [Scenario]}, 'purpose': str, 'requirements': {section: [ad]}, 'bad_headings': [...]}"""
    sections: dict[str, list[Scenario]] = {}
    requirements: dict[str, list[tuple[str, int]]] = {}
    purpose_lines, bad = [], []
    section = req = None
    cur: Scenario | None = None
    for ln in text.splitlines():
        if ln.startswith("## "):
            section, req, cur = ln[3:].strip(), None, None
            sections.setdefault(section, [])
            requirements.setdefault(section, [])
        elif ln.startswith("### Requirement:"):
            req, cur = ln.split(":", 1)[1].strip(), None
            requirements.setdefault(section or "", []).append([req, 0])
        elif ln.startswith("#### Scenario:"):
            head = ln.split(":", 1)[1].strip()
            sid, _, title = head.partition(" ")
            if not SCENARIO_ID.match(sid):
                bad.append(head)
            cur = Scenario(sid, title.strip(), req or "", [])
            sections.setdefault(section or "", []).append(cur)
            if requirements.get(section or ""):
                requirements[section or ""][-1][1] += 1
        elif cur is not None:
            cur.lines.append(ln)
        elif section == "Purpose":
            purpose_lines.append(ln)
    return {"sections": sections, "purpose": "\n".join(purpose_lines).strip(),
            "requirements": {k: [(n, c) for n, c in v] for k, v in requirements.items()}, "bad_headings": bad}


class Change:
    """openspec/changes/<change-id>/ klasörü."""

    def __init__(self, root: Path, change_id: str):
        self.root, self.id = Path(root), change_id
        self.dir = self.root / "openspec" / "changes" / change_id

    def exists(self) -> bool:
        return self.dir.is_dir()

    def intent(self) -> dict:
        return yaml.safe_load((self.dir / "intent.yaml").read_text(encoding="utf-8"))

    def read(self, name: str) -> str | None:
        p = self.dir / name
        return p.read_text(encoding="utf-8") if p.is_file() else None

    def capabilities(self) -> list[str]:
        d = self.dir / "specs"
        return sorted(p.name for p in d.iterdir() if p.is_dir()) if d.is_dir() else []

    def delta(self, capability: str) -> dict:
        return parse_spec_md((self.dir / "specs" / capability / "spec.md").read_text(encoding="utf-8"))

    def scenarios(self) -> dict[str, Scenario]:
        out = {}
        for cap in self.capabilities():
            for scs in self.delta(cap)["sections"].values():
                for s in scs:
                    out[s.id] = s
        return out

    def task_numbers(self) -> list[str]:
        text = self.read("tasks.md") or ""
        return re.findall(r"^- \[[ xX]\] (\d+(?:\.\d+)+)\b", text, re.M)

    def task_repos(self) -> list[str]:
        return re.findall(r"^## (.+?)\s*$", self.read("tasks.md") or "", re.M)

    def tasks_by_repo(self) -> dict[str, list[str]]:
        """tasks.md'nin repo başlıkları -> görev numaraları."""
        out: dict[str, list[str]] = {}
        cur = None
        for ln in (self.read("tasks.md") or "").splitlines():
            if m := re.match(r"^## (.+?)\s*$", ln):
                cur = out.setdefault(m.group(1), [])
            elif cur is not None and (m := re.match(r"^- \[[ xX]\] (\d+(?:\.\d+)+)\b", ln)):
                cur.append(m.group(1))
        return out


def pr_set(change: Change, factory_yaml: dict) -> list[str]:
    """PR set'in repoları merge order'la: tasks.md'nin sırası (provider → consumer), en son hub.
    Hub, tasks.md'de olmasa da PR set'tedir: acceptance test'ler orada durur."""
    hub = factory_yaml["spec_home"]
    return [r for r in dict.fromkeys(change.task_repos()) if r != hub] + [hub]


def is_multi_repo(factory_yaml: dict | None) -> bool:
    return len((factory_yaml or {}).get("repos") or []) > 1


def list_changes(root: Path) -> list[str]:
    d = Path(root) / "openspec" / "changes"
    return sorted(p.name for p in d.iterdir() if p.is_dir() and p.name != "archive") if d.is_dir() else []


def find_change_by_work_item(root: Path, work_item: str) -> Change | None:
    for cid in list_changes(root):
        ch = Change(root, cid)
        try:
            if ch.intent().get("work_item") == work_item:
                return ch
        except Exception:
            continue
    return None


def main_spec_scenarios(root: Path, capability: str | None = None) -> dict[str, str]:
    """openspec/specs/ altındaki senaryo ID'leri -> capability."""
    out = {}
    d = Path(root) / "openspec" / "specs"
    if not d.is_dir():
        return out
    for cap in sorted(p for p in d.iterdir() if p.is_dir()):
        if capability and cap.name != capability:
            continue
        f = cap / "spec.md"
        if f.is_file():
            for sid in SCENARIO_ID_ANY.findall(f.read_text(encoding="utf-8")):
                out[sid] = cap.name
    return out


def all_ids_elsewhere(root: Path, exclude_change: str) -> dict[str, str]:
    """Change'in dışındaki her yerde (specs, diğer change'ler, arşiv) geçen senaryo ID'leri -> yer."""
    out = {sid: f"openspec/specs/{cap}" for sid, cap in main_spec_scenarios(root).items()}
    ch_root = Path(root) / "openspec" / "changes"
    if ch_root.is_dir():
        for f in ch_root.rglob("spec.md"):
            rel = f.relative_to(root).as_posix()
            if rel.startswith(f"openspec/changes/{exclude_change}/"):
                continue
            for sid in SCENARIO_ID_ANY.findall(f.read_text(encoding="utf-8")):
                out.setdefault(sid, rel)
    return out


def openspec_cli() -> list[str] | None:
    exe = shutil.which("openspec")
    if exe:
        return [exe]
    npx = shutil.which("npx")
    if npx:  # pin'li sürüm versions.yaml'dan
        from .policy import Policy
        return [npx, "-y", f"@fission-ai/openspec@{Policy().versions['openspec']}"]
    return None


def openspec_validate(root: Path, change_id: str) -> tuple[bool, str]:
    """`openspec validate <change-id> --strict --json`. CLI yoksa (False, sebep) döner (G6)."""
    cli = openspec_cli()
    if not cli:
        return False, "OpenSpec CLI bulunamadı"
    p = subprocess.run(cli + ["validate", change_id, "--strict", "--json", "--no-interactive"], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = (p.stdout or "") + (p.stderr or "")
    issues = []
    try:
        data = json.loads(p.stdout[p.stdout.index("{"):])
        for item in data.get("items", []):
            for iss in item.get("issues", []):
                issues.append(f"{iss.get('level')}: {iss.get('path', '')}: {iss.get('message', '')}")
    except Exception:
        pass
    if p.returncode != 0:
        return False, "; ".join(issues) or out.strip()[-500:]
    blocking = [i for i in issues if not i.startswith("INFO") or "Archive would refuse" in i]
    return (not blocking), "; ".join(blocking)
