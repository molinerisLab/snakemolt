"""Every tutorial page, run in reading order in one directory, as a reader would.

Refresh the expected output after a deliberate change:
    SNAKEMOLT_UPDATE_TUTORIAL=1 pytest tests/tutorial
then review the diff of docs/tutorial/.
"""

from pathlib import Path

import mdrun
import pytest

pytestmark = pytest.mark.integration

PAGES = Path(__file__).resolve().parents[2] / "docs" / "tutorial"


@pytest.mark.parametrize("page", mdrun.pages(PAGES), ids=lambda p: p.stem)
def test_page(session, page):
    parsed = mdrun.parse(page)
    if not parsed.tested:
        pytest.skip("page marked not-tested")
    if session.failed:
        pytest.skip(f"needs {session.failed}, which failed")
    try:
        session.run_page(parsed)
    except BaseException:
        session.failed = page.name
        raise
