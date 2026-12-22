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
        for candidate_root in (start, *start.parents):
            if (candidate_root / SETTINGS_FILE).is_file():
                return cls(candidate_root)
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
            with open(self.settings_file, "rb") as settings_stream:
                return tomllib.load(settings_stream)
        except tomllib.TOMLDecodeError as e:
            raise SnakemoltError(f"Cannot parse {self.settings_file}: {e}") from None

    def analyses(self) -> list[str]:
        if not self.config_dir.is_dir():
            return []
        names = []
        for config_path in sorted(self.config_dir.glob("*.yaml")):
            if config_path.stem in RESERVED_NAMES or not NAME_RE.match(config_path.stem):
                continue
            names.append(config_path.stem)
        return names

    def shared_rule_files(self) -> list[Path]:
        """The Snakefile and every rule file under ``workflow/`` (modules too) that belongs to no analysis."""
        analyses = set(self.analyses())
        shared = []
        for path in sorted(self.workflow_dir.rglob("*")) if self.workflow_dir.is_dir() else []:
            parts = path.relative_to(self.workflow_dir).parts
            if not path.is_file() or any(part.startswith(".") for part in parts):
                continue
            if parts[0] in ("profiles", "analysis_scripts"):
                continue
            if parts[0] == "rules" and len(parts) == 2 and path.stem in analyses:
                continue
            if path.name == "Snakefile" or path.suffix in (".smk", ".snakefile"):
                shared.append(path)
        return shared

    def exact_exists(self, path: Path) -> bool:
        """Whether ``path`` exists with exact case spelling for every component under ``self.root``."""
        candidate_path = Path(path)
        if not os.path.lexists(candidate_path):
            return False
        try:
            relative_path = candidate_path.relative_to(self.root)
        except ValueError:
            try:
                relative_path = Path(os.path.abspath(candidate_path)).relative_to(Path(os.path.abspath(self.root)))
            except ValueError:
                return True
        current_dir = self.root
        for part in relative_path.parts:
            try:
                if not any(entry.name == part for entry in current_dir.iterdir()):
                    return False
            except OSError:
                return False
            current_dir = current_dir / part
        return True

    def exists(self, name: str) -> bool:
        # A case-insensitive filesystem can resolve BASE.yaml to base.yaml.
        # Lineage and rule names, however, always use exact spelling.
        path = self.analysis_file(name)
        return path.is_file() and any(config_path.name == path.name for config_path in self.config_dir.iterdir())

    def rel(self, path: Path) -> str:
        try:
            return str(Path(path).relative_to(self.root))
        except ValueError:
            return str(path)
