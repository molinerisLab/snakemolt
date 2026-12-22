import pytest

from snakemolt.errors import SnakemoltError
from snakemolt.scan import defined_names

RULE_FILE = '''
import os, sys as system
from pathlib import Path

LOW, HIGH = 2, 4

def helper(wildcards):
    inner = wildcards.sample
    return inner

for sample in ["a", "b"]:
    rule:
        output: f"{sample}.txt"
        shell: "touch {output}"

if config.get("fast"):
    MODE = "fast"
else:
    MODE = "slow"

rule count_kid:
    output: "count.txt"
    params: low=lambda wildcards: LOW
    shell: "echo {MODE} > {output}"

checkpoint split_kid:
    output: directory("parts")
    shell: "mkdir {output}"

use rule count as count_kid2 with:
    params:
        low=HIGH
'''


def test_defined_names_finds_every_python_binding_but_no_rules():
    assert set(defined_names(RULE_FILE)) == {
        "os", "system", "Path", "LOW", "HIGH", "helper", "sample", "MODE"
    }


@pytest.mark.parametrize(
    "left, right, name, same",
    [
        ("MIN = 2  # shortest word", "MIN  =  2", "MIN", True),
        ("MIN = 2", "MIN = 9", "MIN", False),
        ("MIN = 2", "MIN = 2\nMIN += 1", "MIN", False),
        ("from pathlib import Path", "from pathlib import Path, PurePath", "Path", True),
        ("import os", "import os, re", "os", True),
        ("LOW, HIGH = 2, 4", "LOW, HIGH = 2, 5", "LOW", False),
    ],
)
def test_defined_names_compares_definitions(left, right, name, same):
    assert (defined_names(left)[name] == defined_names(right)[name]) is same


def test_defined_names_refuses_a_file_that_snakemake_cannot_parse():
    with pytest.raises(SnakemoltError, match="kid.smk"):
        defined_names("rule a:\n    nonsense 1\n", "kid.smk")
