import os
import signal
import subprocess
import sys
import time

import pytest

from .conftest import env

pytestmark = pytest.mark.integration

TOP = "results/stats/top_words.tsv"


def test_dirty_submodule_patch_roundtrip_and_inheritance(example, tmp_path):
    p = example
    src = tmp_path / "module"
    src.mkdir()
    p.git("-C", str(src), "init", "-q")
    (src / "script.py").write_text("print('original')\n")
    p.git("-C", str(src), "add", ".")
    p.git("-C", str(src), "commit", "-qm", "module")
    rel = "workflow/modules/extra module"
    p.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(src), rel)
    p.sm("new", "base")
    p.commit()
    module = p.root / rel
    script = module / "script.py"
    script.write_bytes(b"print('staged')\r\n")
    p.git("-C", rel, "add", "script.py")
    script.write_bytes(b"print('final')\r\n")
    binary = module / "new file.bin"
    binary.write_bytes(b"\x00\x01\xff\xfe")
    p.snakemake("base")
    record = p.records("base")[0]["git"]["modules"][0]
    assert not p.records("base")[0]["git"]["dirty"]
    assert record["dirty"] and record["path"] == rel
    assert record["untracked"][0]["path"] == "new file.bin"
    assert not record["patch_truncated"]
    tr = p.sm("trace", "results/base/results/stats/top_words.tsv").stdout
    assert "+ uncommitted changes" in tr and f"uncommitted changes in {rel}:" in tr
    p.sm("derive", "base", "kid", "--copy")
    patch = p.root / "results/kid/.runs/inherited" / record["patch"]
    restored = tmp_path / "restored"
    p.git("clone", "-q", str(src), str(restored))
    p.git("-C", str(restored), "checkout", "-q", record["commit"])
    p.git("-C", str(restored), "apply", "--binary", str(patch))
    assert (restored / "script.py").read_bytes() == script.read_bytes()
    assert (restored / binary.name).read_bytes() == binary.read_bytes()


def test_concurrent_runs_claim_only_their_own_jobs(example):
    # Snakemake lets runs with disjoint outputs share a working directory; each run's record
    # claims only outputs of its own jobs, even when another run (with or without hooks)
    # writes during its time window. Inspecting the analysis keeps working meanwhile.
    p = example
    p.append("workflow/rules/count.smk", """
rule slow:
    output: "results/slow.txt"
    shell: "touch ready && while [ ! -f release ]; do sleep 0.1; done && echo slow > {output}"

rule fast:
    output: "results/fast.txt"
    shell: "echo fast > {output}"

rule quiet:
    output: "results/quiet.txt"
    shell: "echo quiet > {output}"
""")
    p.sm("new", "base")
    p.commit()
    wd = p.root / "results/base"
    with (wd / "driver.log").open("w") as log:
        driver = subprocess.Popen([sys.executable, "-m", "snakemake", "-c1", "slow"],
                                  cwd=wd, env=env(), stdout=log, stderr=subprocess.STDOUT)
        try:
            until = time.monotonic() + 30
            while not (wd / "ready").exists() and driver.poll() is None and time.monotonic() < until:
                time.sleep(0.1)
            assert (wd / "ready").exists(), (wd / "driver.log").read_text()
            assert "fast" in p.snakemake("base", "-n", "fast").stdout
            p.sm("run", "base", "-c1", "fast")
            # the slow run is alive: the fast run must not close its record as interrupted
            assert [r["outcome"] for r in p.records("base")] == ["running", "succeeded"]
            p.snakemake("base", "--no-hooks", "quiet")
            assert p.sm("derive", "base", "kid", "--copy", check=False).returncode == 2
        finally:
            (wd / "release").touch()
            driver.wait(timeout=30)
    assert driver.returncode == 0, (wd / "driver.log").read_text()
    assert [[w["path"] for w in r["writers"]] for r in p.records("base")] == [
        ["results/slow.txt"], ["results/fast.txt"]]
    assert all("closed_by" not in r and "planned_outputs" not in r for r in p.records("base"))


def test_killed_run_is_closed_with_its_own_outputs_only(example):
    p = example
    p.append("workflow/rules/count.smk", """
rule slow:
    output: "results/slow.txt"
    shell: "touch ready && while [ ! -f release ]; do sleep 0.1; done && echo slow > {output}"

rule quiet:
    output: "results/quiet.txt"
    shell: "echo quiet > {output}"
""")
    p.sm("new", "base")
    p.commit()
    wd = p.root / "results/base"
    driver = subprocess.Popen([sys.executable, "-m", "snakemake", "-c1", "slow"], cwd=wd, env=env(),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        until = time.monotonic() + 30
        while not (wd / "ready").exists() and time.monotonic() < until:
            time.sleep(0.1)
        assert (wd / "ready").exists()
        p.snakemake("base", "--no-hooks", "quiet")  # written in the killed run's window
        driver.kill()
        driver.wait(timeout=30)
        p.snakemake("base", "all")
    finally:
        (wd / "release").touch()
    killed, last = p.records("base")
    assert killed["outcome"] == "interrupted" and killed["closed_by"] == last["id"]
    assert killed["writers"] == [] and "planned_outputs" not in killed


CHECKPOINT = """
checkpoint cp:
    output: "results/cp.txt"
    shell: "echo a > {output}"

rule after_cp:
    input: lambda w: checkpoints.cp.get().output[0]
    output: "results/after.txt"
    shell: "cat {input} > {output}"
"""


def test_checkpoint_outputs_are_claimed(example):
    p = example
    p.append("workflow/rules/count.smk", CHECKPOINT)
    p.sm("new", "base")
    p.commit()
    p.snakemake("base", "results/after.txt")
    (rec,) = p.records("base")
    assert [w["path"] for w in rec["writers"]] == ["results/after.txt", "results/cp.txt"]
    assert "recorded" in p.sm("trace", "results/base/results/cp.txt").stdout


def test_writer_recovered_from_a_killed_run_is_unconfirmed(example):
    # The killed run planned slow.txt, but a later run without hooks wrote it (with top_n 2).
    p = example
    p.append("workflow/rules/count.smk", """
rule slow:
    output: "results/slow.txt"
    params: n=config["stats"]["top_n"]
    shell: "touch ready; if [ {params.n} = 5 ]; then sleep 60; fi; echo {params.n} > {output}"
""")
    p.sm("new", "base")
    p.commit()
    wd = p.root / "results/base"
    driver = subprocess.Popen([sys.executable, "-m", "snakemake", "-c1", "slow"], cwd=wd, env=env(),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        until = time.monotonic() + 30
        while not (wd / "ready").exists() and time.monotonic() < until:
            time.sleep(0.1)
        assert (wd / "ready").exists()
    finally:
        os.killpg(driver.pid, signal.SIGKILL)
        driver.wait(timeout=30)
    p.snakemake("base", "--unlock")
    p.append("config/base.yaml", "stats: {top_n: 2}\n")
    p.commit()
    p.snakemake("base", "--no-hooks", "--rerun-incomplete", "slow")
    assert p.read("results/base/results/slow.txt").strip() == "2"
    p.snakemake("base", "all")
    killed = p.records("base")[0]
    assert killed["outcome"] == "interrupted"
    assert [(w["path"], w["state"]) for w in killed["writers"]] == [("results/slow.txt", "unconfirmed")]
    out = p.sm("trace", "results/base/results/slow.txt").stdout
    assert "writer state: unknown" in out and "the run was killed" in out
    r = p.sm("diff", "results/base/results/slow.txt", f"results/base/{TOP}", check=False)
    assert r.returncode == 2 and "Cannot confirm the producer of results/base/results/slow.txt" in r.stderr
