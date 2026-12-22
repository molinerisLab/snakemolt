"""Verified baselines for promotion: the ancestor's state that a child's change is compared with."""

from __future__ import annotations

import copy
import json

from . import lineage, yamlio
from .project import Project
from .resolve import MISSING, chain, get_path, pointer


class BaselineResolver:
    """What ``target`` held for an item when ``source`` last agreed with it: the last selective
    promotion of that item, else the derivation of ``source``."""

    def __init__(self, project: Project, source: str, target: str):
        self.project = project
        self.source = source
        self.target = target
        self.chain = [analysis_file.name for analysis_file in chain(project, source)]
        self.source_lineage = lineage.load(project, source) or {}
        self.derived = self.source_lineage.get("derived") or {}
        self.baseline_record = self.derived.get("baseline") or {}
        self._legacy_cache: dict[bool, tuple[dict | None, str | None]] = {}

    def last_transfer(self, kind: str, key: str) -> tuple[dict | None, str | None]:
        """``(state, label)`` that the source's last selective promotion of ``key`` gave the target.

        A promotion into an ancestor of the target counts too: the target inherited the value. It
        counts only if both lineage files record the same transfer along the current chain.
        """
        receivers = self.chain[: self.chain.index(self.target) + 1]
        for source_event in reversed(self.source_lineage.get("events") or []):
            if not isinstance(source_event, dict) or source_event.get("type") != "selective_promote":
                continue
            receiver, transfer_id = source_event.get("into"), source_event.get("transfer_id")
            if receiver not in receivers or not transfer_id:
                continue
            receiver_event = next(
                (
                    event
                    for event in (lineage.load(self.project, receiver) or {}).get("events") or []
                    if isinstance(event, dict)
                    and event.get("type") == "selective_promoted_into"
                    and event.get("transfer_id") == transfer_id
                    and event.get("from") == self.source
                    and event.get("target") == receiver
                ),
                None,
            )
            if receiver_event is None:
                continue
            edge_chain = self.chain[self.chain.index(receiver):]
            if source_event.get("chain") != edge_chain or receiver_event.get("chain") != edge_chain:
                continue
            sent, received = (self._transferred_state(event, kind, key) for event in (source_event, receiver_event))
            if sent is not None and received is not None and yamlio.values_equal(sent, received):
                return sent, f"transfer:{transfer_id}"
        return None, None

    @staticmethod
    def _transferred_state(event: dict, kind: str, key: str) -> dict | None:
        for item in event.get("items") or []:
            if isinstance(item, dict) and item.get("kind") == kind and item.get("selector") == key:
                state = item.get("after_target")
                return state if isinstance(state, dict) else None
        return None

    def _from_evidence(self) -> tuple[dict | None, dict | None]:
        if self.baseline_record.get("evidence_version") != lineage.EVIDENCE_VERSION:
            return None, None
        evidence = self.baseline_record.get("evidence")
        if not isinstance(evidence, dict):
            return None, None
        ancestor = (evidence.get("ancestors") or {}).get(self.target)
        shared = evidence.get("shared_rules")
        if isinstance(ancestor, dict) and isinstance(shared, dict):
            return ancestor, shared
        return None, None

    def _from_legacy(self, need_code: bool) -> tuple[dict | None, str | None]:
        if need_code not in self._legacy_cache:
            if True in self._legacy_cache and not need_code and self._legacy_cache[True][0] is not None:
                self._legacy_cache[False] = self._legacy_cache[True]
            else:
                self._legacy_cache[need_code] = lineage.reconstruct_commit_evidence(
                    self.project,
                    self.derived.get("project_commit"),
                    self.target,
                    self.derived.get("parent"),
                    self.baseline_record.get("chain"),
                    self.baseline_record.get("overrides"),
                    need_code=need_code,
                )
        return self._legacy_cache[need_code]

    def _commit12(self) -> str:
        return str(self.derived.get("project_commit"))[:12]

    def _settle(
        self, item: str, git_state: dict | None, evidence_state: dict | None, same_state
    ) -> tuple[dict | None, str | None, str | None]:
        """Prefer the derivation commit; stored evidence must agree with it, and is used alone only
        when the commit cannot be read (missing after a rewrite, no repository)."""
        if git_state is not None:
            if evidence_state is not None:
                if not same_state(git_state, evidence_state):
                    return None, None, (
                        f"the derivation evidence in {self.project.rel(self.project.lineage_file(self.source))} "
                        f"disagrees with commit {self._commit12()} for {item} "
                        f"(evidence {json.dumps(evidence_state, default=str, sort_keys=True)}, "
                        f"commit {json.dumps(git_state, default=str, sort_keys=True)}); cannot verify the baseline"
                    )
                return git_state, "derived", None
            return git_state, f"legacy_git:{self._commit12()}", None
        if evidence_state is not None:
            return evidence_state, "derived", None
        return None, None, None

    def config_baseline(self, path: tuple[str, ...]) -> tuple[dict | None, str | None, str | None]:
        """Return ``(state, source_label, error)`` where state is ``{present, value, origin}``."""
        config_pointer = pointer(path)
        transfer_snapshot, transfer_source = self.last_transfer("config", config_pointer)
        if transfer_snapshot is not None:
            return transfer_snapshot, transfer_source, None
        evidence_state = None
        ancestor, _shared = self._from_evidence()
        if ancestor is not None:
            evidence_config = lineage.ancestor_config_from_evidence(self.baseline_record, ancestor)
            if evidence_config is not None:
                evidence_value = get_path(evidence_config, path, MISSING)
                origins = ancestor.get("origins") or {}
                evidence_state = {
                    "present": evidence_value is not MISSING,
                    "value": None if evidence_value is MISSING else copy.deepcopy(evidence_value),
                    "origin": origins.get(config_pointer) if evidence_value is not MISSING else None,
                }
        git_state = None
        record, legacy_error = self._from_legacy(need_code=False)
        if record is not None:
            recorded_config = record["ancestor"]["config"]
            recorded_value = get_path(recorded_config, path, MISSING)
            if self.target == self.derived.get("parent") and isinstance(self.baseline_record.get("config"), dict):
                baseline_value = get_path(self.baseline_record["config"], path, MISSING)
                if not yamlio.values_equal(recorded_value, baseline_value):
                    return None, None, (
                        f"reconstructed value at commit {self._commit12()} "
                        "disagrees with recorded baseline.config"
                    )
            git_state = {
                "present": recorded_value is not MISSING,
                "value": None if recorded_value is MISSING else copy.deepcopy(recorded_value),
                "origin": (record["ancestor"].get("origins") or {}).get(config_pointer)
                if recorded_value is not MISSING
                else None,
            }
        state, label, mismatch = self._settle(
            f"config {config_pointer}",
            git_state,
            evidence_state,
            lambda git_snapshot, evidence_snapshot: git_snapshot["present"] == evidence_snapshot["present"]
            and yamlio.values_equal(git_snapshot["value"], evidence_snapshot["value"])
            and git_snapshot["origin"] == evidence_snapshot["origin"],
        )
        if state is not None or mismatch is not None:
            return state, label, mismatch
        if self.target == self.derived.get("parent") and isinstance(self.baseline_record.get("config"), dict):
            baseline_value = get_path(self.baseline_record["config"], path, MISSING)
            return (
                {
                    "present": baseline_value is not MISSING,
                    "value": None if baseline_value is MISSING else copy.deepcopy(baseline_value),
                    "origin": None,
                },
                "legacy_derived_config",
                None,
            )
        return None, None, f"missing verified baseline for {self.target!r} ({legacy_error})"

    @staticmethod
    def _script_state(ancestor: dict, shared: dict, root: str) -> dict | None:
        if root in (ancestor.get("scripts") or {}):
            return copy.deepcopy(ancestor["scripts"][root])
        shared_rule = shared.get(root)
        if isinstance(shared_rule, dict) and isinstance(shared_rule.get("script"), dict):
            return {"owner": "shared", **copy.deepcopy(shared_rule["script"])}
        return None

    def script_baseline(self, root: str) -> tuple[dict | None, str | None, str | None]:
        transfer_snapshot, transfer_source = self.last_transfer("script", root)
        if transfer_snapshot is not None:
            return transfer_snapshot, transfer_source, None
        evidence_state = None
        evidence_present = False
        ancestor, shared = self._from_evidence()
        if ancestor is not None and shared is not None:
            evidence_present = True
            evidence_state = self._script_state(ancestor, shared, root)
        git_state = None
        record, legacy_error = self._from_legacy(need_code=True)
        if record is not None:
            git_state = self._script_state(record["ancestor"], record["shared_rules"], root)
            if git_state is None and evidence_state is None:
                return None, None, (
                    f"cannot verify historical script identity for {root!r} from commit {self._commit12()}"
                )
            if git_state is None:
                return None, None, (
                    f"the derivation evidence records a script for {root!r} that commit {self._commit12()} "
                    "does not show; cannot verify the baseline"
                )
            if evidence_present and evidence_state is None:
                return None, None, (
                    f"commit {self._commit12()} shows a script for {root!r} that the derivation evidence "
                    "does not record; cannot verify the baseline"
                )
        state, label, mismatch = self._settle(
            f"script {root}",
            git_state,
            evidence_state,
            lambda git_snapshot, evidence_snapshot: git_snapshot.get("owner") == evidence_snapshot.get("owner")
            and git_snapshot.get("sha256") == evidence_snapshot.get("sha256"),
        )
        if state is not None or mismatch is not None:
            return state, label, mismatch
        if evidence_present:
            return None, None, f"derivation evidence for {self.target!r} has no verified script identity for {root!r}"
        return None, None, f"missing verified script baseline for {self.target!r} ({legacy_error})"
