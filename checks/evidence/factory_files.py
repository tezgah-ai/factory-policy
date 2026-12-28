"""pytest eklentisi: yalnızca verilen acceptance dosyalarını toplar (ci_runner, `--own-only`).

FACTORY_FILES=<dosya>: repo köküne göre dosya yollarının JSON listesi. Öteki dosyalar hiç yüklenmez.
"""
import json
import os
from pathlib import Path

FILES = {Path(p).resolve() for p in json.loads(Path(os.environ["FACTORY_FILES"]).read_text(encoding="utf-8"))}


def pytest_ignore_collect(collection_path):
    if collection_path.name.startswith("test_") and collection_path.suffix == ".py" and collection_path.resolve() not in FILES:
        return True
