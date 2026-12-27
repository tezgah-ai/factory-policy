"""pytest eklentisi: acceptance test'lerin yalnızca bir parçasını koşar (ci_runner, `acceptance.parallel`).

FACTORY_SHARD=<k>/<n>: toplanan testlerin k'ıncı parçası seçilir; seçim sıraya bakar, yani her koşuda aynıdır.
JUnit raporu `<rapor>.p<k>.xml` adına yazılır; parçaları ci_runner birleştirir.
"""
import os

import pytest

K, N = (int(x) for x in os.environ["FACTORY_SHARD"].split("/"))


@pytest.hookimpl(tryfirst=True)   # junitxml eklentisi rapor yolunu kendi pytest_configure'ında okur
def pytest_configure(config):
    if path := getattr(config.option, "xmlpath", None):
        config.option.xmlpath = f"{path}.p{K}.xml"


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    mine = items[K - 1::N]
    config.hook.pytest_deselected(items=[i for n, i in enumerate(items) if n % N != K - 1])
    items[:] = mine
