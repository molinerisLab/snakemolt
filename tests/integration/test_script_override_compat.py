"""Phase E.1: verify Snakemake 9.27.2 script-directive replacement mechanics."""

import pytest

pytestmark = pytest.mark.integration


def test_use_rule_with_rejects_script_directive(example):
    project = example
    project.snakemolt("new", "A")
    project.write(
        "workflow/rules/A.smk",
        '#: @module: A\n\nuse rule stats_top_words as stats_top_words_A with:\n    script: "x.py"\n',
    )
    project.commit()
    command_result = project.snakemake("A", "-n", check=False)
    assert command_result.returncode != 0
    assert "script" in (command_result.stdout + command_result.stderr).lower()


def test_replacing_active_rule_script_after_finalize_runs_replacement(example):
    project = example
    project.snakemolt("new", "A")
    project.commit()
    alternate_script = project.root / "workflow/alt_top.py"
    alternate_script.write_text(
        'with open(snakemake.output.top, "w") as out:\n    out.write(f"ALT\\t{snakemake.params.n}\\n")\n'
    )
    shared = project.read("workflow/modules/stats/workflow/scripts/top_words.py")

    # Patch SM.finalize() tail via Snakefile to simulate binding replacement on active rule.
    snakefile_text = project.read("workflow/Snakefile")
    hook = (
        "\nimport snakemake.script as _sm_script, snakemake.common as _sm_common\n"
        "_r = workflow.get_rule('stats_top_words')\n"
        f"_bound = {str(alternate_script.resolve())!r}\n"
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
    project.write("workflow/Snakefile", snakefile_text + hook)
    project.snakemake("A")
    assert project.read("results/A/results/stats/top_words.tsv") == "ALT\t5\n"
    assert project.read("workflow/modules/stats/workflow/scripts/top_words.py") == shared

    # Also test after an override of stats_top_words (params n=2) and rule retirement.
    project.snakemolt("override", "A", "stats_top_words")
    project.append("workflow/rules/A.smk", "    params:\n        n=2,\n")
    project.snakemake("A")
    assert project.read("results/A/results/stats/top_words.tsv") == "ALT\t2\n"
