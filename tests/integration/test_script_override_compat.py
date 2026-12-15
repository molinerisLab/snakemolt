"""Phase E.1: verify Snakemake 9.27.2 script-directive replacement mechanics."""

import pytest

pytestmark = pytest.mark.integration


def test_use_rule_with_rejects_script_directive(example):
    p = example
    p.sm("new", "A")
    p.write(
        "workflow/rules/A.smk",
        '#: @module: A\n\nuse rule stats_top_words as stats_top_words_A with:\n    script: "x.py"\n',
    )
    p.commit()
    r = p.snakemake("A", "-n", check=False)
    assert r.returncode != 0
    assert "script" in (r.stdout + r.stderr).lower()


def test_replacing_active_rule_script_after_finalize_runs_replacement(example):
    p = example
    p.sm("new", "A")
    p.commit()
    alt = p.root / "workflow/alt_top.py"
    alt.write_text(
        'with open(snakemake.output.top, "w") as out:\n'
        '    out.write(f"ALT\\t{snakemake.params.n}\\n")\n'
    )
    shared = p.read("workflow/modules/stats/workflow/scripts/top_words.py")

    # Patch SM.finalize() tail via Snakefile to simulate binding replacement on active rule.
    sf = p.read("workflow/Snakefile")
    hook = (
        "\nimport snakemake.script as _sm_script, snakemake.common as _sm_common\n"
        "_r = workflow.get_rule('stats_top_words')\n"
        f"_bound = {str(alt.resolve())!r}\n"
        "_orig_basedir = _r.basedir\n"
        "_cfg = (_r.module_globals or {}).get('config', config)\n"
        "def _run(input, output, params, wildcards, threads, resources, log, rule,\n"
        "         conda_env, container_img, singularity_args, use_singularity, env_modules,\n"
        "         bench_record, jobid, is_shell, bench_iteration, cleanup_scripts,\n"
        "         shadow_dir, edit_notebook, conda_base_path, basedir, sourcecache_path,\n"
        "         runtime_sourcecache_path, runtime_paths, **kw):\n"
        "    _sm_script.script(_bound, basedir, input, output, params, wildcards, threads,\n"
        "        resources, log, _cfg, rule, conda_env, conda_base_path, container_img,\n"
        "        singularity_args, env_modules, bench_record, jobid, bench_iteration,\n"
        "        cleanup_scripts, shadow_dir, sourcecache_path, runtime_sourcecache_path,\n"
        "        runtime_paths)\n"
        "_r.script = _bound\n"
        "_r.ruleinfo.script = _bound\n"
        "_r.run_func = _run\n"
        "_r.ruleinfo.func = _run\n"
        "assert _r.basedir == _orig_basedir\n"
    )
    p.write("workflow/Snakefile", sf + hook)
    p.snakemake("A")
    assert p.read("results/A/results/stats/top_words.tsv") == "ALT\t5\n"
    assert p.read("workflow/modules/stats/workflow/scripts/top_words.py") == shared

    # Also test after an override of stats_top_words (params n=2) and rule retirement.
    p.sm("override", "A", "stats_top_words")
    p.append("workflow/rules/A.smk", "    params:\n        n=2,\n")
    p.snakemake("A")
    assert p.read("results/A/results/stats/top_words.tsv") == "ALT\t2\n"
