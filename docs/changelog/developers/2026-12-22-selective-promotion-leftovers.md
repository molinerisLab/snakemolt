# Leftovers of `promote --rule` and `--script` removed

- Derivation evidence no longer stores `rule_versions`, `added_rules` or the fingerprints of shared rules, and lists only the shared rules that run a script. Nothing read them. `evidence_version` stays 1: older files still work.
- Selective promotion events no longer store `selectors`, `file_hashes`, `old_owner`, `new_owner`, `before_target` or `source_value`.
- `BaselineResolver.last_transfer` covers settings only. If an earlier version moved a script past the parent with `promote --script --to ANCESTOR`, full promotion of a later edit now stops, because the parent's script changed since the derivation.
- `_strip_comment`, `AnalysisFile.is_root`, `gitutil.matches_head` and the `texts` parameter of `version_blocks` and `added_blocks` are gone.
