"""Unit test'ler kimlik modundan bağımsız koşar: varsayılan veri `apps` olsa da burada `bootstrap` okunur.
`apps` modunu sınayan test modu kendisi yazar."""
from functools import cached_property

from checks.common.policy import Policy

_orig = Policy.__dict__["identity"].func


def _identity(self):
    return {**_orig(self), "mode": "bootstrap"}


_cp = cached_property(_identity)
_cp.__set_name__(Policy, "identity")
Policy.identity = _cp


def _projects(self):
    """Unit test'ler kayıtlı projelerin sayısından bağımsızdır; multi-repo testleri kendi projesini yazar."""
    return {"org": "tezgah-ai", "projects": {"factory-drill-fixture": {"hub": "factory-drill-fixture", "ops_issue": None}}}


_pp = cached_property(_projects)
_pp.__set_name__(Policy, "projects")
Policy.projects = _pp
"""Testler Docker'a ve ağa dokunmaz; bunları sınayan test kendi sahtesini kurar. Geçici klasörleri test bitince silinir."""
import shutil
import tempfile

import pytest

from orchestrator import container, dependencies, records

ANCHOR_DUE = records.Records.anchor_due


def no_network(*a, **k):
    raise AssertionError("test gerçek GitHub istemcisi kurdu")


@pytest.fixture(autouse=True)
def scratch(tmp_path_factory, monkeypatch):
    d = tmp_path_factory.mktemp("scratch")
    monkeypatch.setattr(tempfile, "tempdir", str(d))
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(records, "GitHub", no_network)   # kayıt reposuna operator'ın kimliği yazar: testten ulaşılmamalıdır
    monkeypatch.setattr(records.Records, "anchor_due", lambda self, minutes: False)
    monkeypatch.setattr(container, "available", lambda: True)
    monkeypatch.setattr(container, "start", lambda *a: False)   # test, makinenin Docker'ını başlatmaz
    monkeypatch.setattr(dependencies, "npm_advisories", lambda *a: {})
    monkeypatch.setattr(dependencies, "pypi_advisories", lambda *a: [])
