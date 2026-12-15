"""Snakemolt: a Snakemake project template for projects that keep several related analyses."""

__version__ = "0.1.0.dev0"
REPOSITORY = "https://github.com/molinerislab/snakemolt"  # new projects install from here, at tag v<version>

from .errors import SnakemoltError  # noqa: E402


def setup(workflow, config, **kwargs):
    """Entry point called from the project's ``workflow/Snakefile``; see :mod:`snakemolt.layer`."""
    from .layer import setup as _setup

    return _setup(workflow, config, **kwargs)
