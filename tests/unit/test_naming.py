import pytest

from snakemolt.errors import SnakemoltError
from snakemolt.naming import check_name


@pytest.mark.parametrize("name", ["airway", "airway_fdr001", "A1", "x"])
def test_valid(name):
    assert check_name(name) == name


@pytest.mark.parametrize("name", ["", "1abc", "_a", "a-b", "a.b", "a b", "defaults", "lineage", None])
def test_invalid(name):
    with pytest.raises(SnakemoltError):
        check_name(name)
