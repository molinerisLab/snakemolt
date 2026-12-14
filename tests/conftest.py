import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def write_files(base: Path, files: dict) -> None:
    for rel, content in files.items():
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(content).lstrip("\n"))


@pytest.fixture
def make_project(tmp_path):
    """Create a minimal Snakemolt project tree (no Snakemake involved)."""
    from snakemolt.project import Project

    def _make(files: dict | None = None) -> Project:
        base = {
            "snakemolt.toml": "[snakemolt]\nversion = \"0.1.0.dev0\"\n",
            "config/defaults.yaml": """
                DGE:
                  fdr: 0.05
                  tools: [edger, deseq2]
                align:
                  aligner: star
                  star: {mode: single, overhang: 100}
            """,
        }
        base.update(files or {})
        write_files(tmp_path, base)
        return Project(tmp_path)

    return _make


@pytest.fixture
def reflinks(tmp_path):
    """Skip unless tmp_path's filesystem can clone files (CI sets SNAKEMOLT_REQUIRE_REFLINK=1 where it must)."""
    import os

    from snakemolt import reuse

    src, dst = tmp_path / ".reflink-probe", tmp_path / ".reflink-probe-2"
    src.write_text("p")
    try:
        reuse.clone(src, dst)
    except OSError as e:
        if os.environ.get("SNAKEMOLT_REQUIRE_REFLINK") == "1":
            raise
        pytest.skip(f"filesystem without reflinks: {e.strerror}")
    finally:
        for p in (src, dst):
            if p.exists():
                p.unlink()
