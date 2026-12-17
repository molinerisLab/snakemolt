import pytest

from snakemolt.errors import SnakemoltError
from snakemolt.naming import check_name


@pytest.mark.parametrize("analysis_name", ["airway", "airway_fdr001", "A1", "x"])
def test_valid(analysis_name):
    assert check_name(analysis_name) == analysis_name


@pytest.mark.parametrize("analysis_name", ["", "1abc", "_a", "a-b", "a.b", "a b", "defaults", "lineage", None])
def test_invalid(analysis_name):
    with pytest.raises(SnakemoltError):
        check_name(analysis_name)
