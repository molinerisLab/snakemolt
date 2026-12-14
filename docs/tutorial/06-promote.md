---
chapter: 6
---

# 6. Promoting a variant into its parent

Variants are often experiments. Say ten words turn out to be the better summary, and from now on `base` and everything that follows it should keep ten. You could edit `config/base.yaml` by hand. `promote` does it for you, and does more:

- it moves exactly what the child changed into the parent: settings, and rule overrides if it has any;
- it checks each setting against what the parent changed since the child was derived, so the child doesn't silently undo a change to the parent;
- it freezes the child, so its existing results stay explained by its own configuration.

## Preview

See what promoting `top10` would change, without changing anything:

```bash
snakemolt promote top10 --preview
```

```output
Promote top10 into base (derived ...):
  base changes:
    /stats/top_n: 2 -> 10
  top10 freezes at its current state (frozen_from: base); its outputs are left unchanged.
  No other live analysis changes.

(preview: nothing was changed)
```

The preview lists every analysis whose effective configuration or rules would change. Here only `base` does. `long_words` inherits from `base` too, but it's frozen, so it keeps `top_n: 3`. Any live child of `base` would be listed with each value it would inherit.

## When the parent changed too

Promote compares three values of each setting the child sets: the parent's value when the child was derived, the parent's value now, and the child's value. When both the parent and the child changed a setting since the derivation, to different values, that's a conflict.

To see one, suppose that while you tried `top10`, a colleague set `base` to keep four words. Change `config/base.yaml` so that it reads:

```yaml title="config/base.yaml"
# Analysis base: only the settings that differ from config/defaults.yaml.
stats:
  top_n: 4
```

Commit it:

```bash
git commit -qam "base: keep the top 4 words"
```

Now try to promote:

<!-- tutorial: fails -->
```bash
snakemolt promote top10
```

```output
snakemolt: Promote top10 into base (derived ...):
  base's effective configuration and rules do not change.
  top10 freezes at its current state (frozen_from: base); its outputs are left unchanged.
  Conflicts: base also changed these keys since top10 was derived (blocks the promotion):
    /stats/top_n: baseline 2, base now 4, top10 10
  No other live analysis changes.

Resolve these first, or pass --accept-conflicts to go ahead anyway.
```

Nothing changed. To resolve a conflict, edit one side so that both agree, or decide that the child wins. Here the child wins: ten words is the point of promoting. `--accept-conflicts` takes the child's value for every conflicting setting:

```bash
snakemolt promote top10 --accept-conflicts
```

```output
Promoted top10 into base; top10 is now frozen.
Promote top10 into base (derived ...):
  base changes:
    /stats/top_n: 4 -> 10
  top10 freezes at its current state (frozen_from: base); its outputs are left unchanged.
  Conflicts: base also changed these keys since top10 was derived (top10's value is taken):
    /stats/top_n: baseline 2, base now 4, top10 10
  No other live analysis changes.
To see what reruns: 'snakemake -n' in results/base.

Suggested commit (snakemolt never commits):
  git add config/base.yaml config/lineage/base.yaml config/lineage/top10.yaml config/top10.yaml && git commit -m 'Promote top10 into base'
```

## What changed

`base` now keeps ten words:

```bash
cat config/base.yaml
```

```output
# Analysis base: only the settings that differ from config/defaults.yaml.
stats:
  top_n: 10
```

And `top10` is frozen, like `long_words` in chapter 4:

```bash
snakemolt tree
```

```output
base  [last run succeeded]
├── long_words  [frozen, last run succeeded]
└── top10  [frozen, last run succeeded]
```

Commit the promotion:

```bash
git add config
git commit -qm "Promote top10 into base"
```

If `top10` had rule overrides, they would have moved too: its rule file moves to the end of `base`'s, and each rule it owns is renamed from `..._top10` to `..._base`.

Promote changes configuration only. It copies no outputs, so `base`'s results were still made with `top_n: 2`. Snakemake will notice the changed setting at the next run, and the next chapter shows how to see the difference yourself.

Next: [comparing analyses and tracing results](07-diff-and-trace.md).
