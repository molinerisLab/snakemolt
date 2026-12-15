"""Unit tests for private managed script resolution, validation and dependency checks."""

import hashlib
import os

import pytest

from snakemolt.errors import SnakemoltError
from snakemolt.overrides import plan as override_plan
from snakemolt.resolve import resolve


def test_project_script_paths(make_project):
    p = make_project()
    assert p.analysis_scripts_dir == p.root / "workflow" / "analysis_scripts"
    assert p.scripts_dir("C") == p.root / "workflow" / "analysis_scripts" / "C"
    assert p.scripts_manifest("C") == p.root / "workflow" / "analysis_scripts" / "C" / "manifest.yaml"


def test_resolve_static_shared_script_and_rejects_dynamic_or_remote(make_project):
    from snakemolt import scripts

    p = make_project({
        "workflow/Snakefile": (
            'module stats:\n'
            '    snakefile: SM.path("modules/stats/workflow/Snakefile")\n'
            '    config: config\n'
            'use rule * from stats as stats_*\n'
            'include: SM.path("rules/local.smk")\n'
        ),
        "workflow/modules/stats/workflow/Snakefile": (
            'rule top_words:\n'
            '    output: "o.tsv"\n'
            '    script: "scripts/top.py"\n'
        ),
        "workflow/modules/stats/workflow/scripts/top.py": "print('ok')\n",
        "workflow/rules/local.smk": (
            'rule sh_rule:\n'
            '    output: "a"\n'
            '    shell: "true"\n'
            'rule dyn_rule:\n'
            '    output: "{x}.txt"\n'
            '    script: "scripts/{wildcards.x}.py"\n'
            'rule expr_rule:\n'
            '    output: "b"\n'
            '    script: config["s"]\n'
            'rule smpath_rule:\n'
            '    output: "c"\n'
            '    script: SM.path("scripts/shared.py")\n'
            'rule remote_rule:\n'
            '    output: "d"\n'
            '    script: "https://example.invalid/s.py"\n'
        ),
        "workflow/scripts/shared.py": "x = 1\n",
    })
    assert scripts.resolve_shared_script(p, "stats_top_words") == (
        p.root / "workflow/modules/stats/workflow/scripts/top.py"
    )
    assert scripts.resolve_shared_script(p, "smpath_rule") == p.root / "workflow/scripts/shared.py"
    with pytest.raises(SnakemoltError, match="shell"):
        scripts.resolve_shared_script(p, "sh_rule")
    with pytest.raises(SnakemoltError, match="dynamic|wildcard|template"):
        scripts.resolve_shared_script(p, "dyn_rule")
    with pytest.raises(SnakemoltError, match="literal|dynamic|static"):
        scripts.resolve_shared_script(p, "expr_rule")
    with pytest.raises(SnakemoltError, match="remote"):
        scripts.resolve_shared_script(p, "remote_rule")
    with pytest.raises(SnakemoltError, match=r"(?i)no rule|not found|unknown"):
        scripts.resolve_shared_script(p, "missing_rule")


def test_shared_rules_catalog_keeps_multiple_aliases_of_same_module_dir(make_project):
    from snakemolt import scripts

    p = make_project({
        "workflow/Snakefile": (
            'module stats_a:\n'
            '    snakefile: SM.path("modules/stats/workflow/Snakefile")\n'
            '    config: config\n'
            'module stats_b:\n'
            '    snakefile: SM.path("modules/stats/workflow/Snakefile")\n'
            '    config: config\n'
            'use rule * from stats_a as a_*\n'
            'use rule * from stats_b as b_*\n'
        ),
        "workflow/modules/stats/workflow/Snakefile": (
            'rule top_words:\n'
            '    output: "o.tsv"\n'
            '    script: "scripts/top.py"\n'
        ),
        "workflow/modules/stats/workflow/scripts/top.py": "print('ok')\n",
    })
    cat, amb = scripts.shared_rules_catalog(p)
    assert not amb
    assert "a_top_words" in cat and "b_top_words" in cat


def test_check_standalone_dependencies(tmp_path):
    from snakemolt import scripts

    d = tmp_path / "scripts"
    d.mkdir()
    ok = d / "ok.py"
    ok.write_text("import json\nwith open(snakemake.output[0], 'w') as f:\n    f.write(json.dumps({}))\n")
    scripts.check_supported_script(ok)

    (d / "helper.py").write_text("X = 1\n")
    sib = d / "uses_sib.py"
    sib.write_text("import helper\n")
    with pytest.raises(SnakemoltError, match="helper"):
        scripts.check_supported_script(sib)

    rel = d / "uses_rel.py"
    rel.write_text("from .helper import X\n")
    with pytest.raises(SnakemoltError, match="relative import"):
        scripts.check_supported_script(rel)

    dunder = d / "uses_file.py"
    dunder.write_text("from pathlib import Path\np = Path(__file__).parent / 'data.txt'\n")
    with pytest.raises(SnakemoltError, match="__file__"):
        scripts.check_supported_script(dunder)

    r_bad = d / "bad.R"
    r_bad.write_text('source("util.R")\n')
    with pytest.raises(SnakemoltError, match="source"):
        scripts.check_supported_script(r_bad)

    sh_bad = d / "bad.sh"
    sh_bad.write_text('source "$(dirname "$0")/util.sh"\n')
    with pytest.raises(SnakemoltError, match="source|BASH_SOURCE|dirname"):
        scripts.check_supported_script(sh_bad)

    sh_indented = d / "indented.sh"
    sh_indented.write_text('if true; then\n    source helper.sh\nfi\n')
    with pytest.raises(SnakemoltError, match="source"):
        scripts.check_supported_script(sh_indented)

    sh_dot = d / "indented_dot.sh"
    sh_dot.write_text('fn() {\n  . ./env.sh\n}\n')
    with pytest.raises(SnakemoltError, match="source"):
        scripts.check_supported_script(sh_dot)

    unsup = d / "note.ipynb"
    unsup.write_text("{}")
    with pytest.raises(SnakemoltError, match="unsupported|extension"):
        scripts.check_supported_script(unsup)


def test_manifest_validation_rejects_traversal_and_symlinks(make_project):
    from snakemolt import scripts

    body = b"x = 1\n"
    sha = hashlib.sha256(body).hexdigest()
    p = make_project({
        "config/A.yaml": "{}\n",
        "workflow/analysis_scripts/A/manifest.yaml": (
            f"schema_version: 1\nanalysis: A\nbindings:\n  r:\n"
            f"    path: ../escape.py\n    source_owner: shared\n    base_sha256: {sha}\n"
        ),
        "workflow/analysis_scripts/escape.py": "x = 1\n",
    })
    with pytest.raises(SnakemoltError, match="relative|escape|\\.\\.|managed"):
        scripts.load_manifest(p, "A")

    # Symlink script inside managed directory is rejected.
    p.scripts_manifest("A").write_text(
        f"schema_version: 1\nanalysis: A\nbindings:\n  r:\n"
        f"    path: r/top.py\n    source_owner: shared\n    base_sha256: {sha}\n"
    )
    target = p.root / "workflow/analysis_scripts/A/r/top.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(p.root / "workflow/analysis_scripts/escape.py", target)
    with pytest.raises(SnakemoltError, match="symlink"):
        scripts.resolve_bindings(p, resolve(p, "A"))


def test_resolve_bindings_nearest_wins_and_stops_at_frozen(make_project):
    from snakemolt import scripts

    b_bytes = b"b = 1\n"
    c_bytes = b"c = 2\n"
    p = make_project({
        "config/A.yaml": "{}\n",
        "config/B.yaml": "parent: A\n",
        "config/C.yaml": "parent: B\n",
        "config/F.yaml": "frozen_from: B\n",
        "config/G.yaml": "parent: F\n",
        "workflow/analysis_scripts/B/r/s.py": b_bytes.decode(),
        "workflow/analysis_scripts/B/manifest.yaml": (
            f"schema_version: 1\nanalysis: B\nbindings:\n  r:\n"
            f"    path: r/s.py\n    source_owner: shared\n    base_sha256: {hashlib.sha256(b_bytes).hexdigest()}\n"
        ),
        "workflow/analysis_scripts/C/r/s.py": c_bytes.decode(),
        "workflow/analysis_scripts/C/manifest.yaml": (
            f"schema_version: 1\nanalysis: C\nbindings:\n  r:\n"
            f"    path: r/s.py\n    source_owner: B\n    base_sha256: {hashlib.sha256(b_bytes).hexdigest()}\n"
        ),
    })
    assert scripts.resolve_bindings(p, resolve(p, "A")) == {}
    assert scripts.resolve_bindings(p, resolve(p, "B"))["r"].owner == "B"
    assert scripts.resolve_bindings(p, resolve(p, "C"))["r"].owner == "C"
    assert scripts.resolve_bindings(p, resolve(p, "F")) == {}
    assert scripts.resolve_bindings(p, resolve(p, "G")) == {}


def test_script_config_paths_python_r_bash():
    from snakemolt import scripts

    py = (
        b"a = snakemake.config['stats']['extra']\n"
        b"b = snakemake.config.get('label')\n"
        b"c = snakemake.config.get('optional', 1)\n"
        b"d = snakemake.params.n\n"
    )
    assert scripts.script_config_paths(py, ".py") == [(("stats", "extra"), 1), (("label",), 2)]
    r = b'n <- snakemake@config[["stats"]][["top_n"]]\nm <- snakemake@config$label  # $ignored\n'
    assert scripts.script_config_paths(r, ".R") == [(("stats", "top_n"), 1), (("label",), 2)]
    sh = b"# ${snakemake_config[commented]}\necho ${snakemake_config[label]}\n"
    assert scripts.script_config_paths(sh, ".sh") == [(("label",), 2)]
    assert scripts.script_config_paths(b"not python (", ".py") == []


def test_check_supported_script_uses_original_directory_for_siblings(tmp_path):
    from snakemolt import scripts

    orig = tmp_path / "shared"
    orig.mkdir()
    (orig / "helpers.py").write_text("X = 1\n")
    private = tmp_path / "private"
    private.mkdir()
    copy = private / "top.py"
    copy.write_text("import helpers\n")
    scripts.check_supported_script(copy)  # nothing next to the copy itself
    with pytest.raises(SnakemoltError, match="helpers"):
        scripts.check_supported_script(copy, sibling_dir=orig)
