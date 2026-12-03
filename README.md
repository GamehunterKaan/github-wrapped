# github-wrapped

Your GitHub year as a shareable 1080×1920 image — generated locally, **including private repositories**.

Everything runs on your machine with your own `gh` login. Nothing is uploaded anywhere; the only network calls are to the GitHub API and your avatar.

<img src="example.png" alt="Example card with made-up data" width="360">

*Example with made-up data (`python wrapped.py --demo`).*

### Themes

Pick one with `--theme NAME`:

| `light` | `mono` | `ocean` | `sunset` |
|---|---|---|---|
| <img src="example-light.png" alt="Example card in the light theme" width="200"> | <img src="example-mono.png" alt="Example card in the mono theme" width="200"> | <img src="example-ocean.png" alt="Example card in the ocean theme" width="200"> | <img src="example-sunset.png" alt="Example card in the sunset theme" width="200"> |

## What's on the card

| Tile | Source |
|---|---|
| Contributions | Your contribution calendar total for the year (commits, PRs, issues, reviews — public and private) |
| Monthly bars, best month, best day, streak, heatmap | The same calendar, day by day |
| Stars | Stars on repos you own (no forks) + repos owned by others (e.g. your orgs) you committed to that year |
| Languages | Your commits that year, each repo's commits split by its language byte share |
| Commits | Commits GitHub attributes to you that year, plus your commits in `--repo` clones |
| Lines of code / tests / docs / data / config | Lines added in your non-merge commits, sorted per file: source files (test files by path, e.g. `tests/`, `*_test.go`, `*.spec.ts`), docs (`.md`, `.txt`, …), data (`.json`, `.csv`, …) and config (`.yml`, `.toml`, `Dockerfile`, …). Lockfiles, vendored, minified and binary files don't count. GitHub repos: default branch; clones: all branches |
| Top repo (header pill) | The repo you committed to most that year. Public repos only unless you pass `--private-top-repo` |
| Peak hour | The hour of day you commit most. Clones use each commit's own timezone; GitHub commits are shown in your computer's timezone |
| Power level | Contributions: 0 Warming Up · 250 Regular · 750 Grinder · 1,500 Machine · 3,000 Unstoppable |

## Setup

Requires Python 3.10+ and the [GitHub CLI](https://cli.github.com/).

```sh
gh auth login            # needs the `repo` scope for private repos
pip install -r requirements.txt
```

## Usage

```sh
python wrapped.py                 # current year -> wrapped-<year>.png + data.json
python wrapped.py 2025            # a specific year
python wrapped.py --render-only   # redraw from the saved data.json, no API calls
python wrapped.py --demo          # made-up data -> example.png
```

| Option | Effect |
|---|---|
| `--repo PATH` | Count a local clone (see below). Repeatable |
| `--author EMAIL` | Commit email that is you, for `--repo` clones. Repeatable |
| `--private-top-repo` | Allow a private repo's name in the top repo pill. Off by default, since the image is meant to be shared |
| `--square` | 1:1 image (1080×1080, saved as `wrapped-<year>-square.png`) instead of 9:16. Same stats, without the streak squares |
| `--theme NAME` | Color theme: `neon` (default), `light`, `mono`, `ocean`, `sunset`. Other themes add their name to the file name, e.g. `wrapped-<year>-ocean.png` |
| `--render-only` | Redraw from `data.json` without fetching |
| `--demo` | Render made-up data to `example.png` (`example-<theme>.png` with `--theme`) |

### Private organization repos

GitHub often reports contributions to private org repos only as an anonymous count ("restricted contributions"), so they show up in your totals but not in the language split. Point the script at your local clones to attribute them:

```sh
python wrapped.py --repo ~/code/org-repo-a --repo ~/code/org-repo-b
```

Commits are matched by each clone's `git config user.email`. If you've committed under other emails, list them all:

```sh
python wrapped.py --repo ~/code/org-repo-a --author me@work.com --author me@home.com
```

Clones of repos GitHub already reports by name are skipped, so nothing is counted twice. Local commits feed commits, line counts, the language split and stars (if the repo is someone else's); the contribution total already includes them.

## Notes

- Line counts need one API request per commit (run 8 at a time), so the first run of a busy year takes a minute or two. Commit file lists are cached in `.cache/`, so later runs only fetch new commits. GitHub's API lists at most 3,000 files per commit; files beyond that aren't counted.
- `data.json`, `wrapped-*.png` and `.cache/` contain your private stats and are git-ignored.
- Fonts: uses Arial Black / Arial Bold / Consolas Bold when available, falling back to Menlo or DejaVu on macOS and Linux.
- If your org enforces SSO, authorize the GitHub CLI for it (`gh auth refresh`) or its private repos may be missing entirely.

## License

MIT
