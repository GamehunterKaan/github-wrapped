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


def avatar(url, login, size):
    img = None
    if url:
        try:
            img = Image.open(io.BytesIO(urllib.request.urlopen(f"{url}&s={size}", timeout=10).read())).convert("RGB")
        except OSError:
            pass
    if img is None:  # no avatar (demo, offline): initial on a plain tile
        img = Image.new("RGB", (size, size), "#2a2a2a")
        ImageDraw.Draw(img).text((size / 2, size / 2), login[:1].upper(), font=font(DISPLAY, 140), fill=PAPER, anchor="mm")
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


def render(d, include_private=False):
    im = Image.new("RGB", (W, H), BG)
    dr = ImageDraw.Draw(im)
    label = font(MONO, 30)
    small = font(MONO, 22)

    # Header: the pill shows your top repo (by commits), or your repo count if there's none to show
    img, mask = avatar(d["avatarUrl"], d["login"], 263)
    im.paste(img, (45, 45), mask)
    dr.text((345, 180), f"My {d['year']}", font=font(DISPLAY, 104), fill=PAPER, anchor="ls")
    handle = f"@{d['login']}"
    hf = fit(dr, handle, MONO, 40, 380)
    dr.text((345, 213), handle, font=hf, fill=PAPER)
    top = top_repo(d, include_private)
    pill = f"top: {top}" if top else f"{d['reposOwned']} repos"
    px = 345 + dr.textlength(handle, font=hf) + 28
    pf = fit(dr, pill, MONO, 30, 1038 - px - 52)
    pw = dr.textlength(pill, font=pf) + 52
    dr.rounded_rectangle((px, 203, px + pw, 263), 30, fill=PAPER)
    dr.text((px + 26, 233), pill, font=pf, fill=INK, anchor="lm")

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
        top_lang = langs[0][0]
        dr.text((1030, 1098), top_lang, font=fit(dr, top_lang, DISPLAY, 48, 600), fill=PAPER, anchor="rs")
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

    # Peak hour + power level
    tier = [name for floor, name in TIERS if d["contributions"] >= floor][-1]
    hour = f"{d['hours'].index(max(d['hours'])):02d}:00" if any(d["hours"]) else "-"
    for (x0, x1), title, value in [((45, 400), "PEAK HOUR", hour), ((420, 1038), "POWER LEVEL", tier)]:
        dr.rounded_rectangle((x0, 1512, x1, 1612), 36, outline=PAPER, width=4)
        spaced(dr, (x0 + 30, 1530), title, small, "#bdbab3", 3)
        dr.text((x0 + 30, 1594), value, font=fit(dr, value, DISPLAY, 44, x1 - x0 - 60), fill=PAPER, anchor="ls")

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
    p.add_argument("--demo", action="store_true", help="render made-up data to example.png")
    args = p.parse_args()

    if args.demo:
        log("Rendering made-up demo data...")
        render(demo(args.year)).save(HERE / "example.png")
        print(f"-> {HERE / 'example.png'}")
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
    out = HERE / f"wrapped-{data['year']}.png"
    log(f"Rendering {out.name}...")
    try:
        render(data, args.private_top_repo).save(out)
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
