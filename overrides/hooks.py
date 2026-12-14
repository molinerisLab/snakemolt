"""MkDocs build hook: facts the templates show, read from the repository so they can't drift."""

import re
from pathlib import Path


def on_config(config):
    root = Path(config.config_file_path).parent
    init = (root / "src/snakemolt/__init__.py").read_text()
    config.extra["version"] = re.search(r'__version__\s*=\s*"([^"]+)"', init).group(1)
    # Numbered chapters only: docs/tutorial/01-*.md, 02-*.md, ...
    config.extra["chapters"] = len(list((Path(config.docs_dir) / "tutorial").glob("[0-9][0-9]-*.md")))
    return config
