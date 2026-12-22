# Selective promotion is config-only

- `promote --rule` and `promote --script` are gone, with the dependency scan, rule extraction, `with:` merging and `VirtualFS` behind them. `selective.py` drops from 3,293 to about 700 lines. `scripts.script_config_paths` and `overrides.is_stub_hint` had no other caller and are removed.
- `baselines.BaselineResolver` (from `selective._BaselineResolver`) is shared by both promotion modes, which removes their import cycle. Rule baselines are gone. Script baselines stay for full promotion.
- `last_transfer` also accepts a transfer into an ancestor of the target, because the target inherited that value. Full promotion uses it as the baseline of each setting. Before, a value the child had promoted itself looked like a parent change: going back to the original value was dropped while the child froze with it, and a further change was reported as a conflict.
- Lineage events keep their format, without `renames`. Older events with rule or script items stay readable. New derivations still record rule fingerprints in the baseline evidence, but no command reads them now.
- Problems in rule overrides or private scripts no longer block a promotion of settings.
