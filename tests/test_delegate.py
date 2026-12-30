"""Bir insanın adına çalışan aracın kimliği (roles/humans.yaml, `delegates`)."""
from __future__ import annotations

import copy

import pytest

from checks.common.identity import Identity
from checks.common.policy import Policy
from checks.gate_policy import point1_approval
from orchestrator import chain
from tests import helpers as H
from tools.as_claude import environment

BOT = {"login": "tezgah-claude[bot]", "id": 990011, "type": "Bot"}


def policy(decides=True, roles=("product", "technical"), **more) -> Policy:
    p = Policy()
    humans = copy.deepcopy(p.humans)
    humans["delegates"] = [{"login": BOT["login"], "id": BOT["id"], "for": H.OPERATOR["login"], "roles": list(roles), "decides": decides} | more]
    p.__dict__["humans"] = humans
    return p


class D:
    head_sha = "h" * 40

    def __init__(self, user, sha="h" * 40):
        self.reviews = [{"user": user, "state": "APPROVED", "commit_id": sha, "body": ""}]


def test_delegate_approval_counts_only_when_it_may_decide():
    p = policy()
    assert p.validate_humans() == []
    assert point1_approval(D(BOT), p, Identity(p))[0]
    assert not point1_approval(D(BOT, "eski"), p, Identity(p))[0]
    off = policy(decides=False)
    assert not point1_approval(D(BOT), off, Identity(off))[0] and off.human_roles(user_id=BOT["id"])   # yorum ve issue yazabilir, onaylayamaz
    assert not point1_approval(D(BOT | {"id": 5}), p, Identity(p))[0]   # aynı adlı başka hesap


def test_delegate_cannot_open_a_human_pr_or_own_a_path():
    p = policy()
    who = Identity(p).resolve(BOT)
    assert who.kind != "human" and p.role(who.name)["path_class"] is None


@pytest.mark.parametrize("bad", [{"for": "baskasi"}, {"id": H.OPERATOR["id"]}, {"login": "insan"}, {"yetki": 1}])
def test_delegate_needs_a_deciding_human(bad):
    assert policy(**bad).validate_humans()


def test_chain_separates_the_delegate_from_the_human():
    row = {"seq": 1, "event": "point1.approved", "actor": "delegate:" + BOT["login"], "detail": {"sha": "abc", "pr": 3, "for": "sahinaksoy"}}
    assert chain.basis([row], "spec", "o/r", "abc", "o/r") == {"approval": 1}
    assert chain.basis([row | {"actor": "bot:x[bot]"}], "spec", "o/r", "abc", "o/r") == {}


def test_token_replaces_the_operators_login():
    env = environment("t", {"GH_TOKEN": "operator", "PATH": "p"})
    assert env["GH_TOKEN"] == env["GITHUB_TOKEN"] == "t" and env["PATH"] == "p" and env["GIT_CONFIG_VALUE_0"] == ""
