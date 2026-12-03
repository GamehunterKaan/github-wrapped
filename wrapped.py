"""GitHub Wrapped, locally: pulls your year (public + private) through the `gh` CLI and renders wrapped-<year>.png.

Usage: python wrapped.py [year] [--repo PATH ...] [--author EMAIL ...] [--private-top-repo] [--render-only] [--demo]
Needs: `gh auth login` (repo scope) and Pillow.
"""
import argparse
import io
import json
import random
import subprocess
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).parent
CACHE = HERE / ".cache" / "commit-files.json"  # commit file lists never change, so they're fetched once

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


def scan_local(repo, authors, year):
    """Your commits, their hours and lines added per category in `repo` that year, plus the clone's language byte share."""
    log = git(repo, "log", "--all", "--no-merges", f"--since={year}-01-01", f"--until={year + 1}-01-01",
              "--format=%x00%ae %aI", "--numstat")
    commits, hours, lines = 0, [0] * 24, dict.fromkeys(CATEGORIES, 0)
    for entry in log.split("\0")[1:]:
        header, *stats = entry.strip().splitlines()
        email, when = header.split(" ", 1)
        if email.lower() not in authors:
            continue
        commits += 1
        hours[datetime.fromisoformat(when).hour] += 1  # the author's own clock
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
    return remote, commits, hours, lines, sizes


def calendar_stats(days, year):
    """Months, weekdays and longest streak from [(iso date, count), ...]."""
    months, weekdays, streak, run = [0] * 12, [0] * 7, 0, 0
    for day, count in days:
        dt = date.fromisoformat(day)
        months[dt.month - 1] += count
        weekdays[dt.weekday()] += count
        run = run + 1 if count else 0
        streak = max(streak, run)
    return {
        "year": year,
        "longestStreak": streak,
        "months": months,
        "bestMonth": months.index(max(months)),
        "bestWeekday": weekdays.index(max(weekdays)),  # 0 = Monday
        "days": [count for _, count in days],
    }


# ---------------------------------------------------------------- data

def log(msg):
    """Progress goes to stderr, so stdout stays the final summary."""
    print(msg, file=sys.stderr, flush=True)


def progress(done, total, what):
    if sys.stderr.isatty():
        print(f"\r  {done}/{total} {what}", end="\n" if done == total else "", file=sys.stderr, flush=True)
    elif done == total or done % 100 == 0:
        log(f"  {done}/{total} {what}")


def gql(query, **variables):
    args = ["gh", "api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        if v is not None:
            args += ["-F", f"{k}={v}"]
    res = json.loads(subprocess.run(args, capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    if "errors" in res:
        raise RuntimeError("; ".join(e.get("message", str(e)) for e in res["errors"]))
    return res["data"]


def fetch(year, repos, author_emails):
    start = f"{year}-01-01T00:00:00Z"
    end = min(datetime.now(timezone.utc), datetime(year + 1, 1, 1, tzinfo=timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    log(f"Fetching your {year} contributions from GitHub...")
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
    by_repo = cc["commitContributionsByRepository"]
    log(f"  @{v['login']}: {cc['contributionCalendar']['totalContributions']:,} contributions, "
        f"{cc['totalCommitContributions']:,} commits in {len(by_repo)} repos, "
        f"{cc['restrictedContributionsCount']:,} private contributions GitHub can't attribute to a repo")

    log("Counting stars on your repos...")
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
    log(f"  {owned} repos ({owned_private} private, forks excluded), {stars:,} stars")

    days = [(d["date"], d["contributionCount"]) for w in cc["contributionCalendar"]["weeks"]
            for d in w["contributionDays"] if d["date"].startswith(str(year))]

    # Languages weighted by this year's commits: each repo's commits split by its language byte share.
    langs = {}
    for r in by_repo:
        edges = r["repository"]["languages"]["edges"]
        total = sum(e["size"] for e in edges)
        for e in edges:
            langs[e["node"]["name"]] = langs.get(e["node"]["name"], 0) + r["contributions"]["totalCount"] * e["size"] / total

    # Local clones: only repos GitHub didn't already attribute (otherwise they'd be counted twice).
    seen = {r["repository"]["nameWithOwner"].lower() for r in by_repo}
    local, hours, lines = [], [0] * 24, dict.fromkeys(CATEGORIES, 0)
    for repo in repos:
        authors = {a.lower() for a in author_emails} or {git(repo, "config", "user.email").strip().lower()}
        log(f"Scanning local clone {repo} for commits by {', '.join(sorted(authors))}...")
        name, commits, repo_hours, repo_lines, sizes = scan_local(repo, authors, year)
        if name.lower() in seen:
            log(f"  skipped: GitHub already reports {name}, so its commits are counted from there")
            continue
        log(f"  {name}: {commits:,} commits, {sum(repo_lines.values()):,} lines added")
        total = sum(sizes.values()) or 1
        for lang, size in sizes.items():
            langs[lang] = langs.get(lang, 0) + commits * size / total
        hours = [a + b for a, b in zip(hours, repo_hours)]
        for cat, n in repo_lines.items():
            lines[cat] += n
        local.append({"repo": name, "commits": commits, "lines": repo_lines})

    # Repos GitHub reports: your non-merge commits on each default branch. Hours come from GraphQL (UTC, shown in
    # this machine's timezone); lines come from each commit's file list over REST, fetched in parallel and cached.
    log(f"Listing your commits on the default branch of {len(by_repo)} repos...")
    shas = []
    for r in by_repo:
        owner, name = r["repository"]["nameWithOwner"].split("/")
        before, after = len(shas), None
        while True:
            ref = gql(
                """query($o: String!, $n: String!, $id: ID!, $since: GitTimestamp!, $until: GitTimestamp!, $after: String) {
                  repository(owner: $o, name: $n) { defaultBranchRef { target { ... on Commit {
                    history(first: 100, after: $after, author: {id: $id}, since: $since, until: $until) {
                      pageInfo { hasNextPage endCursor } nodes { oid authoredDate parents { totalCount } } } } } } } }""",
                o=owner, n=name, id=v["id"], since=start, until=end, after=after,
            )["repository"]["defaultBranchRef"]
            if not ref:
                break
            h = ref["target"]["history"]
            for c in h["nodes"]:
                if c["parents"]["totalCount"] > 1:
                    continue  # merge commit: mostly other people's work
                shas.append(f"repos/{owner}/{name}/commits/{c['oid']}")
                hours[datetime.fromisoformat(c["authoredDate"].replace("Z", "+00:00")).astimezone().hour] += 1
            if not h["pageInfo"]["hasNextPage"]:
                break
            after = h["pageInfo"]["endCursor"]
        n = len(shas) - before
        log(f"  {owner}/{name}: {n:,} commit{'' if n == 1 else 's'} (merges excluded)")

    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    new = sum(url not in cache for url in shas)
    log(f"Reading file lists of {len(shas):,} commits to count lines ({len(shas) - new:,} cached, {new:,} to fetch)...")

    def commit_files(url):  # paginated: GitHub returns at most 300 files per page
        if url not in cache:
            out = subprocess.run(["gh", "api", "--paginate", url, "--jq", '.files[] | "\\(.additions)\\t\\(.filename)"'],
                                 capture_output=True, text=True, encoding="utf-8", check=True).stdout
            cache[url] = [line.split("\t", 1) for line in out.splitlines()]
        return cache[url]

    try:
        with ThreadPoolExecutor(8) as pool:
            for i, files in enumerate(pool.map(commit_files, shas), 1):
                progress(i, len(shas), "commits")
                for added, path in files:
                    cat = category(path)
                    if cat:
                        lines[cat] += int(added)
    finally:  # keep what was fetched, even if a request failed midway
        CACHE.parent.mkdir(exist_ok=True)
        CACHE.write_text(json.dumps(cache))

    # Commits per repo (for the top repo), and stars on repos owned by others (e.g. your orgs) you committed to.
    repo_commits = [{"repo": r["repository"]["nameWithOwner"], "commits": r["contributions"]["totalCount"],
                     "private": r["repository"]["isPrivate"], "stars": r["repository"]["stargazerCount"]} for r in by_repo]
    if any(l["commits"] for l in local):
        log("Looking up stars and visibility of your local clones' repos...")
    for l in local:
        if l["commits"]:
            owner, name = l["repo"].split("/")
            info = gql("query($o: String!, $n: String!) { repository(owner: $o, name: $n) { stargazerCount isPrivate } }",
                       o=owner, n=name)["repository"]
            repo_commits.append({"repo": l["repo"], "commits": l["commits"], "private": info["isPrivate"], "stars": info["stargazerCount"]})
    mine = v["login"].lower() + "/"
    org_stars = {r["repo"]: r["stars"] for r in repo_commits if not r["repo"].lower().startswith(mine)}
    stars += sum(org_stars.values())
    lang_total = sum(langs.values()) or 1
    languages = [(n, round(100 * c / lang_total)) for n, c in sorted(langs.items(), key=lambda x: -x[1])[:5]]

    return {
        **calendar_stats(days, year),
        "login": v["login"],
        "avatarUrl": v["avatarUrl"],
        "contributions": cc["contributionCalendar"]["totalContributions"],
        "commits": cc["totalCommitContributions"],
        "restricted": cc["restrictedContributionsCount"],
        "localRepos": local,  # these commits are already inside "restricted"; not in the calendar twice
        "commitsAuthored": cc["totalCommitContributions"] + sum(l["commits"] for l in local),
        "lines": lines,  # lines added per category
        "hours": hours,  # non-merge commits per hour of day
        "repoCommits": sorted(repo_commits, key=lambda r: -r["commits"]),
        "stars": stars,
        "orgStars": org_stars,  # included in "stars"
        "reposOwned": owned,
        "privateReposOwned": owned_private,
        "languages": languages,
    }


def demo(year):
    """Made-up data for the README example image."""
    rng = random.Random(7)
    first = date(year, 1, 1)
    days = []
    for i in range((date(year + 1, 1, 1) - first).days):
        dt = first + timedelta(days=i)
        busy = 0.35 + 0.5 * (dt.month / 12) + (0.15 if dt.weekday() < 5 else -0.25)
        days.append((dt.isoformat(), rng.randint(1, 18) if rng.random() < busy else 0))
    return {
        **calendar_stats(days, year),
        "login": "your-username",
        "avatarUrl": None,
        "contributions": sum(c for _, c in days),
        "commitsAuthored": 1284,
        "lines": {"code": 148_230, "tests": 41_907, "docs": 18_455, "data": 9_812, "config": 2_364},
        "hours": [3, 1, 0, 0, 0, 0, 1, 4, 12, 30, 41, 38, 22, 35, 44, 47, 40, 31, 20, 18, 26, 33, 21, 9],
        "repoCommits": [{"repo": "your-username/side-project", "commits": 512, "private": False, "stars": 240}],
        "stars": 1337,
        "reposOwned": 24,
        "languages": [("TypeScript", 46), ("Python", 27), ("Go", 14), ("Rust", 8), ("Shell", 5)],
    }


# ---------------------------------------------------------------- render

# Themes: background, text, muted text, stat-cell fill, five accents (contributions, streak, best month, best day,
# stars; also the language colors) and five heatmap levels (none -> most). Text on a tile is picked for contrast.
THEMES = {
    "neon": {"bg": "#0b0b0b", "text": "#f4f1ea", "muted": "#bdbab3", "card": "#1c1c1c",
             "accents": ["#d4ff3a", "#ff4fb4", "#c8b6ff", "#ff6b1f", "#3340ff"],
             "heat": ["#16221a", "#0e4429", "#006d32", "#26a641", "#39d353"]},
    "light": {"bg": "#f4f1ea", "text": "#141414", "muted": "#6b675f", "card": "#e6e0d4",
              "accents": ["#ffcf3f", "#ff6b8b", "#7c5cff", "#22c3a6", "#1f2bd8"],
              "heat": ["#e3ddd0", "#9be9a8", "#40c463", "#30a14e", "#216e39"]},
    "mono": {"bg": "#000000", "text": "#ffffff", "muted": "#9a9a9a", "card": "#161616",
             "accents": ["#ffffff", "#d4d4d4", "#a3a3a3", "#737373", "#404040"],
             "heat": ["#161616", "#3a3a3a", "#6b6b6b", "#a8a8a8", "#ffffff"]},
    "ocean": {"bg": "#06141f", "text": "#e8f6ff", "muted": "#8fb3c7", "card": "#0f2433",
              "accents": ["#38e8d0", "#3fa9ff", "#a5f3fc", "#2563eb", "#14b8a6"],
              "heat": ["#0f2433", "#0b4f6c", "#0e7490", "#06b6d4", "#67e8f9"]},
    "sunset": {"bg": "#1a0f14", "text": "#fff1e6", "muted": "#c9a89a", "card": "#2a1a20",
               "accents": ["#ffb547", "#ff5e7e", "#ffd6a5", "#ff7a3d", "#9b5de5"],
               "heat": ["#2a1a20", "#5c2333", "#a3324d", "#ff5e7e", "#ffb547"]},
}
DARK, LIGHT = "#0b0b0b", "#f4f1ea"


def on(color):
    """Readable text color on `color` (WCAG relative luminance)."""
    r, g, b = (int(color[i:i + 2], 16) / 255 for i in (1, 3, 5))
    lum = sum(k * (c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4) for k, c in zip((0.2126, 0.7152, 0.0722), (r, g, b)))
    return DARK if lum > 0.18 else LIGHT


def mix(a, b, t):
    """Blend hex color a toward b by t (0..1)."""
    return "#" + "".join(f"{round(int(a[i:i + 2], 16) * (1 - t) + int(b[i:i + 2], 16) * t):02x}" for i in (1, 3, 5))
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


def avatar(url, login, size, T):
    img = None
    if url:
        try:
            img = Image.open(io.BytesIO(urllib.request.urlopen(f"{url}&s={size}", timeout=10).read())).convert("RGB")
        except OSError:
            pass
    if img is None:  # no avatar (demo, offline): initial on a plain tile
        img = Image.new("RGB", (size, size), T["card"])
        ImageDraw.Draw(img).text((size / 2, size / 2), login[:1].upper(), font=font(DISPLAY, round(size * 0.53)), fill=T["text"], anchor="mm")
    img = img.resize((size, size))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size, size), 44, fill=255)
    return img, mask


def top_repo(d, include_private):
    for r in d.get("repoCommits", []):
        if include_private or not r["private"]:
            owner, name = r["repo"].split("/")
            return name if owner.lower() == d["login"].lower() else r["repo"]
    return None


# Layouts: canvas size, text scale `s`, and each section's box (x0, y0, x1, y1). Sections place their content
# inside their box, so a layout is just a set of boxes.
LAYOUTS = {
    "story": {  # 9:16
        "size": (1080, 1920), "s": 1.0, "streak_squares": True, "grid_cols": 3,
        "header": (45, 45, 1038, 308),
        "contrib": (45, 335, 602, 740), "streak": (628, 335, 1038, 740),
        "month": (45, 762, 388, 1030), "day": (414, 762, 713, 1030), "stars": (739, 762, 1038, 1030),
        "langs": (45, 1068, 1038, 1270), "grid": (45, 1290, 1038, 1490),
        "peak": (45, 1512, 400, 1612), "power": (420, 1512, 1038, 1612),
        "heatmap": (45, 1645, 1038), "footer": (45, 1830, 1038),
    },
    "square": {  # 1:1, two columns; the streak tile is too short for its squares
        "size": (1080, 1080), "s": 0.75, "streak_squares": False, "grid_cols": 2,
        "header": (40, 40, 1040, 190),
        "contrib": (40, 215, 530, 465), "streak": (40, 485, 275, 665), "day": (295, 485, 530, 665),
        "month": (40, 685, 300, 865), "stars": (320, 685, 530, 865),
        "langs": (550, 215, 1040, 415), "grid": (550, 430, 1040, 740),
        "peak": (550, 760, 780, 865), "power": (800, 760, 1040, 865),
        "heatmap": (40, 885, 1040), "footer": (40, 1030, 1040),
    },
}
CAP = 0.75  # cap height of the display font, as a share of its size: used to fit big numbers vertically


def render(d, include_private=False, layout="story", theme="neon"):
    L, T = LAYOUTS[layout], THEMES[theme]
    TEXT, MUTED, A = T["text"], T["muted"], T["accents"]
    s = L["s"]
    im = Image.new("RGB", L["size"], T["bg"])
    dr = ImageDraw.Draw(im)
    label, small = font(MONO, round(30 * s)), font(MONO, round(22 * s))
    pad = 37 * s

    def tile_label(x, y, text, fill):
        spaced(dr, (x, y), text, label, fill, 6 * s)

    def big(text, x, baseline, size, max_w, top, fill):
        """Display text on `baseline`, as large as `size` but never wider than max_w or taller than down to `top`."""
        size = min(size, (baseline - top) / CAP)
        dr.text((x, baseline), text, font=fit(dr, text, DISPLAY, round(size), max_w), fill=fill, anchor="ls")

    # Header: the pill shows your top repo (by commits), or your repo count if there's none to show
    x0, y0, x1, y1 = L["header"]
    av = y1 - y0
    img, mask = avatar(d["avatarUrl"], d["login"], av, T)
    im.paste(img, (x0, y0), mask)
    tx = x0 + av + pad
    dr.text((tx, y0 + 0.513 * av), f"My {d['year']}", font=font(DISPLAY, round(0.395 * av)), fill=TEXT, anchor="ls")
    handle = f"@{d['login']}"
    hf = fit(dr, handle, MONO, round(0.152 * av), (x1 - tx) * 0.45)
    dr.text((tx, y0 + 0.639 * av), handle, font=hf, fill=TEXT)
    top = top_repo(d, include_private)
    pill = f"top: {top}" if top else f"{d['reposOwned']} repos"
    px = tx + dr.textlength(handle, font=hf) + 28 * s
    pf = fit(dr, pill, MONO, round(0.114 * av), x1 - px - 52 * s)
    py0, py1 = y0 + 0.601 * av, y0 + 0.829 * av
    dr.rounded_rectangle((px, py0, px + dr.textlength(pill, font=pf) + 52 * s, py1), (py1 - py0) / 2, fill=TEXT)
    dr.text((px + 26 * s, (py0 + py1) / 2), pill, font=pf, fill=T["bg"], anchor="lm")

    # Contributions tile with monthly bars
    x0, y0, x1, y1 = L["contrib"]
    dr.rounded_rectangle((x0, y0, x1, y1), 44 * s, fill=A[0])
    ink = on(A[0])
    tile_label(x0 + pad, y0 + pad, "CONTRIBUTIONS", ink)
    bar_base, bar_h = y1 - 34 * s, 80 * s
    big(f"{d['contributions']:,}", x0 + pad, bar_base - bar_h - 46 * s, 150 * s, x1 - x0 - 2 * pad, y0 + pad + 52 * s, ink)
    peak = max(d["months"]) or 1
    step = (x1 - x0 - 2 * pad) / 12
    for i, m in enumerate(d["months"]):
        bx = x0 + pad + i * step
        h = max(8 * s, bar_h * m / peak)
        dr.rounded_rectangle((bx, bar_base - h, bx + step * 0.78, bar_base), 6 * s, fill=ink if i == d["bestMonth"] else mix(A[0], ink, 0.35))

    # Streak tile
    x0, y0, x1, y1 = L["streak"]
    dr.rounded_rectangle((x0, y0, x1, y1), 44 * s, fill=A[1])
    ink = on(A[1])
    tile_label(x0 + pad, y0 + pad, "STREAK", ink)
    caption_base = y1 - 34 * s
    if L["streak_squares"]:
        sq = 34 * s
        for i in range(7):
            dr.rounded_rectangle((x0 + pad + i * 41 * s, y1 - 34 * s - sq, x0 + pad + i * 41 * s + sq, y1 - 34 * s), 8 * s, fill=ink)
        caption_base = y1 - 34 * s - sq - 66 * s
    dr.text((x0 + pad, caption_base), "days in a row", font=fit(dr, "days in a row", BOLD, round(42 * s), x1 - x0 - 2 * pad), fill=ink, anchor="ls")
    big(str(d["longestStreak"]), x0 + pad, caption_base - 58 * s, 160 * s, x1 - x0 - 2 * pad, y0 + pad + 52 * s, ink)

    # Best month / best day / stars
    for key, color, title, value, size in [
        ("month", A[2], "BEST MONTH", MONTHS[d["bestMonth"]], 64),
        ("day", A[3], "BEST DAY", WEEKDAYS[d["bestWeekday"]], 100),
        ("stars", A[4], "STARS", f"{d['stars']:,}", 64),
    ]:
        x0, y0, x1, y1 = L[key]
        dr.rounded_rectangle((x0, y0, x1, y1), 44 * s, fill=color)
        fg = on(color)
        tile_label(x0 + pad, y0 + 36 * s, title, fg)
        big(value, x0 + pad, y1 - 42 * s, size * s, x1 - x0 - 2 * pad, y0 + 36 * s + 40 * s, fg)
    x0, y0, x1, y1 = L["stars"]
    cx, cy, r, k = x1 - 63 * s, y0 + 60 * s, 38 * s, 8 * s  # four-point star
    dr.polygon([(cx, cy - r), (cx + k, cy - k), (cx + r, cy), (cx + k, cy + k), (cx, cy + r), (cx - k, cy + k), (cx - r, cy), (cx - k, cy - k)], fill=on(A[4]))

    # Languages
    x0, y0, x1, y1 = L["langs"]
    tile_label(x0 + 5, y0, "LANGUAGES", TEXT)
    langs = d["languages"]
    if langs:
        top_lang = langs[0][0]
        dr.text((x1 - 8, y0 + 30 * s), top_lang, font=fit(dr, top_lang, DISPLAY, round(48 * s), (x1 - x0) * 0.55), fill=TEXT, anchor="rs")
        bw, bh = round(x1 - x0 - 13), round(40 * s)
        bar = Image.new("RGB", (bw, bh), T["bg"])
        bd, x, total = ImageDraw.Draw(bar), 0, sum(p for _, p in langs) or 1
        for i, (_, p) in enumerate(langs):
            w = round(bw * p / total) if i < len(langs) - 1 else bw - x
            bd.rectangle((x, 0, x + w, bh), fill=A[i])
            x += w
        m = Image.new("L", bar.size, 0)
        ImageDraw.Draw(m).rounded_rectangle((0, 0, bw, bh), 14 * s, fill=255)
        im.paste(bar, (x0 + 5, round(y0 + 50 * s)), m)
        lf, x, y = font(MONO, round(30 * s)), x0 + 5, y0 + 114 * s
        for i, (name, p) in enumerate(langs):
            text = f"{name} {p}%"
            w = 40 * s + dr.textlength(text, font=lf)
            if x + w > x1 - 8:
                x, y = x0 + 5, y + 50 * s
            dr.rounded_rectangle((x, y + 2 * s, x + 26 * s, y + 28 * s), 5 * s, fill=A[i])
            dr.text((x + 38 * s, y), text, font=lf, fill=TEXT)
            x += w + 30 * s

    # Activity grid
    x0, y0, x1, y1 = L["grid"]
    ln = d["lines"]
    stats = [
        ("COMMITS", d["commitsAuthored"]), ("LINES OF CODE", ln["code"]), ("LINES OF TESTS", ln["tests"]),
        ("LINES OF DOCS", ln["docs"]), ("LINES OF DATA", ln["data"]), ("LINES OF CONFIG", ln["config"]),
    ]
    cols, gap = L["grid_cols"], 14 * s
    rows = -(-len(stats) // cols)
    cw, ch = (x1 - x0 - (cols - 1) * gap) / cols, (y1 - y0 - (rows - 1) * gap) / rows
    for i, (title, n) in enumerate(stats):
        cx0, cy0 = x0 + (i % cols) * (cw + gap), y0 + (i // cols) * (ch + gap)
        dr.rounded_rectangle((cx0, cy0, cx0 + cw, cy0 + ch), 24 * s, fill=T["card"])
        spaced(dr, (cx0 + 22 * s, cy0 + 14 * s), title, small, MUTED, 3 * s)
        big(compact(n), cx0 + 22 * s, cy0 + ch - 12 * s, 38 * s, cw - 44 * s, cy0 + 14 * s + 30 * s, TEXT)

    # Peak hour + power level
    tier = [name for floor, name in TIERS if d["contributions"] >= floor][-1]
    hour = f"{d['hours'].index(max(d['hours'])):02d}:00" if any(d["hours"]) else "-"
    for key, title, value in [("peak", "PEAK HOUR", hour), ("power", "POWER LEVEL", tier)]:
        x0, y0, x1, y1 = L[key]
        dr.rounded_rectangle((x0, y0, x1, y1), 36 * s, outline=TEXT, width=round(4 * s))
        spaced(dr, (x0 + 30 * s, y0 + 18 * s), title, small, MUTED, 3 * s)
        big(value, x0 + 30 * s, y1 - 18 * s, 44 * s, x1 - x0 - 60 * s, y0 + 18 * s + 30 * s, TEXT)

    # Heatmap: one column per week, one row per weekday (Sunday on top, like GitHub)
    x0, y0, x1 = L["heatmap"]
    offset = (date(d["year"], 1, 1).weekday() + 1) % 7
    nonzero = sorted(c for c in d["days"] if c) or [1]
    q = [nonzero[len(nonzero) * k // 4] for k in (1, 2, 3)]
    step = (x1 - x0) / 53
    cell = step * 0.8
    for i, c in enumerate(d["days"]):
        col, row = (i + offset) // 7, (i + offset) % 7
        lvl = 0 if c == 0 else 1 + sum(c >= t for t in q)
        cx0, cy0 = x0 + col * step, y0 + row * step
        dr.rounded_rectangle((cx0, cy0, cx0 + cell, cy0 + cell), 3 * s, fill=T["heat"][lvl])

    # Footer
    x0, y, x1 = L["footer"]
    dr.rounded_rectangle((x0, y + 5 * s, x0 + 33 * s, y + 38 * s), 8 * s, fill=TEXT)
    dr.text((x0 + 55 * s, y), "github wrapped", font=font(MONO, round(38 * s)), fill=TEXT)
    right = f"WRAPPED {d['year']}"
    rw = sum(dr.textlength(ch, font=label) + 4 * s for ch in right) - 4 * s
    spaced(dr, (x1 - rw, y + 8 * s), right, label, MUTED, 4 * s)
    return im


def main():
    p = argparse.ArgumentParser(description="Render your GitHub year (public + private) as an image.")
    p.add_argument("year", nargs="?", type=int, default=date.today().year)
    p.add_argument("--repo", action="append", default=[], metavar="PATH",
                   help="local clone of a private repo GitHub only counts anonymously; repeatable")
    p.add_argument("--author", action="append", default=[], metavar="EMAIL",
                   help="commit email that is you, for --repo clones (default: each clone's git user.email); repeatable")
    p.add_argument("--private-top-repo", action="store_true",
                   help="allow a private repo's name as the top repo (default: public repos only)")
    p.add_argument("--render-only", action="store_true", help="redraw from the saved data.json without fetching")
    p.add_argument("--square", action="store_true", help="1:1 image (1080x1080) instead of 9:16 (1080x1920)")
    p.add_argument("--theme", choices=THEMES, default="neon", help="color theme (default: neon)")
    p.add_argument("--demo", action="store_true", help="render made-up data to example.png")
    args = p.parse_args()
    layout, suffix = ("square", "-square") if args.square else ("story", "")
    if args.theme != "neon":
        suffix += f"-{args.theme}"

    if args.demo:
        out = HERE / f"example{suffix}.png"
        log("Rendering made-up demo data...")
        render(demo(args.year), layout=layout, theme=args.theme).save(out)
        print(f"-> {out}")
        return
    data_file = HERE / "data.json"
    if args.render_only:
        if not data_file.exists():
            raise SystemExit("No data.json yet: run without --render-only first.")
        log(f"Loading saved data from {data_file.name} (no API calls)...")
        data = json.loads(data_file.read_text())
    else:
        data = fetch(args.year, args.repo, args.author)
        data_file.write_text(json.dumps(data, indent=2))
        log(f"Saved raw data to {data_file.name}")
    out = HERE / f"wrapped-{data['year']}{suffix}.png"
    log(f"Rendering {out.name}...")
    try:
        render(data, args.private_top_repo, layout, args.theme).save(out)
    except OSError as e:  # e.g. the image is open in a viewer that locks it
        raise SystemExit(f"error: couldn't write {out.name} ({e.strerror}). Close anything that has it open, "
                         "then run again with --render-only (the data is saved).")
    print(f"@{data['login']} {data['year']}: {data['contributions']:,} contributions, {data['commitsAuthored']:,} commits, "
          f"streak {data['longestStreak']}, stars {data['stars']:,}")
    print("lines added: " + ", ".join(f"{k} {n:,}" for k, n in data["lines"].items()))
    print(f"top repo: {top_repo(data, args.private_top_repo) or '-'}, languages: "
          + ", ".join(f"{n} {pct}%" for n, pct in data["languages"]))
    print(f"-> {out}")


if __name__ == "__main__":
    try:
        main()
    except FileNotFoundError as e:
        sys.exit(f"error: couldn't run `{e.filename}`. Is it installed and on your PATH?")
    except subprocess.CalledProcessError as e:
        detail = (e.stderr or "").strip().splitlines()
        hint = " (try `gh auth login`)" if e.cmd[0] == "gh" and "auth" in (e.stderr or "") else ""
        sys.exit(f"error: `{' '.join(e.cmd[:4])}` failed: {detail[-1] if detail else f'exit code {e.returncode}'}{hint}")
    except RuntimeError as e:
        sys.exit(f"error: GitHub API: {e}")
    except KeyboardInterrupt:
        sys.exit(130)
