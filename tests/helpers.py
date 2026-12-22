"""Testlerde kullanılan örnek proje ağacı: main (base) ve bir spec PR'ı / work item PR'ı."""
from __future__ import annotations

from pathlib import Path

WI = "WI-01JFG8Q2Z3X4Y5V6W7T8S9R0AB"
CHANGE = "add-greeting"
OPERATOR = {"login": "sahinaksoy", "id": 34480726, "type": "User"}
STRANGER = {"login": "someone", "id": 999, "type": "User"}

FACTORY_YAML = """\
schema: factory/project@1
project: demo
spec_home: demo
repos: [demo]
services:
  api:
    path: services/api
    test:
      tool: pytest
      command: "python -m pytest services/api/tests --continue-on-collection-errors -o junit_family=xunit1 --junitxml=reports/unit-api.xml"
      report: reports/unit-api.xml
acceptance:
  tool: pytest
  command: "python -m pytest acceptance --continue-on-collection-errors -o junit_family=xunit1 --junitxml=reports/acceptance.xml"
  report: reports/acceptance.xml
deploy:
  adapter: deploy/adapter.py
  environments: [preview, test]
budgets: {work_item_usd: 5}
paths: {human: []}
protected_rules: []
quarantine: []
nondeterministic_repeat: 3
"""

NOTES_SPEC = """\
# notes Specification

## Purpose
Kullanıcı kısa metin notları oluşturur ve oluşturduğu notu kimliğiyle geri okur.

## Requirements

### Requirement: Not oluşturma
Sistem notu kaydetmelidir (SHALL).

#### Scenario: AC-notes-001 Not oluşturma
- **WHEN** kullanıcı not oluşturur
- **THEN** not oluşturulur
"""

INTENT = f"""\
schema: factory/intent@1
work_item: {WI}
issue: 1
change_id: {CHANGE}
repos: [demo]
constraints: []
criteria: []
behavior_changes: []
nondeterministic: []
open_questions: []
"""

PROPOSAL = """\
# Selamlama endpoint'i

## Neden

Kullanıcı adıyla karşılanmak istiyor.

## Ne değişiyor

`GET /greeting` eklenir.

## Kullanıcı

API tüketicisi.

## Kapsam dışı

- Çoklu dil desteği.

## Kısıtlar

Yok

## Başarı kriterleri

Yok

## Etki analizi

### Etkilenen repolar ve sıra

- `demo`

### Mevcut durum

- Greeting endpoint'i yok. Kanıt: demo:services/api/src/app/server.py:35

### Değişecekler ve eklenecekler

- `ROUTES` listesine yeni satır.

### Etkilenen mevcut acceptance example'ler

Yok

### Protected rule'lar

Yok

## Davranış değişiklikleri

Yok
"""

DELTA = """\
## Purpose
Kullanıcıyı adıyla karşılayan kısa bir selamlama mesajı üretir; ad verilmezse genel bir selam döner.

## ADDED Requirements

### Requirement: Adla selamlama
Sistem verilen adı içeren bir selamlama döndürmelidir (SHALL).

#### Scenario: AC-greeting-001 Adla selamlama
- **GIVEN** API çalışıyor
- **WHEN** kullanıcı `Ada` adıyla selamlama ister
- **THEN** cevap başarılıdır
- **AND** mesaj `Merhaba, Ada!` olur

#### Scenario: AC-greeting-002 Adsız selamlama
- **WHEN** kullanıcı ad vermeden selamlama ister
- **THEN** mesaj `Merhaba!` olur
"""

TASKS = """\
## demo

- [ ] 1.1 Selamlama fonksiyonunu yaz
- [ ] 1.2 Endpoint'i ROUTES'a ekle
"""

TRACE = """\
schema: factory/trace@1
scenarios:
  AC-greeting-001:
    level: api
    then:
      - {line: 1, kind: positive, test: test_AC_greeting_001, file: acceptance/greeting/test_greeting.py}
      - {line: 2, kind: positive, test: test_AC_greeting_001, file: acceptance/greeting/test_greeting.py}
  AC-greeting-002:
    level: api
    then:
      - {line: 1, kind: positive, test: test_AC_greeting_002, file: acceptance/greeting/test_greeting.py}
"""

ACC_TEST = """\
def test_AC_greeting_001(api, record_property):
    record_property("wi", "AC-greeting-001")
    status, body = api.get("/greeting?name=Ada")
    assert status == 200  # AC-greeting-001/1
    assert body["message"] == "Merhaba, Ada!"  # AC-greeting-001/2


def test_AC_greeting_002(api, record_property):
    record_property("wi", "AC-greeting-002")
    status, body = api.get("/greeting")
    assert body["message"] == "Merhaba!"  # AC-greeting-002/1
"""


def write(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return root


def base_tree(root: Path) -> Path:
    return write(root, {
        "factory.yaml": FACTORY_YAML,
        "openspec/specs/notes/spec.md": NOTES_SPEC,
        "services/api/src/app/server.py": "ROUTES = []\n",
        "pyproject.toml": "[project]\nname = 'demo'\ndependencies = []\n\n[tool.x]\ny = 1\n",
    })


def change_files(**override) -> dict[str, str]:
    d = f"openspec/changes/{CHANGE}"
    files = {f"{d}/intent.yaml": INTENT, f"{d}/proposal.md": PROPOSAL, f"{d}/tasks.md": TASKS,
             f"{d}/specs/greeting/spec.md": DELTA}
    for k, v in override.items():
        files[f"{d}/{k}"] = v
    return files


def spec_pr_tree(root: Path, **override) -> Path:
    base_tree(root)
    return write(root, change_files(**override))


def approved_base(root: Path) -> Path:
    """Spec PR'ı merge olmuş main."""
    return spec_pr_tree(root)


def work_pr_tree(root: Path, extra: dict[str, str] | None = None) -> Path:
    approved_base(root)
    write(root, {"acceptance/greeting/trace.yaml": TRACE, "acceptance/greeting/test_greeting.py": ACC_TEST})
    return write(root, extra or {})
