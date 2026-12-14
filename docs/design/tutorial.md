# Snakemolt tutorial: tested website, published with GitHub Actions

> **Approved 2026-12-14.** Changes made while building it:
> - Expected outputs are refreshed with `SNAKEMOLT_UPDATE_TUTORIAL=1 pytest tests/tutorial`, not a `--update-tutorial` flag. pytest only reads options from the top-level conftest, and an environment variable avoids touching it.
> - The site's dependencies are in `docs/requirements.txt`, not a `docs` extra in `pyproject.toml`. CI has its own `tutorial.yml` and leaves `ci.yml` alone. Both choices avoid editing files the template build was changing at the same time; they can be merged later.
> - One workflow file instead of two: `tutorial.yml` runs the tutorial on Ubuntu and macOS, builds the site, and deploys to Pages only from `main` once both runs pass, so a broken tutorial is never published.
> - `delete` already works, so chapter 4 covers it; `coming-soon.md` lists reuse, promote, diff/trace and docs.
> - **Page format (changed 2026-12-14, at Alessandro's request):** commands go in their own ```` ```bash ```` blocks, with no `$` prompt and a copy button, one command per block except `git add` + `git commit`. What a block prints goes in the ```` ```output ```` block right after it. Output blocks are labelled "Output", dimmed, and have no copy button (`docs/stylesheets/extra.css`). Each step starts with a sentence saying what it does. This replaces the ```` ```console ```` blocks of the plan, which mixed commands and output and couldn't be copied cleanly. (Pygments' console lexer also coloured output lines starting with `# ` as commands.)
> - The runner sets `LC_ALL=C` and its own Git identity and config, so output doesn't depend on the machine.

## Context

Alessandro and Ivan agreed that Snakemolt needs a tutorial. Its readers are **potential users who want to understand what the tool does**. It is not for thesis students (correction, 2026-12-14). The tutorial assumes readers already know Snakemake and Git and starts directly with Snakemolt. Readers run it on their own laptops (macOS or Linux; Windows through WSL). The paper will be rewritten from the tutorial later (`docs/design/paper-deltas.md`).

**Why GitHub Actions fits, and what it does here.** Actions is the plumbing, not the tutorial itself. It has two jobs:
1. On every push, run every command in the tutorial against the current code, so the tutorial can't silently go stale.
2. Publish the tutorial as a website on GitHub Pages.

Snakemolt is still changing (one commit; `reuse.py` uncommitted; `promote`, `diff`, `trace` and `docs` are wired into `cli.py`, but their modules `promote.py`, `diff.py` and `docs.py` don't exist yet). A tutorial that nothing executes would go stale within weeks.

**Approaches considered:**
- **Tested website (chosen):** Markdown chapters plus a pytest that runs them, built with MkDocs and published to Pages. Readers type real commands in their own terminal.
- **GitHub Classroom with autograded exercises:** built for graded courses. It doesn't suit potential users exploring the tool.
- **Notebooks (Jupyter or Quarto, shell cells):** Snakemake runs inside notebooks are awkward, and they teach a workflow nobody uses with Snakemolt.

## Design

**Running example.** The `snakemolt init --example` word-count project (`src/snakemolt/skeleton/example/`). It runs in seconds with only `awk` and `sort`, and needs no conda. That keeps CI fast and lets readers try it in a few minutes.

**Chapters** (`docs/tutorial/`). Each chapter shows one feature, and together they tell one story:
1. *Why Snakemolt*: several related analyses side by side, one shared workflow, and one working directory per analysis. Then installation (Python ≥ 3.11, pinned Snakemake 9.27.x).
2. *A project and a first analysis*: `init --example`, a tour of the layout, `new base`, `run base -c1`, the results and the run record in `.runs/`.
3. *Variants that follow their parent*: `derive base strict`, editing `config/strict.yaml`, `show-config` with the origin of each value, `tree`. Then change a default in `defaults.yaml` and watch the child follow it.
4. *Changing a rule for one analysis*: `override strict count_words`, editing the stub, running it.
5. *Freezing*: `freeze`, change the parent, show the child no longer follows, then `check`.
6. *Reusing results*: `derive --reuse-results --dry-run`, then reuse. Reflinks work on APFS (Mac). On Linux ext4 the reader falls back to `--copy`.
7. Later, as each command lands: `promote`, `diff`/`trace`, `docs`, `delete`. Until then their pages are marked "coming soon" and skipped by the test.

**Executable Markdown (the test format).**
- Commands and their expected output go in ```` ```console ```` blocks. Lines starting with `$ ` are run; the lines after them are the expected output; a `...` line matches any lines (timestamps, paths).
- When the reader has to edit a file, the chapter shows the whole file as ```` ```yaml title="config/strict.yaml" ````. The test writes that content to the file.
- `tests/tutorial/test_tutorial.py` runs all chapters in order in one temporary directory, each chapter building on the previous one. It reuses `run()`/`env()` from `tests/integration/conftest.py`.
- `pytest tests/tutorial --update-tutorial` rewrites the expected-output blocks from a real run, so maintaining them is cheap. Each rewrite is reviewed in the diff.

**Site.**
- A new `mkdocs.yml` at the Snakemolt repo root, using mkdocs-material. This is Snakemolt's own site, separate from `skeleton/base/mkdocs.yml`, which belongs to the projects Snakemolt generates.
- The site serves `docs/`, with `exclude_docs: design/` so the internal design notes stay private.
- New optional dependency group: `docs = ["mkdocs>=1.6", "mkdocs-material>=9"]`.

**GitHub Actions** (`.github/workflows/`):
- `tutorial.yml`, on push and PR. A matrix of `ubuntu-latest` and `macos-latest` runs `pip install -e .[test,docs]`, `pytest tests/tutorial`, and `mkdocs build --strict`.
- `pages.yml`, on push to `main`. Builds the site and deploys it with `actions/deploy-pages`.
- Prerequisite: push the repo to `github.com/molinerisLab/snakemolt`, the URL the skeleton README already uses. Pages needs a public repo, or a paid or education plan for the org. **Nothing is pushed or made public without your and Ivan's OK.**

## Steps

1. Correct the memory note: the audience is potential users, not thesis students. Copy this design into `docs/design/tutorial.md`.
2. Write the Markdown runner and test (`tests/tutorial/`), plus the `--update-tutorial` mode.
3. Write chapters 1–5 against the commands that work today, and run them locally.
4. Add `mkdocs.yml` and the `docs` dependency group, and check the site with `mkdocs serve`.
5. Write the two workflow files (written locally; they only run once the repo is on GitHub).
6. Write chapter 6 once `reuse.py` is committed. Chapter 7 grows as the remaining commands land.
7. Suggest a commit at the end of each step; commit only with your OK.

Before the lab meeting (probably 2026-12-16): the outline and chapters 1–3 running locally. The draft target is around 2026-12-24.

## Verification

- `pytest tests/tutorial` passes on this Mac. Breaking one command or one expected output makes it fail with a readable diff.
- `mkdocs build --strict` passes; `mkdocs serve` shows the site, with no `design/` pages.
- Once the repo is pushed: both CI jobs pass on Ubuntu and macOS, and the Pages URL serves the site.
- Alessandro Amaolo follows the tutorial on his own laptop from a clean install and reports what breaks.
