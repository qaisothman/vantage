"""The review gate: a ship that changes order / stop code needs an independent review record first."""
from pathlib import Path

import pytest

from ibkr_bridge import reviewgate as rg


def repo(tmp_path, **files):
    pkg = tmp_path / "ibkr_bridge"
    pkg.mkdir()
    for name in ("broker.py", "stopmove.py", "crash.py"):
        (pkg / name).write_text(files.get(name, f"# {name}\n"))
    (pkg / "pulse.py").write_text("# not a money file\n")
    return tmp_path


def test_without_a_record_every_money_file_needs_a_review(tmp_path):
    r = repo(tmp_path)
    assert rg.changed(r) == ["broker.py", "crash.py", "stopmove.py"]         # only files that exist
    assert rg.main(["check"]) in (0, 1)                                       # the real repo: never crashes


def test_a_reviewed_file_passes_until_it_changes_again(tmp_path):
    r = repo(tmp_path)
    rg.record(r, "fresh-context review", "read all three", only=["broker.py", "stopmove.py", "crash.py"])
    assert rg.changed(r) == []
    (r / "ibkr_bridge" / "stopmove.py").write_text("# stopmove.py\nx = 1\n")
    assert rg.changed(r) == ["stopmove.py"]
    (r / "ibkr_bridge" / "pulse.py").write_text("# changed, but it places no orders\n")
    assert rg.changed(r) == ["stopmove.py"]


def test_a_review_of_some_files_does_not_clear_the_others(tmp_path):
    r = repo(tmp_path)
    rg.record(r, "baseline", "first record", only=[], baseline=True)
    assert rg.changed(r) == [] and rg.unreviewed(r) == ["broker.py", "crash.py", "stopmove.py"]
    (r / "ibkr_bridge" / "broker.py").write_text("# broker.py v2\n")
    (r / "ibkr_bridge" / "crash.py").write_text("# crash.py v2\n")
    out = rg.record(r, "fresh-context review", "read crash.py only", only=["crash.py"])
    assert rg.changed(r, out) == ["broker.py"]                                # changed, not read -> still blocks
    assert rg.unreviewed(r) == ["broker.py", "stopmove.py"]
    assert out["files"]["crash.py"]["reviewed"] and len(out["history"]) == 2


def test_only_money_files_can_be_recorded(tmp_path):
    with pytest.raises(ValueError, match="not money files"):
        rg.record(repo(tmp_path), "x", "y", only=["pulse.py"])


def test_every_listed_money_file_exists():
    pkg = Path(rg.__file__).resolve().parent
    assert [f for f in rg.MONEY_FILES if not (pkg / f).exists()] == []        # a typo would silently never block


def test_the_first_install_is_the_baseline_and_is_never_renewed(tmp_path, monkeypatch):
    r = repo(tmp_path)
    monkeypatch.setattr(rg, "__file__", str(r / "ibkr_bridge" / "reviewgate.py"))
    assert rg.main(["check"]) == 1
    assert rg.main(["baseline"]) == 0 and rg.main(["check"]) == 0
    (r / "ibkr_bridge" / "broker.py").write_text("# changed\n")
    assert rg.main(["baseline"]) == 0 and rg.main(["check"]) == 1         # a second install doesn't clear a change
