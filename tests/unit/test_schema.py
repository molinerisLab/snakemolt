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

    project = make_project(
        {
            "workflow/schemas/config.schema.yaml": PROJECT_SCHEMA,
            "workflow/modules/align/workflow/schemas/config.schema.yaml": MODULE_SCHEMA,
        }
    )
    composed_schema = compose(project)
    assert set(composed_schema["properties"]) == {"snakemolt", "DGE", "align"}
    assert composed_schema["required"] == ["DGE", "align"] and composed_schema["additionalProperties"] is False
    validate(yamlio.load(project.defaults_file), composed_schema)


def test_problem_messages(make_project):
    project = make_project({"workflow/schemas/config.schema.yaml": PROJECT_SCHEMA})
    composed_schema = compose(project)
    config = {"DGE": {"tools": ["x"], "fdrr": 0.1}, "extra": 1, "snakemolt": {"targets": ["a"]}}
    found = problems(config, composed_schema, defaults={"DGE": {"fdr": 0.05}})
    assert "missing /DGE/fdr (defaults.yaml: 0.05)" in found
    assert "unknown /DGE/fdrr" in found
    assert "unknown /extra" in found
    with pytest.raises(SnakemoltError, match="does not match"):
        validate(config, composed_schema)


def test_conflicting_module_keys(make_project):
    project = make_project(
        {
            "workflow/schemas/config.schema.yaml": "properties: {align: {type: string}}\n",
            "workflow/modules/align/workflow/schemas/config.schema.yaml": MODULE_SCHEMA,
        }
    )
    with pytest.raises(SnakemoltError, match="defined differently"):
        compose(project)


def test_validation_never_injects_defaults(make_project):
    project = make_project(
        {"workflow/schemas/config.schema.yaml": "properties: {x: {type: integer, default: 3}}\n"}
    )
    config = {}
    validate(config, compose(project))
    assert config == {}


def test_draft7_definitions_refs_still_resolve(make_project):
    project = make_project(
        {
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
        }
    )
    schema = compose(project)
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
    project = make_project(
        {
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
        }
    )
    composed_schema = compose(project)
    assert problems({"mode": "fast", "threshold": 0.5}, composed_schema) == []
    assert problems({"mode": "strict", "threshold": 0.01}, composed_schema) == []
    assert problems({"mode": "strict", "threshold": 0.5}, composed_schema)
    assert problems({"mode": "strict"}, composed_schema)

    unsupported_schema_project = make_project(
        {
            "workflow/schemas/config.schema.yaml": "properties: {a: {type: integer}}\nunevaluatedProperties: false\n",
        }
    )
    with pytest.raises(SnakemoltError, match=r"config\.schema\.yaml.*unsupported top-level.*unevaluatedProperties"):
        compose(unsupported_schema_project)


def test_draft7_dependencies_translated_and_enforced(make_project):
    project = make_project(
        {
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
        }
    )
    composed_schema = compose(project)
    assert problems({"samples": ["s1"], "threshold": 0.1}, composed_schema) == []
    assert any(
        "'threshold' is a dependency of 'samples'" in problem
        for problem in problems({"samples": ["s1"]}, composed_schema)
    )
    assert any("missing /extra" in problem for problem in problems({"mode": "strict"}, composed_schema))
    assert any(
        "'b' is a dependency of 'a'" in problem for problem in problems({"nested": {"a": 1}}, composed_schema)
    )
    assert problems({"dependencies": "a regular config key"}, composed_schema) == []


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
    project = make_project(files)
    with pytest.raises(SnakemoltError):
        compose(project)


def test_unresolved_ref_raises_snakemolt_error_and_top_level_object_counts_rejected(make_project):
    project = make_project(
        {
            "workflow/schemas/config.schema.yaml": (
                "properties: {samples: {type: array}}\n"
                "allOf:\n  - properties:\n      samples: {$ref: '#/$defs/absent'}\n"
            ),
        }
    )
    composed_schema = compose(project)
    with pytest.raises(SnakemoltError, match=r"unresolved \$ref.*absent") as reference_error:
        problems({"samples": ["s1"]}, composed_schema)
    assert '"$schema"' not in str(reference_error.value)

    for keyword, keyword_value in (
        ("minProperties", 1),
        ("maxProperties", 2),
        ("propertyNames", {"pattern": "^[a-z]+$"}),
    ):
        top_level_project = make_project(
            {
                "workflow/schemas/config.schema.yaml": f"properties: {{a: {{type: string}}}}\n{keyword}: {keyword_value!r}\n".replace(
                    "'", '"'
                ),
            }
        )
        with pytest.raises(SnakemoltError, match=rf"unsupported top-level.*{keyword}"):
            compose(top_level_project)

    # Nested minProperties/maxProperties/propertyNames remain valid
    nested_project = make_project(
        {
            "workflow/schemas/config.schema.yaml": (
                "properties:\n  box:\n    type: object\n    minProperties: 1\n    maxProperties: 2\n"
                "    propertyNames: {pattern: '^[a-z]+$'}\n"
            ),
        }
    )
    nested_schema = compose(nested_project)
    assert problems({"box": {"ok": 1}}, nested_schema) == []
    assert problems({"box": {}}, nested_schema)
