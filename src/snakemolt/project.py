"""Paths and settings of a Snakemolt project."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .errors import SnakemoltError
from .naming import NAME_RE, RESERVED_NAMES

SETTINGS_FILE = "snakemolt.toml"


@dataclass(frozen=True)
class Project:
    root: Path

    @classmethod
    def find(cls, start: Path | str | None = None) -> "Project":
        start = Path(start or Path.cwd()).resolve()
        for d in (start, *start.parents):
            if (d / SETTINGS_FILE).is_file():
                return cls(d)
        raise SnakemoltError(
            f"No {SETTINGS_FILE} found in {start} or its parents: not inside a Snakemolt project."
        )

    # --- tracked files -------------------------------------------------------------------
    @property
    def settings_file(self) -> Path:
        return self.root / SETTINGS_FILE

    @property
    def config_dir(self) -> Path:
        return self.root / "config"

    @property
    def defaults_file(self) -> Path:
        return self.config_dir / "defaults.yaml"

    @property
    def lineage_dir(self) -> Path:
        return self.config_dir / "lineage"

    @property
    def workflow_dir(self) -> Path:
        return self.root / "workflow"

    @property
    def rules_dir(self) -> Path:
        return self.workflow_dir / "rules"

    @property
    def schema_file(self) -> Path:
        return self.workflow_dir / "schemas" / "config.schema.yaml"

    @property
    def modules_dir(self) -> Path:
        return self.workflow_dir / "modules"

    @property
    def analysis_scripts_dir(self) -> Path:
        return self.workflow_dir / "analysis_scripts"

    def analysis_file(self, name: str) -> Path:
        return self.config_dir / f"{name}.yaml"

    def lineage_file(self, name: str) -> Path:
        return self.lineage_dir / f"{name}.yaml"

    def rules_file(self, name: str) -> Path:
        return self.rules_dir / f"{name}.smk"

    def scripts_dir(self, name: str) -> Path:
        return self.analysis_scripts_dir / name

    def scripts_manifest(self, name: str) -> Path:
        return self.scripts_dir(name) / "manifest.yaml"

    # --- untracked -----------------------------------------------------------------------
    @property
    def results_dir(self) -> Path:
        return self.root / "results"

    def workdir(self, name: str) -> Path:
        # A managed checkout publishes only its own analysis into the primary
        # results directory. Other definitions in the branch stay local.
        store = self.state_dir / "shared-results"
        if name == self.root.name and store.is_symlink():
            return store / name
        return self.results_dir / name


    def workdir_links(self, name: str) -> dict[str, str]:
        directory = self.workdir(name).resolve()
        targets = {"workflow": self.workflow_dir, "config.yaml": self.analysis_file(name)}
        if self.rules_file(name).exists():
            targets["modifications.smk"] = self.rules_file(name)
        return {key: os.path.relpath(target, directory) for key, target in targets.items()}

    @property
    def state_dir(self) -> Path:
        return self.root / ".snakemolt"

    # --- queries -------------------------------------------------------------------------
    def settings(self) -> dict:
        try:
            with open(self.settings_file, "rb") as f:
                return tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            raise SnakemoltError(f"Cannot parse {self.settings_file}: {e}") from None

    def analyses(self) -> list[str]:
        if not self.config_dir.is_dir():
            return []
        names = []
        for p in sorted(self.config_dir.glob("*.yaml")):
            if p.stem in RESERVED_NAMES or not NAME_RE.match(p.stem):
                continue
            names.append(p.stem)
        return names

    def exact_exists(self, path: Path) -> bool:
        """Whether ``path`` exists with exact case spelling for every component under ``self.root``."""
        p = Path(path)
        if not os.path.lexists(p):
            return False
        try:
            rel = p.relative_to(self.root)
        except ValueError:
            try:
                rel = Path(os.path.abspath(p)).relative_to(Path(os.path.abspath(self.root)))
            except ValueError:
                return True
        cur = self.root
        for part in rel.parts:
            try:
                if not any(entry.name == part for entry in cur.iterdir()):
                    return False
            except OSError:
                return False
            cur = cur / part
        return True

    def exists(self, name: str) -> bool:
        # A case-insensitive filesystem can resolve BASE.yaml to base.yaml.
        # Lineage and rule names, however, always use exact spelling.
        path = self.analysis_file(name)
        return path.is_file() and any(p.name == path.name for p in self.config_dir.iterdir())

    def rel(self, path: Path) -> str:
        try:
            return str(Path(path).relative_to(self.root))
        except ValueError:
            return str(path)
