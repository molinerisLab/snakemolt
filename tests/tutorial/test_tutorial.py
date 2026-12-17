"""Every tutorial page, run in reading order in one directory, as a reader would.

Refresh the expected output after a deliberate change:
    SNAKEMOLT_UPDATE_TUTORIAL=1 pytest tests/tutorial
then review the diff of docs/tutorial/.
"""

from pathlib import Path

import mdrun
import pytest

pytestmark = pytest.mark.integration

TUTORIAL_DIR = Path(__file__).resolve().parents[2] / "docs" / "tutorial"


@pytest.mark.parametrize("page", mdrun.tutorial_pages(TUTORIAL_DIR), ids=lambda page_path: page_path.stem)
def test_page(session, page):
    tutorial_page = mdrun.parse_page(page)
    if not tutorial_page.tested:
        pytest.skip("page marked not-tested")
    if session.failed:
        pytest.skip(f"needs {session.failed}, which failed")
    try:
        session.run_page(tutorial_page)
    except BaseException:
        session.failed = page.name
        raise
