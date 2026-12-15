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


def test_compose_preserves_top_level_constraints_and_rejects_unknown(make_project):
    p = make_project({
        "workflow/schemas/config.schema.yaml": """
properties:
  mode: {enum: [fast, strict]}
  threshold: {type: number}
if:
  properties:
    mode: {const: strict}
  required: [mode]
then:
  properties:
    threshold: {maximum: 0.05}
  required: [threshold]
""",
    })
    s = compose(p)
    assert problems({"mode": "fast", "threshold": 0.5}, s) == []
    assert problems({"mode": "strict", "threshold": 0.01}, s) == []
    assert problems({"mode": "strict", "threshold": 0.5}, s)
    assert problems({"mode": "strict"}, s)

    p2 = make_project({
        "workflow/schemas/config.schema.yaml": "properties: {a: {type: integer}}\nunevaluatedProperties: false\n",
    })
    with pytest.raises(SnakemoltError, match=r"config\.schema\.yaml.*unsupported top-level.*unevaluatedProperties"):
        compose(p2)


def test_draft7_dependencies_translated_and_enforced(make_project):
    p = make_project({
        "workflow/schemas/config.schema.yaml": """
$schema: http://json-schema.org/draft-07/schema#
type: object
properties:
  samples: {type: array, items: {type: string}}
  threshold: {type: number}
  mode: {type: string}
  extra: {type: string}
  dependencies: {type: string}
  nested:
    type: object
    properties: {a: {type: integer}, b: {type: integer}}
    dependencies:
      a: [b]
dependencies:
  samples: [threshold]
  mode:
    required: [extra]
""",
    })
    s = compose(p)
    assert problems({"samples": ["s1"], "threshold": 0.1}, s) == []
    assert any("'threshold' is a dependency of 'samples'" in x for x in problems({"samples": ["s1"]}, s))
    assert any("missing /extra" in x for x in problems({"mode": "strict"}, s))
    assert any("'b' is a dependency of 'a'" in x for x in problems({"nested": {"a": 1}}, s))
    assert problems({"dependencies": "a regular config key"}, s) == []


@pytest.mark.parametrize("files", [
    {"workflow/modules/m/workflow/schemas/config.schema.json": "[]"},
    {"workflow/schemas/config.schema.yaml": "properties: [1, 2]\n"},
    {"workflow/schemas/config.schema.yaml": "properties: null\n"},
    {"workflow/schemas/config.schema.yaml": "required: 123\n"},
    {"workflow/schemas/config.schema.yaml": "required: null\n"},
    {"workflow/schemas/config.schema.yaml": "properties: {a: {}}\ndependencies: {a: [{}]}\n"},
    {"workflow/schemas/config.schema.yaml": "properties: {a: {}}\ndependentRequired: bad\ndependencies: {a: [c]}\n"},
    {"workflow/schemas/config.schema.yaml": "properties: {a: {}}\ndependentRequired: {a: b}\ndependencies: {a: [c]}\n"},
    {"workflow/schemas/config.schema.yaml": "patternProperties:\n  1: {type: string}\n"},
])
def test_compose_rejects_malformed_json_and_schema_sections(make_project, files):
    p = make_project(files)
    with pytest.raises(SnakemoltError):
        compose(p)


def test_unresolved_ref_raises_snakemolt_error_and_top_level_object_counts_rejected(make_project):
    p = make_project({
        "workflow/schemas/config.schema.yaml": (
            "properties: {samples: {type: array}}\n"
            "allOf:\n  - properties:\n      samples: {$ref: '#/$defs/absent'}\n"
        ),
    })
    s = compose(p)
    with pytest.raises(SnakemoltError, match=r"unresolved \$ref.*absent") as exc:
        problems({"samples": ["s1"]}, s)
    assert '"$schema"' not in str(exc.value)

    for kw, val in (("minProperties", 1), ("maxProperties", 2), ("propertyNames", {"pattern": "^[a-z]+$"})):
        pm = make_project({
            "workflow/schemas/config.schema.yaml": f"properties: {{a: {{type: string}}}}\n{kw}: {val!r}\n".replace("'", '"'),
        })
        with pytest.raises(SnakemoltError, match=rf"unsupported top-level.*{kw}"):
            compose(pm)

    # Nested minProperties/maxProperties/propertyNames remain valid
    pn = make_project({
        "workflow/schemas/config.schema.yaml": (
            "properties:\n  box:\n    type: object\n    minProperties: 1\n    maxProperties: 2\n"
            "    propertyNames: {pattern: '^[a-z]+$'}\n"
        ),
    })
    sn = compose(pn)
    assert problems({"box": {"ok": 1}}, sn) == []
    assert problems({"box": {}}, sn)
