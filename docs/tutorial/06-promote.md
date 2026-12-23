---
chapter: 6
---

# 6. Promoting a variant into an ancestor

Variants are often experiments. Snakemolt supports two promotion modes:

- **Full promotion** (`snakemolt promote <child>`, with no selectors): moves all of a child's changes into its immediate parent and freezes the child.
- **Selective promotion** (`snakemolt promote <child> --config <setting>`, with optional `--to <ancestor>`): transfers only the chosen settings to a strict live ancestor while keeping the source live and everything else private.

## Full promotion (into the immediate parent)

Say ten words turn out to be the better summary, and from now on `base` and everything that follows it should keep ten. You could edit `config/base.yaml` by hand. Full `promote` does it for you, and does more:

- it moves exactly what the child changed into the parent: settings, transferable private rule changes and managed scripts;
- it checks each setting against what the parent changed since the child was derived, so the child doesn't silently undo a change to the parent;
- it freezes the child, so its existing results stay explained by its own configuration.

## Preview

See what promoting `top10` would change, without changing anything:

```bash { .copy title="Run in terminal" }
snakemolt promote top10 --preview
```

```output title="Expected output"
Promote top10 into base (derived ...):
  base changes:
    /stats/top_n: 2 -> 10
  top10 freezes at its current state (frozen_from: base); its outputs are left unchanged.
  No other live analysis changes.

(preview: nothing was changed)
```

The preview lists every analysis whose effective configuration or rules would change. Here only `base` does. `long_words` inherits from `base` too, but it's frozen, so it keeps `top_n: 3`. Any live child of `base` would be listed with each value it would inherit.

## When the parent changed too

Promote compares three values of each setting the child sets: the parent's value when the child was derived, the parent's value now, and the child's value. If the child has already sent a setting up with [selective promotion](#selective-promotion), the value it sent replaces the first one. When both the parent and the child changed a setting since the derivation, to different values, that's a conflict.

To see one, suppose that while you tried `top10`, a colleague set `base` to keep four words. Change `config/base.yaml` so that it reads:

```yaml { .copy title="config/base.yaml" }
# Analysis base: only the settings that differ from config/defaults.yaml.
stats:
  top_n: 4
```

Commit it:

```bash { .copy title="Run in terminal" }
git commit -qam "base: keep the top 4 words"
```

Now try to promote:

<!-- tutorial: fails -->
```bash { .copy title="Run in terminal" }
snakemolt promote top10
```

```output title="Expected output"
snakemolt: Promote top10 into base (derived ...):
  base's effective configuration, rules and scripts do not change.
  top10 freezes at its current state (frozen_from: base); its outputs are left unchanged.
  Conflicts: base also changed these keys since top10 was derived (blocks the promotion):
    /stats/top_n: baseline 2, base now 4, top10 10
  No other live analysis changes.

Resolve these first, or pass --accept-conflicts to go ahead anyway.
```

Nothing changed. To resolve a conflict, edit one side so that both agree, or decide that the child wins. Here the child wins: ten words is the point of promoting. `--accept-conflicts` takes the child's value for every conflicting setting:

```bash { .copy title="Run in terminal" }
snakemolt promote top10 --accept-conflicts
```

```output title="Expected output"
Promoted top10 into base; top10 is now frozen.
Promote top10 into base (derived ...):
  base changes:
    /stats/top_n: 4 -> 10
  top10 freezes at its current state (frozen_from: base); its outputs are left unchanged.
  Conflicts: base also changed these keys since top10 was derived (top10's value is taken):
    /stats/top_n: baseline 2, base now 4, top10 10
  No other live analysis changes.
To see what reruns: 'snakemake -n' in results/base.

Suggested commit (or 'snakemolt save -m MESSAGE' to commit every change):
  git add config/base.yaml config/lineage/base.yaml config/lineage/top10.yaml config/top10.yaml && git commit -m 'Promote top10 into base'
```

## What changed

`base` now keeps ten words:

```bash { .copy title="Run in terminal" }
cat config/base.yaml
```

```output title="Expected output"
# Analysis base: only the settings that differ from config/defaults.yaml.
stats:
  top_n: 10
```

And `top10` is frozen, like `long_words` in chapter 4:

```bash { .copy title="Run in terminal" }
snakemolt tree
```

```output title="Expected output"
base  [last run succeeded]
├── long_words  [frozen, last run succeeded]
└── top10  [frozen, last run succeeded]
```

Commit the promotion:

```bash { .copy title="Run in terminal" }
git add config
git commit -qm "Promote top10 into base"
```

For a transferable private rule, full promotion appends its definition to the parent’s rule file and gives it the parent’s suffix. If the child extends a version the parent already owns, the preview identifies the two overlapping `with:` blocks. Merge the changes into the parent's block, remove the redundant child block and commit your edit before previewing again. The conflict flag handles competing values and certain descendant overrides. It cannot combine two rule bodies.

Promote changes definitions and lineage only. It copies no outputs, so `base`'s results were still made with `top_n: 2`. Snakemake will notice the changed setting at the next run, and the next chapter shows how to see the difference yourself.

## Selective promotion (keep the source live) {#selective-promotion}

Often a grandchild variant `C` holds both private experiments (a smaller sample subset, an extra plotting rule) and one reviewed setting that belongs back in `B` or root `A`. Name that setting with `--config POINTER` to enter selective mode. Repeat the option to move several settings together.

A pointer is a JSON Pointer to one scalar, `null` or whole list that `C` sets itself, such as `/stats/top_n`. Escape `/` as `~1` and `~` as `~0` inside a key. List indices, mappings and the reserved keys `parent` and `frozen_from` are rejected.

Use `--to <ancestor>` to target any strict live ancestor (default: immediate parent). `--to` alone and `--accept-conflicts` are refused in selective mode. A local value that already equals the target is reported as redundant and preserved as a local pin.

### Three-generation worked example

To keep the main `demo` project unchanged for chapter 7, start a fresh example project next to it:

```bash { .copy title="Run in terminal" }
cd ..
snakemolt init family --example
cd family
git add -A
git commit -qm "Snakemolt project skeleton"
snakemolt new A
git add config/A.yaml
git commit -qm "New analysis A"
snakemolt derive A B
git add config
git commit -qm "Derive B from A"
snakemolt derive B C
git add config
git commit -qm "Derive C from B"
```

`C` tries one sample and a private `plot_C` rule. It also sets a shorter summary that you want to send back to `A`, and a minimum word length that will suit `B`:

```yaml { .copy title="config/C.yaml" }
parent: B
# Settings of C that differ from B:
samples: [s1]
count:
  min_length: 4
stats:
  top_n: 3
```

```python { .copy title="workflow/rules/C.smk" }
#: @module: Rule overrides of analysis C.

#:
#: @summary: Private diagnostic output for C
#:
rule plot_C:
    output: "results/plot.txt"
    shell: "echo private > {output}"
```

Commit `C`'s changes, then preview sending only `/stats/top_n` directly to `A`:

```bash { .copy title="Run in terminal" }
git add config workflow
git commit -qm "C: private experiment and shorter summary"
snakemolt promote C --to A --config /stats/top_n --preview
```

```output title="Expected output"
Selective promotion  C -> A
Move                 /stats/top_n: 5 -> 3
Adopt correction     A, B
Keep correction      C (now inherits through B)
Keep private in C    /samples, /count/min_length, plot_C
Source after apply   C remains live, parent B
...
Conflicts            none
...
Preview only         no files changed
```

Apply the selective promotion and commit the changed paths:

```bash { .copy title="Run in terminal" }
snakemolt promote C --to A --config /stats/top_n
```

```output title="Expected output"
Selectively promoted 1 item(s) from C into A; C remains live (parent B).
...
```

```bash { .copy title="Run in terminal" }
git add config
git commit -qm "Promote the shorter summary from C to A"
snakemolt check
```

```output title="Expected output"
All analyses resolve, validate and agree with their lineage.
```

The minimum word length is useful to `B`, while the one-sample restriction and the plot should stay in `C`. With no `--to`, the target is the immediate parent:

```bash { .copy title="Run in terminal" }
snakemolt promote C --config /count/min_length
```

```output title="Expected output"
Selectively promoted 1 item(s) from C into B; C remains live (parent B).
...
```

`C` is still live, and each setting shows where it now comes from:

```bash { .copy title="Run in terminal" }
git add config
git commit -qm "Share the minimum length with B"
snakemolt show-config C
```

```output title="Expected output"
# C: live, parent B; chain: A > B > C
data_dir: ../../data  # defaults
samples: [s1]  # this analysis
count:
  min_length: 4  # inherited from B
stats:
  top_n: 3  # inherited from A
```

Run `B` to see both settings at work:

```bash { .copy title="Run in terminal" }
snakemolt run B -c1
```

```bash { .copy title="Run in terminal" }
cat results/B/results/stats/top_words.tsv
```

```output title="Expected output"
word	count
skin	4
rules	3
snake	3
```

### Move one rule or script

Selective promotion moves settings only. Full promotion moves a child's rules and private scripts together with its settings. To send a single rule override up while the child stays live, edit the two rule files:

1. Cut the rule, and any constant or helper it uses, from `workflow/rules/C.smk`.
2. Paste it into `workflow/rules/B.smk` and change the suffix of its name from `_C` to `_B`. Rename a constant or helper whose name `B` already uses.
3. Run `snakemolt restore` to add any missing link, then `snakemolt check`, and look at `snakemolt run B -n` before you commit.

For a private script, run `snakemolt override B <rule> --script`, then replace the content of the new file with `C`'s version.

Return to the original `demo` project, where `top10` was fully promoted.

```bash { .copy title="Run in terminal" }
cd ../demo
```

Next: [comparing analyses and tracing results](07-diff-and-trace.md).
