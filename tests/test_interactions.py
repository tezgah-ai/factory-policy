"""Yan yana süren işlerin birbirine düştüğü notlar: biri bitince öteki merge'den önce ona göre gözden geçirilir."""
from __future__ import annotations

import pytest

from orchestrator import interactions, sessions
from orchestrator.sessions import SessionResult
from tests.test_multi_repo import API, CH, HUB, WEB, drive, fetch_once, world  # noqa: F401  (fixture'lar)
from tests.helpers import write
from tests.test_resume import SHA, FlowGH, start

BODY = """Özet #97.

## Süren işlerle etkileşim

- #97: o iş önce biterse metinler
  Türkçe olmalı.
- **#5** bitmiş iş
- #98 (koyu tema): yeni sayfa da uymalı

## Agent'ın kararları

- #99: karar
"""


def test_only_running_jobs_in_the_section_are_kept():
    assert interactions.parse(BODY, {"97", "98", "99"}) == {"97": "o iş önce biterse metinler Türkçe olmalı.", "98": "koyu tema): yeni sayfa da uymalı"}
    assert interactions.parse("bölüm yok, #97", {"97"}) == {}


def other(o, wi, mine: dict, state="deployed_test", step="done"):
    w = o.store.create(wi.project, wi.repo, 50, "sha")
    w.data.update(change_id="add-dark", interactions=mine, title="Koyu tema")
    o.store.transition(w, state, step)
    return w


@pytest.mark.parametrize("side", ["mine", "theirs"])
def test_finished_job_is_checked_before_merge_and_fitting_spec_continues_without_approval(world, monkeypatch, side):  # noqa: F811
    o, gh, wi, seen = world
    wi.data.update(spec_head="s" * 40)
    if side == "mine":
        wi.data["interactions"] = {"50": "koyu temaya uymalı"}
    o.store.save(wi)
    wi = drive(o, wi, {"verify"})
    w = other(o, wi, {"1": "sürüm yazısı da koyu temaya uymalı"} if side == "theirs" else {}, "merged_test", "")
    o.advance(wi)
    wi = o.store.get(wi.id)
    assert (wi.state, wi.step) == ("verify", "") and not wi.data.get("amend")      # öteki iş arşivlenene kadar beklenir
    o.store.transition(w, "deployed_test", "done")
    o.advance(wi)
    wi = o.store.get(wi.id)
    assert wi.state == "intent" and "koyu temaya uymalı" in wi.data["amend"]["why"]
    asked = []
    monkeypatch.setattr(o, "session", lambda wi, role, task, inputs, **k: asked.append((role, task)) or SessionResult(role, True, {"type": "done"}))
    o.s_intent(wi, {"title": "Sürüm", "body": ""})
    assert asked[0][0] == "intent-agent" and "#50 `add-dark`" in asked[0][1]
    assert (wi.state, wi.data["spec_pr"], wi.data["notes_seen"]) == ("verify", 99, ["50"]) and "amend" not in wi.data
    monkeypatch.undo()
    assert not o.notes_due(wi)      # aynı iş ikinci kez sorulmaz


@pytest.mark.parametrize("other_at", [("merged_test", ""), ("deployed_test", "done")])
def test_job_whose_turn_it_is_takes_main_before_the_archive_and_the_review(world, monkeypatch, other_at):  # noqa: F811
    """conduit-hub#643: merge'den sonra arşiv ve gözden geçirme beklenirken hiçbir ci koşmadı."""
    o, gh, wi, seen = world
    wi.data.update(spec_head="s" * 40, interactions={"50": "uymalı"})
    o.store.save(wi)
    wi = drive(o, wi, {"verify"})
    w = other(o, wi, {}, *other_at)
    behind, took, waits = {"r": ["src/a.py"]}, [], [True]
    monkeypatch.setattr(o, "behind", lambda wi, repos=None: behind)
    monkeypatch.setattr(o, "yields", lambda wi: waits[0])
    monkeypatch.setattr(o, "refresh", lambda wi, polite=False: took.append(wi.step) or o.store.transition(wi, "build", "ci", "main") or True)
    assert not o.main_before_notes(wi) and not took          # sırası gelmedi: eskisi gibi bekler ya da gözden geçirilir
    waits[0] = False
    o.advance(wi)
    wi = o.store.get(wi.id)
    assert (wi.state, wi.step, len(took)) == ("build", "ci", 1) and "amend" not in wi.data
    behind.clear()                                            # ci bitti, main alınmış: merge'den önce spec yine gözden geçirilir
    o.store.transition(w, "deployed_test", "done")
    o.store.transition(wi, "verify", "", "ci yeşil")
    o.advance(wi)
    wi = o.store.get(wi.id)
    assert wi.state == "intent" and wi.data["amend"]["from"] == "verify" and len(took) == 1


def test_changed_spec_goes_to_a_new_approval(world, monkeypatch):  # noqa: F811
    o, gh, wi, seen = world
    wi.data.update(spec_head="s" * 40, interactions={"50": "uymalı"})
    o.store.save(wi)
    wi = drive(o, wi, {"verify"})
    other(o, wi, {})
    o.advance(wi)
    wi = o.store.get(wi.id)
    body = "Koyu tema eklendi\n\n## Süren işlerle etkileşim\n\nYok\n"
    monkeypatch.setattr(o, "session", lambda wi, role, *a, **k: SessionResult(role, True, {"type": "done"}, changed=[f"openspec/changes/{CH}/tasks.md"], pr_body=body))
    monkeypatch.setattr(o, "free_numbers", lambda *a: None)
    monkeypatch.setattr(o, "tidy_proposal", lambda *a: None)
    monkeypatch.setattr("orchestrator.sessions.push", lambda *a, **k: "n" * 40)
    monkeypatch.setattr(o, "queued", lambda *a: False)
    monkeypatch.setattr(o, "dispatch_gate", lambda *a: None)
    o.s_intent(wi, {"title": "Sürüm", "body": ""})
    assert (wi.state, wi.step, wi.data["spec_head"]) == ("intent", "lint", "n" * 40) and wi.data["spec_pr"] != 99
    assert wi.data["amend"]["from"] == "verify" and wi.data["notes_seen"] == ["50"] and wi.data["interactions"] == {}


def test_specs_written_at_the_same_time_are_checked_once(world):  # noqa: F811
    """conduit-hub#187 ile #189: aynı anda açıldılar, iki agent da ötekinin spec'ini göremedi."""
    o, gh, wi, seen = world
    w = other(o, wi, {})
    wi.data["active"], w.data["active"] = ["50"], ["1"]
    o.store.save(w)
    assert [(x.issue, n) for x, n in interactions.due(o, wi)] == [(50, interactions.UNSEEN)]
    w.data["specs_read"] = ["1"]        # biri ötekini okumuş ve not düşmemiş: etkileşim yok
    o.store.save(w)
    assert not interactions.due(o, wi)
    w.data.update(specs_read=[], active=[])
    o.store.save(w)
    wi.data["active"] = []               # yan yana sürmemişler
    assert not interactions.due(o, wi)


def test_limit_and_unrelated_jobs_do_not_stop_the_merge(world):  # noqa: F811
    o, gh, wi, seen = world
    w = other(o, wi, {})
    wi.data["active"], w.data["active"] = [], []
    o.store.save(w)
    assert not o.notes_due(wi)
    wi.data.update(interactions={"50": "x"}, note_rounds=o.policy.limits["rounds"]["interactions"])
    assert not o.notes_due(wi) and wi.data["notes_seen"] == ["50"]


def test_spec_waiting_for_approval_is_rewritten_first(tmp_path):
    o = start(tmp_path, FlowGH(), interactions={"50": "uymalı"})
    wi = o.store.all()[0]
    other(o, wi, {})
    o.s_spec(wi, {})
    assert (wi.state, wi.step) == ("intent", "") and wi.data["spec_head"] == SHA
    o.notes_fit(wi, interactions.due(o, wi))
    assert (wi.state, wi.step) == ("spec", "")            # henüz onaylanmamıştı: aynı commit onay bekler
    wi.data.update(approved_sha=SHA, notes_seen=[])
    o.notes_fit(wi, interactions.due(o, wi))
    assert (wi.state, wi.step) == ("spec", "queued")      # onay aynı commit için geçerli


def test_red_ci_checks_the_spec_before_the_coder(world, monkeypatch):  # noqa: F811
    """Biten iş spec'i eskitmiş olabilir: kırmızı CI'da önce spec'e bakılır; uyuyorsa coder değil, güncel main ile CI koşar (conduit-hub#245)."""
    o, gh, wi, seen = world
    wi.data.update(spec_head="s" * 40, interactions={"50": "menüye uymalı"})
    o.store.save(wi)
    wi = drive(o, wi, {"build"})
    while wi.step != "ci":
        o.advance(wi)
        wi = o.store.get(wi.id)
    other(o, wi, {})
    monkeypatch.setattr(o, "results", lambda *a: {HUB: ({"conclusion": "failure"}, "yok")})
    monkeypatch.setattr(o, "digest", lambda *a: "test_menu düştü")
    coders = len([x for x in seen if x[0] == "coder"])
    o.s_build(wi, {})
    assert wi.state == "intent" and "menüye uymalı" in wi.data["amend"]["why"]
    monkeypatch.setattr(o, "session", lambda wi, role, *a, **k: SessionResult(role, True, {"type": "done"}))
    o.s_intent(wi, {"title": "Sürüm", "body": ""})
    assert (wi.state, wi.step, wi.data["hub_ahead"], wi.data["notes_seen"]) == ("build", "ci", True, ["50"])
    assert len([x for x in seen if x[0] == "coder"]) == coders
    # araya giren adım düşen testleri unutturmaz: sıradaki coder turu onları görür (conduit-hub#246: üç hata 40 dakika kimseye ulaşmadı)
    for name in ("results", "digest", "session"):
        monkeypatch.delattr(o, name)
    real, prompts = sessions.run_agent, []
    monkeypatch.setattr(sessions, "run_agent", lambda ws, prompt, *a: prompts.append(prompt) or real(ws, prompt, *a))
    wi.data.update(coder_first="spec değişti", hub_ahead=False)
    o.store.save(wi)
    for _ in range(6):
        if prompts:
            break
        o.advance(o.store.get(wi.id))
    assert prompts[0].startswith("# Rol: coder") and "Son koşuda düşen testler" in prompts[0] and "test_menu düştü" in prompts[0]
    assert "last_red" not in drive(o, o.store.get(wi.id), {"verify"}).data


def test_pr_sections_are_taken_out_of_the_proposal(world, tmp_path):  # noqa: F811
    """conduit-hub#459: PR açıklamasının iki bölümü proposal.md'ye de yazıldı, spec yalnızca bu yüzden bir tur geri döndü."""
    from types import SimpleNamespace as NS
    o = world[0]
    wi = o.store.all()[0]
    wi.data["change_id"] = "x"
    f = write(tmp_path / "ws", {"repo/openspec/changes/x/proposal.md": "## Neden\n\na\n\n## Davranış değişiklikleri\n\nYok\n\n## Kapsanan bulgular\n\n- `#1/1`\n\n## Agent'ın kararları\n\n- k\n"}) / "repo/openspec/changes/x/proposal.md"
    o.tidy_proposal(wi, NS(workspace=tmp_path / "ws", pr_body="## Kapsanan bulgular\n\n- `#1/1`\n"))
    assert f.read_text(encoding="utf-8") == "## Neden\n\na\n\n## Davranış değişiklikleri\n\nYok\n\n## Agent'ın kararları\n\n- k\n"   # PR açıklamasında olmayan bölüm silinmez
    o.tidy_proposal(wi, NS(workspace=tmp_path / "ws", pr_body="**Agent'ın kararları:** k\n"))
    assert f.read_text(encoding="utf-8").endswith("Yok\n")
