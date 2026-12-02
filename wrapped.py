"""GitHub Wrapped, locally: pulls your year (public + private) through the `gh` CLI and renders wrapped.png.

Usage: python wrapped.py [year] [--repo PATH ...] [--author EMAIL ...]
  --repo    local clones of private repos GitHub only reports as anonymous ("restricted") contributions;
            their commits are attributed to languages from the clone itself.
  --author  commit emails that are you (default: each clone's git user.email).
Needs: `gh auth login` (repo scope) and Pillow.
"""
import argparse
import io
import json
import subprocess
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).parent
_args = argparse.ArgumentParser()
_args.add_argument("year", nargs="?", type=int, default=date.today().year)
_args.add_argument("--repo", action="append", default=[])
_args.add_argument("--author", action="append", default=[])
ARGS = _args.parse_args()
YEAR = ARGS.year

# Extension -> GitHub language name, for local clones (programming/markup only, like GitHub's language bar).
EXT_LANG = {
    ".py": "Python", ".js": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript", ".jsx": "JavaScript",
    ".ts": "TypeScript", ".tsx": "TypeScript", ".html": "HTML", ".css": "CSS", ".scss": "SCSS",
    ".c": "C", ".h": "C", ".cpp": "C++", ".cc": "C++", ".hpp": "C++", ".cs": "C#", ".go": "Go",
    ".rs": "Rust", ".java": "Java", ".kt": "Kotlin", ".swift": "Swift", ".rb": "Ruby", ".php": "PHP",
    ".sh": "Shell", ".bash": "Shell", ".ps1": "PowerShell", ".psm1": "PowerShell", ".lua": "Lua",
    ".dart": "Dart", ".vue": "Vue", ".svelte": "Svelte", ".tf": "HCL", ".proto": "Protocol Buffer",
    ".m": "Objective-C", ".mm": "Objective-C++", ".zig": "Zig",
}
VENDORED = ("node_modules/", "vendor/", "dist/", "build/", "third_party/", "target/")
LOCKFILES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Cargo.lock", "go.sum", "poetry.lock", "uv.lock"}
# Line categories (lines added per file). Files matching none of them (images, lockfiles, vendored, unknown) don't count.
CATEGORIES = ("code", "tests", "docs", "data", "config")
DOC_EXT = {".md", ".mdx", ".rst", ".txt", ".adoc"}
DATA_EXT = {".json", ".jsonl", ".ndjson", ".csv", ".tsv", ".xml", ".sql", ".geojson"}
CONFIG_EXT = {".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".env", ".properties"}
CONFIG_NAMES = {"package.json", "tsconfig.json", "composer.json", "Dockerfile", "Makefile", ".gitignore", ".dockerignore", ".editorconfig"}
TEST_MARKERS = ("/test/", "/tests/", "/__tests__/", "/spec/", "_test.", ".test.", ".spec.", "/test_")


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, encoding="utf-8", check=True).stdout


def generated(path):
    return ".min." in path or Path(path).name in LOCKFILES or any(f"/{v}" in f"/{path}" for v in VENDORED)


def category(path):
    p, name, ext = f"/{path.lower()}", Path(path).name, Path(path).suffix.lower()
    if generated(path):
        return None
    if name in CONFIG_NAMES or ext in CONFIG_EXT:
        return "config"
    if ext in EXT_LANG:
        return "tests" if any(m in p for m in TEST_MARKERS) else "code"
    if ext in DOC_EXT or name.upper() in {"LICENSE", "README", "CHANGELOG"}:
        return "docs"
    if ext in DATA_EXT:
        return "data"
    return None


def scan_local(repo, authors):
    """Your commits and lines added per category in `repo` this year, and the clone's language byte share at HEAD."""
    log = git(repo, "log", "--all", "--no-merges", f"--since={YEAR}-01-01", f"--until={YEAR + 1}-01-01", "--format=%x00%ae", "--numstat")
    commits, lines = 0, dict.fromkeys(CATEGORIES, 0)
    for entry in log.split("\0")[1:]:
        email, *stats = entry.strip().splitlines()
        if email.lower() not in authors:
            continue
        commits += 1
        for stat in filter(None, stats):  # git puts a blank line between header and numstat
            added, _, path = stat.split("\t", 2)
            cat = category(path)
            if added != "-" and cat:  # "-" = binary file
                lines[cat] += int(added)
    sizes = {}
    for line in git(repo, "ls-tree", "-r", "-l", "HEAD").splitlines():
        meta, path = line.split("\t", 1)
        lang = EXT_LANG.get(Path(path).suffix.lower())
        if lang and meta.split()[3] != "-" and not generated(path):
            sizes[lang] = sizes.get(lang, 0) + int(meta.split()[3])
    remote = git(repo, "remote", "get-url", "origin").strip().removesuffix(".git").split("github.com/")[-1]
    return remote, commits, lines, sizes


# ---------------------------------------------------------------- data

def gql(query, **variables):
    args = ["gh", "api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        if v is not None:
            args += ["-F", f"{k}={v}"]
    res = json.loads(subprocess.run(args, capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    if "errors" in res:
        raise RuntimeError(res["errors"])
    return res["data"]


def fetch():
    start = f"{YEAR}-01-01T00:00:00Z"
    end = min(datetime.now(timezone.utc), datetime(YEAR + 1, 1, 1, tzinfo=timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    v = gql(
        """query($from: DateTime!, $to: DateTime!) { viewer {
          id login avatarUrl
          contributionsCollection(from: $from, to: $to) {
            totalCommitContributions restrictedContributionsCount
            commitContributionsByRepository(maxRepositories: 100) {
              repository { nameWithOwner isPrivate stargazerCount languages(first: 10) { edges { size node { name } } } }
              contributions { totalCount }
            }
            contributionCalendar { totalContributions weeks { contributionDays { date contributionCount } } }
          } } }""",
        **{"from": start, "to": end},
    )["viewer"]
    cc = v["contributionsCollection"]

    stars, owned, owned_private, after = 0, 0, 0, None
    while True:
        r = gql(
            """query($after: String) { viewer { repositories(first: 100, after: $after, ownerAffiliations: OWNER, isFork: false) {
              pageInfo { hasNextPage endCursor } nodes { isPrivate stargazerCount } } } }""",
            after=after,
        )["viewer"]["repositories"]
        for n in r["nodes"]:
            stars += n["stargazerCount"]
            owned += 1
            owned_private += n["isPrivate"]
        if not r["pageInfo"]["hasNextPage"]:
            break
        after = r["pageInfo"]["endCursor"]

    days = [d for w in cc["contributionCalendar"]["weeks"] for d in w["contributionDays"] if d["date"].startswith(str(YEAR))]
    months, weekdays, streak, run = [0] * 12, [0] * 7, 0, 0
    for d in days:
        dt = date.fromisoformat(d["date"])
        months[dt.month - 1] += d["contributionCount"]
        weekdays[dt.weekday()] += d["contributionCount"]
        run = run + 1 if d["contributionCount"] else 0
        streak = max(streak, run)

    # Languages weighted by this year's commits: each repo's commits split by its language byte share.
    langs = {}
    for r in cc["commitContributionsByRepository"]:
        edges = r["repository"]["languages"]["edges"]
        total = sum(e["size"] for e in edges)
        for e in edges:
            langs[e["node"]["name"]] = langs.get(e["node"]["name"], 0) + r["contributions"]["totalCount"] * e["size"] / total

    # Local clones: only repos GitHub didn't already attribute (otherwise they'd be counted twice).
    seen = {r["repository"]["nameWithOwner"].lower() for r in cc["commitContributionsByRepository"]}
    local = []
    for repo in ARGS.repo:
        authors = {a.lower() for a in ARGS.author} or {git(repo, "config", "user.email").strip().lower()}
        name, commits, lines, sizes = scan_local(repo, authors)
        if name.lower() in seen:
            print(f"skip {repo}: GitHub already reports {name}")
            continue
        total = sum(sizes.values()) or 1
        for lang, size in sizes.items():
            langs[lang] = langs.get(lang, 0) + commits * size / total
        local.append({"repo": name, "commits": commits, "lines": lines})

    # Lines in repos GitHub reports: your non-merge commits on each default branch, split per file over REST
    # (GraphQL only gives a commit's total). Fetched in parallel; one request per commit.
    lines = dict.fromkeys(CATEGORIES, 0)
    for l in local:
        for cat, n in l["lines"].items():
            lines[cat] += n
    shas = []
    for r in cc["commitContributionsByRepository"]:
        owner, name = r["repository"]["nameWithOwner"].split("/")
        after = None
        while True:
            ref = gql(
                """query($o: String!, $n: String!, $id: ID!, $since: GitTimestamp!, $until: GitTimestamp!, $after: String) {
                  repository(owner: $o, name: $n) { defaultBranchRef { target { ... on Commit {
                    history(first: 100, after: $after, author: {id: $id}, since: $since, until: $until) {
                      pageInfo { hasNextPage endCursor } nodes { oid parents { totalCount } } } } } } } }""",
                o=owner, n=name, id=v["id"], since=start, until=end, after=after,
            )["repository"]["defaultBranchRef"]
            if not ref:
                break
            h = ref["target"]["history"]
            # Merge commits are skipped: mostly other people's work.
            shas += [f"repos/{owner}/{name}/commits/{c['oid']}" for c in h["nodes"] if c["parents"]["totalCount"] == 1]
            if not h["pageInfo"]["hasNextPage"]:
                break
            after = h["pageInfo"]["endCursor"]

    def commit_files(url):  # paginated: GitHub returns at most 300 files per page
        out = subprocess.run(["gh", "api", "--paginate", url, "--jq", '.files[] | "\\(.additions)\\t\\(.filename)"'],
                             capture_output=True, text=True, encoding="utf-8", check=True).stdout
        return [line.split("\t", 1) for line in out.splitlines()]

    with ThreadPoolExecutor(8) as pool:
        for files in pool.map(commit_files, shas):
            for added, path in files:
                cat = category(path)
                if cat:
                    lines[cat] += int(added)

    # Stars also include repos owned by others (e.g. your orgs) that you committed to this year.
    committed = {r["repository"]["nameWithOwner"]: r["repository"]["stargazerCount"] for r in cc["commitContributionsByRepository"]}
    for l in local:
        if l["commits"]:
            owner, name = l["repo"].split("/")
            committed[l["repo"]] = gql(
                "query($o: String!, $n: String!) { repository(owner: $o, name: $n) { stargazerCount } }", o=owner, n=name
            )["repository"]["stargazerCount"]
    org_stars = {n: s for n, s in committed.items() if not n.lower().startswith(v["login"].lower() + "/")}
    stars += sum(org_stars.values())
    lang_total = sum(langs.values()) or 1
    languages = [(n, round(100 * c / lang_total)) for n, c in sorted(langs.items(), key=lambda x: -x[1])[:5]]

    return {
        "year": YEAR,
        "login": v["login"],
        "avatarUrl": v["avatarUrl"],
        "contributions": cc["contributionCalendar"]["totalContributions"],
        "commits": cc["totalCommitContributions"],
        "privateCommits": sum(r["contributions"]["totalCount"] for r in cc["commitContributionsByRepository"] if r["repository"]["isPrivate"]),
        "restricted": cc["restrictedContributionsCount"],
        "localRepos": local,  # these commits are already inside "restricted"; not in the calendar twice
        "commitsAuthored": cc["totalCommitContributions"] + sum(l["commits"] for l in local),
        "lines": lines,  # lines added per category
        "stars": stars,
        "orgStars": org_stars,  # included in "stars"
        "reposOwned": owned,
        "privateReposOwned": owned_private,
        "longestStreak": streak,
        "months": months,
        "bestMonth": months.index(max(months)),
        "bestWeekday": weekdays.index(max(weekdays)),  # 0 = Monday
        "languages": languages,
        "days": [d["contributionCount"] for d in days],
    }


# ---------------------------------------------------------------- render

W, H = 1080, 1920
BG, INK, PAPER = "#0b0b0b", "#0b0b0b", "#f4f1ea"
LIME, PINK, LAVENDER, ORANGE, BLUE = "#d4ff3a", "#ff4fb4", "#c8b6ff", "#ff6b1f", "#3340ff"
PALETTE = [LIME, PINK, LAVENDER, ORANGE, BLUE]
# Font candidates per role, first found wins (Pillow searches the OS font folders: Windows, macOS, Linux).
DISPLAY = ("ariblk.ttf", "Arial Black.ttf", "DejaVuSans-Bold.ttf")
BOLD = ("arialbd.ttf", "Arial Bold.ttf", "DejaVuSans-Bold.ttf")
MONO = ("consolab.ttf", "Menlo.ttc", "DejaVuSansMono-Bold.ttf")
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
# Tier by total contributions (explicit thresholds, not a ranking against other users).
TIERS = [(0, "Warming Up"), (250, "Regular"), (750, "Grinder"), (1500, "Machine"), (3000, "Unstoppable")]


def font(candidates, size):
    for name in candidates:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    raise SystemExit(f"None of these fonts are installed: {', '.join(candidates)}")


def fit(draw, text, path, size, max_w):
    while size > 10 and draw.textlength(text, font=font(path, size)) > max_w:
        size -= 2
    return font(path, size)


def compact(n):
    return f"{n / 1e6:.1f}M" if n >= 1_000_000 else f"{n / 1e3:.0f}K" if n >= 100_000 else f"{n:,}"


def spaced(draw, xy, text, f, fill, spacing=6):
    x, y = xy
    for ch in text:
        draw.text((x, y), ch, font=f, fill=fill)
        x += draw.textlength(ch, font=f) + spacing


def avatar(url, size):
    try:
        img = Image.open(io.BytesIO(urllib.request.urlopen(f"{url}&s={size}", timeout=10).read())).convert("RGB")
    except OSError:
        img = Image.new("RGB", (size, size), "#333")
    img = img.resize((size, size))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size, size), 44, fill=255)
    return img, mask


def render(d):
    im = Image.new("RGB", (W, H), BG)
    dr = ImageDraw.Draw(im)
    label = font(MONO, 30)

    # Header
    img, mask = avatar(d["avatarUrl"], 263)
    im.paste(img, (45, 45), mask)
    dr.text((345, 180), f"My {d['year']}", font=font(DISPLAY, 104), fill=PAPER, anchor="ls")
    handle = f"@{d['login']}"
    hf = fit(dr, handle, MONO, 40, 380)
    dr.text((345, 213), handle, font=hf, fill=PAPER)
    pill = f"{d['reposOwned']} repos"
    px = 345 + dr.textlength(handle, font=hf) + 28
    pw = dr.textlength(pill, font=label) + 52
    dr.rounded_rectangle((px, 203, px + pw, 263), 30, fill=PAPER)
    dr.text((px + 26, 216), pill, font=label, fill=INK)

    # Contributions tile with monthly bars
    dr.rounded_rectangle((45, 335, 602, 740), 44, fill=LIME)
    spaced(dr, (82, 372), "CONTRIBUTIONS", label, INK)
    dr.text((82, 580), f"{d['contributions']:,}", font=fit(dr, f"{d['contributions']:,}", DISPLAY, 150, 480), fill=INK, anchor="ls")
    peak = max(d["months"]) or 1
    for i, m in enumerate(d["months"]):
        x0 = 82 + i * 41
        h = max(8, round(80 * m / peak))
        dr.rounded_rectangle((x0, 706 - h, x0 + 32, 706), 6, fill=INK if i == d["bestMonth"] else "#8fae1f")

    # Streak tile
    dr.rounded_rectangle((628, 335, 1038, 740), 44, fill=PINK)
    spaced(dr, (667, 372), "STREAK", label, INK)
    dr.text((667, 545), str(d["longestStreak"]), font=fit(dr, str(d["longestStreak"]), DISPLAY, 160, 340), fill=INK, anchor="ls")
    dr.text((667, 565), "days in a row", font=font(BOLD, 42), fill=INK)
    for i in range(7):
        dr.rounded_rectangle((667 + i * 41, 672, 701 + i * 41, 706), 8, fill=INK)

    # Best month / best day / stars
    for box, color, title, value, fg in [
        ((45, 762, 388, 1030), LAVENDER, "BEST MONTH", MONTHS[d["bestMonth"]], INK),
        ((414, 762, 713, 1030), ORANGE, "BEST DAY", WEEKDAYS[d["bestWeekday"]], INK),
        ((739, 762, 1038, 1030), BLUE, "STARS", f"{d['stars']:,}", PAPER),
    ]:
        x0, y0, x1, y1 = box
        dr.rounded_rectangle(box, 44, fill=color)
        spaced(dr, (x0 + 37, y0 + 36), title, label, fg)
        f = fit(dr, value, DISPLAY, 100 if title == "BEST DAY" else 64, x1 - x0 - 74)
        dr.text((x0 + 37, y1 - 42), value, font=f, fill=fg, anchor="ls")
    cx, cy = 975, 822  # four-point star
    dr.polygon([(cx, cy - 38), (cx + 8, cy - 8), (cx + 38, cy), (cx + 8, cy + 8), (cx, cy + 38), (cx - 8, cy + 8), (cx - 38, cy), (cx - 8, cy - 8)], fill=PAPER)

    # Languages
    spaced(dr, (50, 1068), "LANGUAGES", label, PAPER)
    langs = d["languages"]
    if langs:
        top = langs[0][0]
        dr.text((1030, 1098), top, font=fit(dr, top, DISPLAY, 48, 600), fill=PAPER, anchor="rs")
        bar = Image.new("RGB", (980, 40), BG)
        bd, x, total = ImageDraw.Draw(bar), 0, sum(p for _, p in langs) or 1
        for i, (_, p) in enumerate(langs):
            w = round(980 * p / total) if i < len(langs) - 1 else 980 - x
            bd.rectangle((x, 0, x + w, 40), fill=PALETTE[i])
            x += w
        m = Image.new("L", bar.size, 0)
        ImageDraw.Draw(m).rounded_rectangle((0, 0, 980, 40), 14, fill=255)
        im.paste(bar, (50, 1118), m)
        lf, x, y = font(MONO, 30), 50, 1182
        for i, (name, p) in enumerate(langs):
            text = f"{name} {p}%"
            w = 40 + dr.textlength(text, font=lf)
            if x + w > 1030:
                x, y = 50, y + 50
            dr.rounded_rectangle((x, y + 2, x + 26, y + 28), 5, fill=PALETTE[i])
            dr.text((x + 38, y), text, font=lf, fill=PAPER)
            x += w + 30

    # Activity grid: 2 rows x 3 cells
    small = font(MONO, 22)
    ln = d["lines"]
    stats = [
        ("COMMITS", d["commitsAuthored"]), ("LINES OF CODE", ln["code"]), ("LINES OF TESTS", ln["tests"]),
        ("LINES OF DOCS", ln["docs"]), ("LINES OF DATA", ln["data"]), ("LINES OF CONFIG", ln["config"]),
    ]
    cw = (993 - 2 * 14) / 3
    for i, (title, n) in enumerate(stats):
        x0, y0 = 45 + (i % 3) * (cw + 14), 1290 + (i // 3) * 102
        dr.rounded_rectangle((x0, y0, x0 + cw, y0 + 88), 24, fill="#1c1c1c")
        spaced(dr, (x0 + 22, y0 + 14), title, small, "#bdbab3", 3)
        dr.text((x0 + 22, y0 + 76), compact(n), font=fit(dr, compact(n), DISPLAY, 38, cw - 44), fill=PAPER, anchor="ls")

    # Power level
    tier = [name for floor, name in TIERS if d["contributions"] >= floor][-1]
    dr.rounded_rectangle((45, 1512, 1038, 1612), 40, outline=PAPER, width=4)
    spaced(dr, (84, 1546), "POWER LEVEL", label, PAPER)
    dr.text((998, 1582), tier, font=fit(dr, tier, DISPLAY, 50, 560), fill=PAPER, anchor="rs")

    # Heatmap: one column per week, one row per weekday (Sunday on top, like GitHub)
    first = date(d["year"], 1, 1)
    offset = (first.weekday() + 1) % 7
    nonzero = sorted(c for c in d["days"] if c) or [1]
    q = [nonzero[len(nonzero) * k // 4] for k in (1, 2, 3)]
    greens = ["#16221a", "#0e4429", "#006d32", "#26a641", "#39d353"]
    cell, gap = 15, 3.75
    for i, c in enumerate(d["days"]):
        col, row = (i + offset) // 7, (i + offset) % 7
        lvl = 0 if c == 0 else 1 + sum(c >= t for t in q)
        x0, y0 = 45 + col * (cell + gap), 1645 + row * (cell + gap)
        dr.rounded_rectangle((x0, y0, x0 + cell, y0 + cell), 3, fill=greens[lvl])

    # Footer
    dr.rounded_rectangle((45, 1835, 78, 1868), 8, fill=PAPER)
    dr.text((100, 1830), "github wrapped", font=font(MONO, 38), fill=PAPER)
    spaced(dr, (1035 - 270, 1838), f"WRAPPED {d['year']}", label, "#bdbab3", 4)
    return im


if __name__ == "__main__":
    data = fetch()
    (HERE / "data.json").write_text(json.dumps(data, indent=2))
    out = HERE / f"wrapped-{YEAR}.png"
    render(data).save(out)
    print(f"@{data['login']} {YEAR}: {data['contributions']:,} contributions "
          f"({data['commits']:,} commits, {data['restricted']:,} private/restricted)")
    print(f"commits authored {data['commitsAuthored']:,}, lines added "
          f"{', '.join(f'{k} {n:,}' for k, n in data['lines'].items())}")
    print(f"owned repos {data['reposOwned']} ({data['privateReposOwned']} private), stars {data['stars']:,}, "
          f"local {', '.join(r['repo'] + ' ' + str(r['commits']) for r in data['localRepos']) or 'none'}\n"
          f"streak {data['longestStreak']}, languages {', '.join(f'{n} {p}%' for n, p in data['languages'])}")
    print(f"-> {out}")
