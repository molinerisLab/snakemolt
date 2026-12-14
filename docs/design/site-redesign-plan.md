# README and site redesign: implementation plan

> For agentic workers: implement task by task; steps use checkboxes.

**Goal:** a README for the repo and a site with its own look, a landing page and terminal-style command cards.

**Architecture:** stay on MkDocs Material. Styling in `docs/stylesheets/extra.css`; two template blocks in `overrides/main.html` (announcement bar, chapter line); a build hook `overrides/hooks.py` that reads the version and counts the chapters; the landing page is Markdown (`docs/index.md`, hidden sidebars, grid cards).

**Tech stack:** MkDocs 1.6, mkdocs-material 9.5–9.x, pymdownx (`md_in_html`, `emoji`), pytest.

**Spec:** `docs/design/site-redesign.md`

## Global constraints

- Tutorial pages stay the tested source: `pytest tests/tutorial` must keep passing, and `tests/tutorial/mdrun.py` is not changed.
- No example on the landing page or in the README shows a command or output that the tutorial doesn't run and check.
- `mkdocs build --strict` passes, with `docs/requirements.txt` unchanged.
- Nothing under `docs/design/` is published.

## Review focus

1. Landing-page or README example drifts from what Snakemolt prints: a test compares them with the tutorial (Task 2).
2. Version in the announcement bar drifts from `snakemolt.__version__`: read at build time by the hook (Task 1).
3. "Chapter N of M" wrong after a chapter is added: M counted by the hook from `docs/tutorial/[0-9][0-9]-*.md` (Task 1).
4. Copy button on a terminal card picks up the `$` prompt or the output: prompt drawn with CSS `::before`, output block has no button; checked in the browser (Task 3).
5. Dark-on-dark text in the terminal cards in the light scheme: code colours set inside the card; checked in both schemes (Task 3).

---

### Task 1: Theme, logo, version bar, chapter line

**Files:** create `docs/assets/logo.svg`, `overrides/main.html`, `overrides/hooks.py`; modify `mkdocs.yml`, `docs/stylesheets/extra.css`, the front matter of `docs/tutorial/01-…04-*.md`.

- [ ] `overrides/hooks.py`: `on_config(config) -> config` sets `config.extra["version"]` (regex on `src/snakemolt/__init__.py`) and `config.extra["chapters"]` (count of `docs/tutorial/[0-9][0-9]-*.md`).
- [ ] `overrides/main.html` extends `base.html`: `announce` block "Snakemolt {{ version }} · early development: commands may still change."; `content` block prints "Chapter {{ page.meta.chapter }} of {{ config.extra.chapters }}" above the page when the page has `chapter:`.
- [ ] `mkdocs.yml`: `custom_dir: overrides`, `hooks: [overrides/hooks.py]`, `logo`/`favicon: assets/logo.svg`, palette `primary: custom`, `accent: custom`; `md_in_html`, `pymdownx.emoji` (Material icons).
- [ ] Chapters 1–4 get front matter `chapter: N`.
- [ ] Verify: `mkdocs build --strict` passes; built `tutorial/02-variants/index.html` contains "Chapter 2 of 4"; every page contains "Snakemolt 0.1.0.dev0".

### Task 2: Landing page and the examples test

**Files:** rewrite `docs/index.md`; create `tests/tutorial/test_examples.py`.

- [ ] Test `test_examples_come_from_the_tutorial[README.md|docs/index.md]`: every command in a `bash` block of the file is a command the tutorial runs (`mdrun.parse` over `mdrun.pages("docs/tutorial")`); every `output`/`text` block equals an output block of the tutorial. Fails first (README missing; index.md has no blocks → add an assertion that at least one block is checked).
- [ ] `docs/index.md`: `hide: [navigation, toc]`; hero (headline, one sentence, buttons Start the tutorial and GitHub, terminal card `snakemolt tree` with chapter 4's output); four grid cards (Variants → ch. 2, Rule overrides → ch. 3, Freeze → ch. 4, Run records → ch. 1); the "Why" text, shortened.
- [ ] Verify: the test passes for `docs/index.md`; `mkdocs build --strict`.

### Task 3: Terminal cards

**Files:** `docs/stylesheets/extra.css`; `mkdocs.yml` (`pymdownx.highlight: line_spans: __span`).

- [ ] A `bash` block is a dark card with a `$` prompt per line (CSS `::before`, `user-select: none`); the `output` block right after it joins the same card, dimmer, no copy button. Code colours are set inside the card so both schemes read well.
- [ ] Verify in the browser, light and dark, desktop and mobile: copying a command gives the command only.

### Task 4: README

**Files:** create `README.md`.

- [ ] Headline, logo, link to the site, status (0.1, early), the tree, a short example made only of tutorial commands, install (from `docs/tutorial/index.md`), what's tested. No license section (none chosen; flag to the user).
- [ ] Verify: `test_examples_come_from_the_tutorial[README.md]` passes; GitHub-flavoured rendering checked by eye.

### Task 5: Whole check

- [ ] `pytest tests/tutorial` (tutorial, runner unit tests, examples test) and `mkdocs build --strict`.
- [ ] Browser: landing page, one chapter, light and dark, 1280 px and mobile width.
- [ ] Commit only with Alessandro's OK.
