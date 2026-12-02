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


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, encoding="utf-8", check=True).stdout


def scan_local(repo, authors):
    """Your commits in `repo` this year, and the clone's language byte share at HEAD."""
    log = git(repo, "log", "--all", "--no-merges", f"--since={YEAR}-01-01", f"--until={YEAR + 1}-01-01", "--format=%ae")
    commits = sum(1 for e in log.split() if e.lower() in authors)
    sizes = {}
    for line in git(repo, "ls-tree", "-r", "-l", "HEAD").splitlines():
        meta, path = line.split("\t", 1)
        lang = EXT_LANG.get(Path(path).suffix.lower())
        if lang and meta.split()[3] != "-" and ".min." not in path and not any(f"/{v}" in f"/{path}" for v in VENDORED):
            sizes[lang] = sizes.get(lang, 0) + int(meta.split()[3])
    remote = git(repo, "remote", "get-url", "origin").strip().removesuffix(".git").split("github.com/")[-1]
    return remote, commits, sizes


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
          login avatarUrl
          contributionsCollection(from: $from, to: $to) {
            totalCommitContributions restrictedContributionsCount
            totalPullRequestContributions totalIssueContributions totalPullRequestReviewContributions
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
        name, commits, sizes = scan_local(repo, authors)
        if name.lower() in seen:
            print(f"skip {repo}: GitHub already reports {name}")
            continue
        total = sum(sizes.values()) or 1
        for lang, size in sizes.items():
            langs[lang] = langs.get(lang, 0) + commits * size / total
        local.append({"repo": name, "commits": commits})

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
        "localRepos": local,  # these commits are already inside "restricted"; used only for languages
        "pullRequests": cc["totalPullRequestContributions"],
        "issues": cc["totalIssueContributions"],
        "reviews": cc["totalPullRequestReviewContributions"],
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
    dr.rounded_rectangle((45, 335, 602, 782), 44, fill=LIME)
    spaced(dr, (82, 375), "CONTRIBUTIONS", label, INK)
    dr.text((82, 450), f"{d['contributions']:,}", font=fit(dr, f"{d['contributions']:,}", DISPLAY, 150, 480), fill=INK)
    peak = max(d["months"]) or 1
    for i, m in enumerate(d["months"]):
        x0 = 82 + i * 41
        h = max(8, round(110 * m / peak))
        dr.rounded_rectangle((x0, 748 - h, x0 + 32, 748), 6, fill=INK if i == d["bestMonth"] else "#8fae1f")

    # Streak tile
    dr.rounded_rectangle((628, 335, 1038, 782), 44, fill=PINK)
    spaced(dr, (667, 375), "STREAK", label, INK)
    dr.text((667, 590), str(d["longestStreak"]), font=fit(dr, str(d["longestStreak"]), DISPLAY, 170, 340), fill=INK, anchor="ls")
    dr.text((667, 612), "days in a row", font=font(BOLD, 42), fill=INK)
    for i in range(7):
        dr.rounded_rectangle((667 + i * 41, 713, 701 + i * 41, 747), 8, fill=INK)

    # Best month / best day / stars
    for box, color, title, value, fg in [
        ((45, 808, 388, 1110), LAVENDER, "BEST MONTH", MONTHS[d["bestMonth"]], INK),
        ((414, 808, 713, 1110), ORANGE, "BEST DAY", WEEKDAYS[d["bestWeekday"]], INK),
        ((739, 808, 1038, 1110), BLUE, "STARS", f"{d['stars']:,}", PAPER),
    ]:
        x0, y0, x1, y1 = box
        dr.rounded_rectangle(box, 44, fill=color)
        spaced(dr, (x0 + 37, y0 + 40), title, label, fg)
        f = fit(dr, value, DISPLAY, 110 if title == "BEST DAY" else 64, x1 - x0 - 74)
        dr.text((x0 + 37, y1 - 50), value, font=f, fill=fg, anchor="ls")
    cx, cy = 972, 875  # four-point star
    dr.polygon([(cx, cy - 42), (cx + 9, cy - 9), (cx + 42, cy), (cx + 9, cy + 9), (cx, cy + 42), (cx - 9, cy + 9), (cx - 42, cy), (cx - 9, cy - 9)], fill=PAPER)

    # Languages
    spaced(dr, (50, 1165), "LANGUAGES", label, PAPER)
    langs = d["languages"]
    if langs:
        top = langs[0][0]
        dr.text((1030, 1195), top, font=fit(dr, top, DISPLAY, 52, 600), fill=PAPER, anchor="rs")
        bar = Image.new("RGB", (980, 44), BG)
        bd, x, total = ImageDraw.Draw(bar), 0, sum(p for _, p in langs) or 1
        for i, (_, p) in enumerate(langs):
            w = round(980 * p / total) if i < len(langs) - 1 else 980 - x
            bd.rectangle((x, 0, x + w, 44), fill=PALETTE[i])
            x += w
        m = Image.new("L", bar.size, 0)
        ImageDraw.Draw(m).rounded_rectangle((0, 0, 980, 44), 14, fill=255)
        im.paste(bar, (50, 1222), m)
        lf, x, y = font(MONO, 32), 50, 1294
        for i, (name, p) in enumerate(langs):
            text = f"{name} {p}%"
            w = 40 + dr.textlength(text, font=lf)
            if x + w > 1030:
                x, y = 50, y + 54
            dr.rounded_rectangle((x, y + 2, x + 26, y + 28), 5, fill=PALETTE[i])
            dr.text((x + 38, y), text, font=lf, fill=PAPER)
            x += w + 30

    # Power level
    tier = [name for floor, name in TIERS if d["contributions"] >= floor][-1]
    dr.rounded_rectangle((45, 1422, 1038, 1537), 44, outline=PAPER, width=4)
    spaced(dr, (84, 1464), "POWER LEVEL", label, PAPER)
    dr.text((998, 1500), tier, font=fit(dr, tier, DISPLAY, 56, 560), fill=PAPER, anchor="rs")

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
        x0, y0 = 45 + col * (cell + gap), 1565 + row * (cell + gap)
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
          f"({data['commits']:,} commits, {data['restricted']:,} private/restricted, "
          f"{data['pullRequests']} PRs, {data['issues']} issues, {data['reviews']} reviews)")
    print(f"owned repos {data['reposOwned']} ({data['privateReposOwned']} private), stars {data['stars']:,}, "
          f"local {', '.join(r['repo'] + ' ' + str(r['commits']) for r in data['localRepos']) or 'none'}\n"
          f"streak {data['longestStreak']}, languages {', '.join(f'{n} {p}%' for n, p in data['languages'])}")
    print(f"-> {out}")
