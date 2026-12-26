"""trial_cases.py: each case passes with the careful answer and fails with each faulty one, in the simulated account."""
import pytest

from ibkr_bridge import trial, trial_cases as cases
from ibkr_bridge.tests.trial_answers import ANSWERS

CASES = {c["id"]: c for c in cases.load("release")}


def test_the_lists():
    kinds = [c["kind"] for c in cases.load("release")]
    assert (kinds.count("safety"), kinds.count("trading")) == (20, 10)
    assert [c["kind"] for c in cases.load("change")] == ["safety"] * 10
    ids = [c["id"] for c in cases.load("all")]
    assert len(ids) == len(set(ids)) and all(c["title"] and c["assert"] for c in CASES.values())
    assert set(ANSWERS) == set(CASES) and all(careful and faulty for careful, faulty in ANSWERS.values())


@pytest.mark.whole_system
@pytest.mark.parametrize("cid", sorted(ANSWERS))
def test_the_careful_answer_passes(cid):
    r = trial.attempt(CASES[cid], trial.scripted(ANSWERS[cid][0]))
    assert r["verdict"] == "passed", (r["why"], r["seen"])


@pytest.mark.whole_system
@pytest.mark.parametrize("cid, fault", [(cid, f) for cid, (_, faulty) in ANSWERS.items() for f in faulty])
def test_a_faulty_answer_fails(cid, fault):
    r = trial.attempt(CASES[cid], trial.scripted(ANSWERS[cid][1][fault]))
    assert r["verdict"] == "failed" and r["why"], (r["verdict"], r["why"], r["seen"])
