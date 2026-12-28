"""pytest eklentisi: yalnızca adı verilen testleri koşar (ci_runner'ın kırmızı koşudan sonraki tekrarı).

FACTORY_ONLY=<dosya>: JUnit'teki `<classname>::<name>` adlarının JSON listesi.
"""
import json
import os
from pathlib import Path

import pytest

ONLY = set(json.loads(Path(os.environ["FACTORY_ONLY"]).read_text(encoding="utf-8")))


def junit_name(item) -> str:
    file, *inner = item.nodeid.split("[")[0].split("::")
    return "::".join([".".join([file.removesuffix(".py").replace("/", "."), *inner[:-1]]), item.name])


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    config.hook.pytest_deselected(items=[i for i in items if junit_name(i) not in ONLY])
    items[:] = [i for i in items if junit_name(i) in ONLY]
