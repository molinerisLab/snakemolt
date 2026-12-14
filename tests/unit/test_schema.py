import pytest

from snakemolt.errors import SnakemoltError
from snakemolt.schema import compose, problems, validate

PROJECT_SCHEMA = """
properties:
  DGE:
    type: object
    properties:
      fdr: {type: number}
      tools: {type: array, items: {type: string}}
    required: [fdr, tools]
    additionalProperties: false
required: [DGE]
"""
MODULE_SCHEMA = """
properties:
  align:
    type: object
    properties:
      aligner: {enum: [star, bwa]}
      star:
        type: object
        properties: {mode: {type: string}, overhang: {type: integer}}
        required: [mode, overhang]
        additionalProperties: false
    required: [aligner, star]
    additionalProperties: false
required: [align]
"""


def test_compose_and_validate_defaults(make_project):
    from snakemolt import yamlio

    p = make_project({
        "workflow/schemas/config.schema.yaml": PROJECT_SCHEMA,
        "workflow/modules/align/workflow/schemas/config.schema.yaml": MODULE_SCHEMA,
    })
    s = compose(p)
    assert set(s["properties"]) == {"snakemolt", "DGE", "align"}
    assert s["required"] == ["DGE", "align"] and s["additionalProperties"] is False
    validate(yamlio.load(p.defaults_file), s)


def test_problem_messages(make_project):
    p = make_project({"workflow/schemas/config.schema.yaml": PROJECT_SCHEMA})
    s = compose(p)
    cfg = {"DGE": {"tools": ["x"], "fdrr": 0.1}, "extra": 1, "snakemolt": {"targets": ["a"]}}
    found = problems(cfg, s, defaults={"DGE": {"fdr": 0.05}})
    assert "missing /DGE/fdr (defaults.yaml: 0.05)" in found
    assert "unknown /DGE/fdrr" in found
    assert "unknown /extra" in found
    with pytest.raises(SnakemoltError, match="does not match"):
        validate(cfg, s)


def test_conflicting_module_keys(make_project):
    p = make_project({
        "workflow/schemas/config.schema.yaml": "properties: {align: {type: string}}\n",
        "workflow/modules/align/workflow/schemas/config.schema.yaml": MODULE_SCHEMA,
    })
    with pytest.raises(SnakemoltError, match="defined differently"):
        compose(p)


def test_validation_never_injects_defaults(make_project):
    p = make_project({"workflow/schemas/config.schema.yaml": "properties: {x: {type: integer, default: 3}}\n"})
    cfg = {}
    validate(cfg, compose(p))
    assert cfg == {}


def test_draft7_definitions_refs_still_resolve(make_project):
    p = make_project({
        "workflow/schemas/config.schema.yaml": PROJECT_SCHEMA,
        "workflow/modules/align/workflow/schemas/config.schema.yaml": """
definitions:
  aligner: {enum: [star, bwa]}
properties:
  align:
    type: object
    properties:
      aligner: {$ref: "#/definitions/aligner"}
""",
    })
    schema = compose(p)
    assert "aligner" in schema["definitions"] and "$defs" not in schema
    assert problems({"DGE": {"fdr": 0.1, "tools": []}, "align": {"aligner": "star"}}, schema) == []
    assert problems({"DGE": {"fdr": 0.1, "tools": []}, "align": {"aligner": "x"}}, schema)[0].startswith("invalid /align/aligner")


def test_environment_pins_read_a_git_tag():
    from snakemolt.checks import _pins_in_environment

    text = ('  - snakemake-minimal ==9.27.2\n  - pip:\n'
            '      - "snakemolt @ git+https://github.com/o/snakemolt@v0.1.0.dev0"\n')
    assert _pins_in_environment(text) == {"snakemake": "9.27.2", "snakemolt": "0.1.0.dev0"}
    assert _pins_in_environment("  - snakemolt @ git+ssh://git@host/o/s.git@v1.2\n") == {"snakemolt": "1.2"}
