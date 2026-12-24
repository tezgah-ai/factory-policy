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
