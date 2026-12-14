import base64
import errno
import os

import pytest

from snakemolt import yamlio

pytestmark = pytest.mark.integration

TOP = "results/stats/top_words.tsv"


def jobs(r):
    return sorted({l.split()[1].rstrip(":") for l in (r.stdout + r.stderr).splitlines() if l.startswith("rule ")})


def ran_par(p):
    p.sm("new", "par")
    p.commit()
    p.snakemake("par")
    return p


def nothing_created(p, child="kid"):
    assert not (p.root / f"config/{child}.yaml").exists()
    assert not (p.root / f"config/lineage/{child}.yaml").exists()
    assert not (p.root / f"results/{child}").exists()
    assert sorted(x.name for x in (p.root / "results").glob(".snakemolt-*")) == []
    j = p.root / ".snakemolt/journal"
    assert not j.is_dir() or not any(j.iterdir())


def test_reflink_reuse_reruns_only_what_changed(example, reflinks):
    p = ran_par(example)
    par_top = p.root / "results/par" / TOP
    before = (par_top.read_text(), par_top.stat().st_mtime_ns)
    out = p.sm("derive", "par", "kid", "--reuse-results").stdout
    assert "reusing par's results by reflink" in out
    p.commit()
    kid = p.root / "results/kid"
    assert (kid / TOP).stat().st_mtime_ns == before[1]
    assert os.readlink(kid / "config.yaml") == "../../config/kid.yaml"
    assert len(list((kid / ".runs/inherited").glob("*.yaml"))) == 1
    assert not list((kid / ".runs").glob("*.yaml"))
    reuse = yamlio.load(p.root / "config/lineage/kid.yaml")["derived"]["reuse"]
    assert reuse["method"] == "reflink" and reuse["metadata_records"] >= 5 and reuse["inherited_records"] == 1

    assert "Nothing to be done" in p.snakemake("kid", "-n").stdout
    p.append("config/kid.yaml", "stats:\n  top_n: 2\n")
    p.commit()
    assert jobs(p.snakemake("kid", "-n")) == ["all", "stats_top_words"]
    p.snakemake("kid")
    assert len((kid / TOP).read_text().splitlines()) == 3
    assert (par_top.read_text(), par_top.stat().st_mtime_ns) == before
    assert "Nothing to be done" in p.snakemake("par", "-n").stdout
    assert "last run succeeded" in p.sm("tree").stdout


@pytest.mark.parametrize("flag,method", [("--copy", "copy"), ("--hardlink", "hardlink")])
def test_copy_and_hardlink(example, flag, method):
    p = ran_par(example)
    out = p.sm("derive", "par", "kid", flag).stdout
    assert f"by {method}" in out
    assert ("hard links" in out) == (method == "hardlink")
    same = os.stat(p.root / "results/kid" / TOP).st_ino == os.stat(p.root / "results/par" / TOP).st_ino
    assert same == (method == "hardlink")
    p.commit()
    assert "Nothing to be done" in p.snakemake("kid", "-n").stdout


def test_dry_run_creates_nothing(example):
    p = ran_par(example)
    out = p.sm("derive", "par", "kid", "--reuse-results", "--dry-run").stdout
    assert "Reusing the results of 'par'" in out and "copy     works; needs" in out
    nothing_created(p)


def test_refuses_incomplete_outputs_and_missing_results(example):
    p = ran_par(example)
    marker = p.root / "results/par/.snakemake/incomplete" / base64.urlsafe_b64encode(TOP.encode()).decode()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("")
    r = p.sm("derive", "par", "kid", "--reuse-results", check=False)
    assert r.returncode == 2 and "incomplete outputs" in r.stderr and TOP in r.stderr
    nothing_created(p)
    p.sm("new", "empty")
    p.commit()
    os.remove(p.root / "results/empty/workflow")
    os.remove(p.root / "results/empty/config.yaml")
    os.rmdir(p.root / "results/empty")
    r = p.sm("derive", "empty", "kid", "--reuse-results", check=False)
    assert r.returncode == 2 and "no results to reuse" in r.stderr
    nothing_created(p)


def test_fault_during_transfer_rolls_back(example):
    p = ran_par(example)
    r = p.sm("derive", "par", "kid", "--copy", check=False,
             extra_env={"SNAKEMOLT_FAULT_AT": "reuse-after-first-file"})
    assert r.returncode != 0 and "injected fault" in r.stderr
    nothing_created(p)
    r = p.sm("derive", "par", "kid", "--copy", check=False,
             extra_env={"SNAKEMOLT_FAULT_AT": "reuse-after-first-file", "SNAKEMOLT_FAULT_MODE": "crash"})
    assert r.returncode == 99
    assert list((p.root / "results").glob(".snakemolt-stage-*"))
    p.sm("new", "other")  # any lifecycle command recovers first
    nothing_created(p)


def test_unsupported_reflink_explains_the_options(example, monkeypatch):
    from snakemolt import lifecycle, reuse
    from snakemolt.errors import SnakemoltError
    from snakemolt.project import Project

    p = ran_par(example)

    def no_clone(src, dst):
        raise OSError(errno.EOPNOTSUPP, os.strerror(errno.EOPNOTSUPP), str(src))

    monkeypatch.setattr(reuse, "clone", no_clone)
    with pytest.raises(SnakemoltError) as e:
        lifecycle.derive(Project(p.root), "par", "kid", reuse=reuse.make_reuse("reflink"))
    msg = str(e.value)
    assert "Cannot clone files from results/par" in msg and "Nothing was created" in msg
    assert "--copy" in msg and "--hardlink" in msg and "--dry-run" in msg
    nothing_created(p)
    assert "reflink  does not work here" in reuse.report(Project(p.root), "par")
