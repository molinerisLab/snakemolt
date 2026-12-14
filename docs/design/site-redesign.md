# README and tutorial-site redesign (short design, 2026-12-14)

Approved by Alessandro on 2026-12-14 ("Yes, run with it").

## Intent

A potential user who lands on the GitHub repo or on the tutorial site (https://warrok97ao.github.io/snakemolt/) should see within a minute what Snakemolt does, and want to try it. Today the repo has no README (GitHub shows only the file list), and the site has MkDocs Material's stock look: the default blue-grey header and a home page that is one long bullet list.

- **Goals:** a README that pitches the tool; a landing page that shows the idea (a tree of analyses) before any text; a look of its own; tutorial pages where a command and its output read as one unit.
- **Non-goals:** new tutorial content; documenting every command; a versioned site.
- **Anti-goals:** anything that stops the tutorial pages being the tested source. They stay plain Markdown that `tests/tutorial/mdrun.py` runs, and no example on the landing page or in the README may show output that Snakemolt doesn't print.

## Approaches

1. **Keep MkDocs Material and customise it** (chosen): a palette and logo, a landing page written in Markdown with the sidebars hidden, CSS for terminal cards, and small template blocks for the version bar and chapter progress. The tutorial tests and the CI workflow don't change. Material reaches end of life in May 2027; its successor, Zensical, reads the same `mkdocs.yml`.
2. **A hand-written landing page next to the MkDocs tutorial**: full freedom for the home page, but two styles to keep in step, and the GitHub Pages build has to merge two outputs.
3. **Switch to another generator (Docusaurus, Astro Starlight)**: a fresh look, but the Markdown runner, the CI workflow and the site config would all be redone, for a tutorial of four chapters.

## Design

- **Look:** a custom primary colour (deep green) with light and dark schemes; a logo and favicon showing a tree of three analyses; an announcement bar at the top of every page saying the version and that Snakemolt is in early development.
- **Landing page** (`docs/index.md`, sidebars hidden, so its examples stay in Markdown where a test can check them):
  - a hero with the headline, two buttons (Start the tutorial, GitHub), and a terminal card showing `snakemolt tree` with its real output from chapter 4;
  - four feature cards (Variants, Rule overrides, Freeze, Run records), each one line and a link to its chapter;
  - the current "Why" text, shortened, below the cards.
- **Tutorial pages:**
  - a `bash` block and the `output` block right after it render as one terminal-style card: the command on a dark bar, its output underneath. The command keeps its copy button; the output has none.
  - "Chapter N of 4" above each chapter title, from a `chapter:` front-matter key.
  - Previous/Next links at the bottom (Material's `navigation.footer`, already on).
- **README** (repo root): the headline, the tree picture, a short example (commands from the tutorial), install, a link to the site, and a note that it's early (0.1). No license section until a license is chosen: `pyproject.toml` says MIT, but the repo has no LICENSE file.

## Calls made by the builder (Claude)

- Version shown in an announcement bar rather than inside the header itself (Material shows a version in the header only with its `mike` versioning tool).
- Colour, logo drawing and fonts.
- Where the "Why" text goes on the landing page.
