"""Market trends from the collected data: who is hiring, who has gone quiet,
and which skills adverts ask for over time.

Usage (from the project folder):
    python3 -m jobwatch.trends               # everything
    python3 -m jobwatch.trends --weeks 8     # compare with 8 weeks ago
    python3 -m jobwatch.trends --section skills
    python3 -m jobwatch.trends --section skills --everywhere   # not just target regions
    python3 -m jobwatch.trends --company astra   # one company's history

How it works
------------
No extra data is collected. Everything is rebuilt from the jobs table:
an advert was open on date D if it was first seen on or before D and had not
closed by D. So "how many adverts did AstraZeneca have open 8 weeks ago" can be
answered for any date after monitoring began (2026-11-09).

Caveats, printed with the results where they matter:
  * Each source's first run recorded its existing backlog. Those adverts are
    kept apart ("backlog") rather than counted as new in the month they were
    first seen.
  * A source that is failing keeps its adverts "open" (nothing is closed
    without two successful runs), so a source with health problems is marked
    and never reported as a freeze.
  * Adverts marked 'out of scope' (a source's search was narrowed; see
    accept.py) leave the open counts from that date but are never counted
    as closures, because we only stopped watching them.
  * A job listed under two sources (it moved from Workday to the company's
    careers site; see link.py) has two rows sharing one job_key. New adverts
    per month, time open and skills count it once, from its first listing.
    Open counts per company stay per listing: the two listings were never
    open at the same time.
  * Skill figures come from saved descriptions, and by default only relevant
    adverts' (keyword match in a target region), so they describe the target
    roles, not the whole market. --everywhere uses every saved description
    instead: from 2026-12-03 that includes keyword matches anywhere in the
    world (except Workday), so its columns before and after December differ
    in make-up, not just in the market.
  * Small numbers are noisy. Percentages from fewer than MIN_N adverts are
    shown in brackets; treat them as anecdotes, not trends.
"""
from __future__ import annotations

import argparse
import re
from datetime import datetime, timedelta, timezone

from . import store
from .run import DB_PATH

MIN_N = 20

# Skills and signals to count in advert descriptions. Each is a label and a
# case-insensitive pattern. Add to this list freely: it is applied to every
# description already saved, so new terms work on old data too.
TERMS: list[tuple[str, str]] = [
    ("Python",                  r"\bpython\b"),
    ("Machine learning",        r"machine learning|(?-i:\bML\b)"),
    ("AI (any mention)",        r"artificial intelligence|(?-i:\bAI\b)"),   # broad: includes AI-company boilerplate
    ("Deep learning",           r"deep learning|neural net|pytorch|tensorflow|\bjax\b"),
    ("LLMs / generative AI",    r"\bllms?\b|large language model|generative ai|genai|\bgpt\b"),
    ("Lab automation / robots", r"lab(oratory)? automation|robot|liquid handl|hamilton|tecan|opentrons"),
    ("High-throughput",         r"high[- ]throughput|\bhte\b|\bhts\b"),
    ("Self-driving / closed loop", r"self[- ]driving|autonomous (lab|experiment)|closed[- ]loop|active learning|bayesian optimi[sz]"),
    ("Cheminformatics",         r"cheminformatic|rdkit|qsar|molecular (descriptor|fingerprint)"),
    ("Computational chemistry", r"computational chemi|\bdft\b|molecular dynamics|quantum chemi"),
    ("Data engineering / SQL",  r"\bsql\b|data pipeline|\betl\b|data engineer"),
    ("Cloud",                   r"\baws\b|azure|\bgcp\b|google cloud|cloud computing"),
    ("ELN / LIMS",              r"\beln\b|\blims\b|electronic lab(oratory)? notebook"),
    ("Statistics / DoE",        r"statistic|design of experiments|\bdoe\b"),
    ("Organic synthesis",       r"organic synthesis|synthetic chemi|medicinal chemi|route (scouting|design)"),
    ("Chromatography / MS",     r"hplc|uplc|lc-?ms|gc-?ms|chromatograph|mass spectromet"),
    ("NMR",                     r"\bnmr\b"),
    ("GMP / regulated",         r"\bgmp\b|\bglp\b|\bgxp\b|regulatory"),
    ("Customer-facing",         r"customer[- ]facing|client[- ]facing|pre-?sales|field application"),
    ("Managing people",         r"line manag|direct reports|manage a team|lead a team|people manag"),
    ("PhD asked for",           r"\bph\.? ?d\b|doctorate"),
]
# Patterns are case-insensitive. (?-i:...) switches that off for one part,
# so "ML" matches but "ml" (millilitres) does not.
_COMPILED = [(label, re.compile(p, re.I)) for label, p in TERMS]
_TAGS = re.compile(r"<[^>]+>")


def _iso(d: datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _first_runs(db) -> dict[str, str]:
    """When each source first ran without failing: the run that recorded its
    backlog. (Thermo Fisher's careers site failed on its first run, 31, and
    recorded its backlog on run 32.)"""
    return {r["source"]: r["started"] for r in db.execute(
        """SELECT s.source, COALESCE(MIN(CASE WHEN s.status != 'error' THEN r.started END),
                                     MIN(r.started)) started
           FROM source_runs s JOIN runs r ON r.id = s.run_id GROUP BY s.source""")}


def _jobs(db) -> dict[int, dict]:
    """Each job (job_key; see store.JOB_KEY): the first_seen and source of its
    first listing, and the id of its latest listing. A job listed once has one
    listing; one that moved source (2026-12-02) has two."""
    jobs: dict[int, dict] = {}
    for r in db.execute("SELECT id, job_key, source, first_seen FROM jobs ORDER BY id"):
        j = jobs.setdefault(r["job_key"], {"first_seen": r["first_seen"], "source": r["source"]})
        j["latest"] = r["id"]
    return jobs


def _unhealthy(db) -> set[str]:
    """Sources with any non-ok status in their last 5 runs."""
    bad = set()
    for r in db.execute("SELECT DISTINCT source FROM source_runs"):
        recent = db.execute("""SELECT status FROM source_runs WHERE source=?
                               ORDER BY run_id DESC LIMIT 5""", (r["source"],)).fetchall()
        if any(x["status"] != "ok" for x in recent):
            bad.add(r["source"])
    return bad


def _jumpy(db, since: str) -> set[str]:
    """Sources whose listing size jumped by more than 20% between two
    consecutive successful runs since `since`. Usually a feed quirk (e.g. a
    keyword search returning a different set), not a real change in hiring."""
    jumpy = set()
    prev: dict[str, int] = {}
    for r in db.execute("""SELECT s.source, s.n_listed FROM source_runs s JOIN runs r ON r.id = s.run_id
                           WHERE s.status = 'ok' AND r.started >= ? ORDER BY r.started""", (since,)):
        p, n = prev.get(r["source"]), r["n_listed"] or 0
        if p and abs(n - p) > 0.2 * p:
            jumpy.add(r["source"])
        prev[r["source"]] = n
    return jumpy


def _pct(k: int, n: int) -> str:
    if n == 0:
        return "    -"
    p = f"{100 * k / n:3.0f}%"
    return f" {p}" if n >= MIN_N else f"({p})"


# ---------------------------------------------------------------------------

def companies(db, weeks: int) -> None:
    """Open adverts per company now vs. some weeks ago, plus freezes."""
    first_run = db.execute("SELECT MIN(started) s FROM runs").fetchone()["s"]
    latest = db.execute("SELECT MAX(started) s FROM runs").fetchone()["s"]
    then = max(_parse(latest) - timedelta(weeks=weeks), _parse(first_run))
    then_s = _iso(then)
    actual_days = (_parse(latest) - then).days
    print(f"== Companies: open adverts now vs {then_s[:10]} ({actual_days} days earlier) ==")
    if actual_days < weeks * 7:
        print(f"   Monitoring began {first_run[:10]}, so this compares with the first run, "
              f"not {weeks} weeks ago.")
    if actual_days < 28:
        print("   Under 4 weeks of history: changes below are mostly noise for now.")

    firsts = _first_runs(db)
    bad = _unhealthy(db)
    jumpy = _jumpy(db, then_s)
    rows = db.execute("""
        SELECT company, source,
          SUM(closed_at IS NULL)                                         AS open_now,
          SUM(first_seen <= :then AND (closed_at IS NULL OR closed_at > :then)) AS open_then,
          SUM(relevant AND closed_at IS NULL)                            AS rel_now,
          SUM(relevant AND first_seen <= :then AND (closed_at IS NULL OR closed_at > :then)) AS rel_then
        FROM jobs GROUP BY company, source""", {"then": then_s}).fetchall()

    # New adverts in the last 4 weeks, excluding each source's backlog.
    since4 = _iso(_parse(latest) - timedelta(weeks=4))
    new4: dict[str, int] = {}
    for r in db.execute("SELECT company, source, first_seen FROM jobs WHERE first_seen >= ?", (since4,)):
        if r["first_seen"] > firsts.get(r["source"], ""):
            new4[r["company"]] = new4.get(r["company"], 0) + 1

    # A company can span sources (rare); combine.
    agg: dict[str, dict] = {}
    for r in rows:
        a = agg.setdefault(r["company"], {"open_now": 0, "open_then": 0, "rel_now": 0,
                                          "rel_then": 0, "sources": set()})
        for k in ("open_now", "open_then", "rel_now", "rel_then"):
            a[k] += r[k] or 0
        a["sources"].add(r["source"])
        # Sources added after `then` have no "then" figure.
        if firsts.get(r["source"], "") > then_s:
            a["late"] = True

    print(f"\n   {'company':34} {'open then':>9} {'now':>6} {'change':>7}   "
          f"{'relevant then':>13} {'now':>4}  {'new (4 wk)':>10}")
    for name, a in sorted(agg.items(), key=lambda kv: -kv[1]["open_now"]):
        change = a["open_now"] - a["open_then"]
        pct = f"{100 * change / a['open_then']:+.0f}%" if a["open_then"] else "  new"
        flags = []
        if a["sources"] & bad:
            flags.append("source unhealthy")
        if a.get("late"):
            flags.append("added later")
        if a["sources"] & jumpy:
            flags.append("feed size jumped: check before trusting")
        print(f"   {name[:34]:34} {a['open_then']:9} {a['open_now']:6} {pct:>7}   "
              f"{a['rel_then']:13} {a['rel_now']:4}  {new4.get(name, 0):10}"
              f"{'  [' + ', '.join(flags) + ']' if flags else ''}")

    # Freeze: had a meaningful number open, now down by 70%+, and nothing new
    # posted in 4 weeks. Only for healthy sources with enough history.
    print("\n   Possible hiring freezes (was 5+ open, now down 70%+, nothing new in 4 weeks):")
    found = False
    if actual_days >= 28:
        for name, a in agg.items():
            if a["sources"] & (bad | jumpy) or a.get("late"):
                continue
            if a["open_then"] >= 5 and a["open_now"] <= 0.3 * a["open_then"] and not new4.get(name):
                print(f"     {name}: {a['open_then']} -> {a['open_now']}")
                found = True
    print("     none" if not found and actual_days >= 28 else
          "     (needs at least 4 weeks of history)" if not found else "")


def monthly(db) -> None:
    """New adverts per month, all and relevant, excluding backlog. Each job is
    counted once, at its first listing."""
    firsts = _first_runs(db)
    counts: dict[str, list[int]] = {}
    backlog = [0, 0]
    for r in db.execute("SELECT source, first_seen, relevant FROM jobs WHERE id = job_key"):
        if r["first_seen"] <= firsts.get(r["source"], ""):
            backlog[0] += 1
            backlog[1] += r["relevant"]
            continue
        c = counts.setdefault(r["first_seen"][:7], [0, 0])
        c[0] += 1
        c[1] += r["relevant"]
    print("\n== New adverts per month (each source's first-run backlog kept apart) ==")
    print(f"   {'month':10} {'all':>7} {'relevant':>9}")
    print(f"   {'backlog':10} {backlog[0]:7} {backlog[1]:9}")
    for m in sorted(counts):
        print(f"   {m:10} {counts[m][0]:7} {counts[m][1]:9}")
    print("   The current month is partial. Months also differ in length and in "
          "how many sources were active.")


def time_open(db) -> None:
    """How long adverts stay up before closing, for those posted after monitoring
    began. A job is timed from its first listing to the closure of its latest
    one; a listing that closed while the job carried on elsewhere is skipped."""
    firsts = _first_runs(db)
    jobs = _jobs(db)
    days: dict[int, list[float]] = {0: [], 1: []}
    for r in db.execute("""SELECT id, job_key, closed_at, relevant FROM jobs
                           WHERE closed_at IS NOT NULL AND close_reason IS NULL"""):
        j = jobs[r["job_key"]]
        if r["id"] != j["latest"]:
            continue   # the job was listed again later (e.g. moved source): not closed
        if j["first_seen"] <= firsts.get(j["source"], ""):
            continue   # backlog: true start date unknown
        d = (_parse(r["closed_at"]) - _parse(j["first_seen"])).total_seconds() / 86400
        days[r["relevant"]].append(d)
    print("\n== How long adverts stay open (posted and closed while monitored) ==")
    for rel, label in ((0, "other"), (1, "relevant")):
        xs = sorted(days[rel])
        if not xs:
            print(f"   {label:9} no closed adverts yet")
            continue
        med = xs[len(xs) // 2]
        print(f"   {label:9} {len(xs):5} closed, median {med:.0f} days")
    print("   Short times are underestimated early on: long-running adverts haven't closed yet.")


def skills(db, everywhere: bool = False) -> None:
    """Share of descriptions mentioning each term, by month: relevant adverts
    only, or with everywhere=True every advert whose text was saved."""
    firsts = _first_runs(db)
    jobs = _jobs(db)
    seen: set[int] = set()
    buckets: dict[str, list[str]] = {}
    for r in db.execute(f"""SELECT j.job_key, d.description FROM details d
                            JOIN jobs j ON j.id = d.job_id
                            WHERE d.description IS NOT NULL AND length(d.description) > 200
                            {'' if everywhere else 'AND j.relevant = 1'}
                            ORDER BY j.id"""):
        if r["job_key"] in seen:
            continue   # one description per job, from its earliest listing that has one
        seen.add(r["job_key"])
        j = jobs[r["job_key"]]
        key = "backlog" if j["first_seen"] <= firsts.get(j["source"], "") else j["first_seen"][:7]
        buckets.setdefault(key, []).append(_TAGS.sub(" ", r["description"]))
    cols = ["backlog"] + sorted(k for k in buckets if k != "backlog")
    scope = "every saved description, worldwide" if everywhere else "relevant adverts' descriptions"
    print(f"\n== Skills: % of {scope} mentioning each term ==")
    print(f"   Brackets = fewer than {MIN_N} adverts in that column.")
    print(f"   {'':28}" + "".join(f"{c:>9}" for c in cols))
    print(f"   {'adverts':28}" + "".join(f"{len(buckets.get(c, [])):9}" for c in cols))
    for label, rx in _COMPILED:
        line = f"   {label:28}"
        for c in cols:
            texts = buckets.get(c, [])
            line += f"{_pct(sum(1 for t in texts if rx.search(t)), len(texts)):>9}"
        print(line)


def company_history(db, name: str) -> None:
    """Week-by-week open adverts for companies matching a name."""
    matches = [r["company"] for r in db.execute(
        "SELECT DISTINCT company FROM jobs WHERE company LIKE ?", (f"%{name}%",))]
    if not matches:
        print(f"No company matches '{name}'.")
        return
    start = _parse(db.execute("SELECT MIN(started) s FROM runs").fetchone()["s"])
    end = _parse(db.execute("SELECT MAX(started) s FROM runs").fetchone()["s"])
    firsts = _first_runs(db)
    for company in matches:
        print(f"\n== {company}: open adverts each week ==")
        srcs = [r["source"] for r in db.execute("SELECT DISTINCT source FROM jobs WHERE company=?", (company,))]
        began = min(firsts.get(s, "") for s in srcs)
        if began > _iso(start):
            print(f"   (monitored from {began[:10]}; zeros before that mean not yet watched)")
        print(f"   {'date':10} {'all':>6} {'relevant':>9}")
        d = start
        while True:
            ds = _iso(d)
            r = db.execute("""SELECT SUM(first_seen <= :d AND (closed_at IS NULL OR closed_at > :d)) a,
                                     SUM(relevant AND first_seen <= :d AND (closed_at IS NULL OR closed_at > :d)) rel
                              FROM jobs WHERE company = :c""", {"d": ds, "c": company}).fetchone()
            print(f"   {ds[:10]:10} {r['a'] or 0:6} {r['rel'] or 0:9}")
            if d >= end:
                break
            d = min(d + timedelta(weeks=1), end)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--weeks", type=int, default=4, help="compare open adverts with this many weeks ago")
    ap.add_argument("--section", choices=["companies", "monthly", "time", "skills"],
                    help="show only one section")
    ap.add_argument("--company", help="week-by-week history for companies matching this name")
    ap.add_argument("--everywhere", action="store_true",
                    help="skills from every saved description, not just relevant adverts")
    args = ap.parse_args()

    if not DB_PATH.exists():
        print("No database yet. Run: python3 -m jobwatch.run")
        return
    db = store.connect(DB_PATH)

    if args.company:
        company_history(db, args.company)
        return
    sections = {"companies": lambda: companies(db, args.weeks), "monthly": lambda: monthly(db),
                "time": lambda: time_open(db), "skills": lambda: skills(db, args.everywhere)}
    for name, fn in sections.items():
        if args.section in (None, name):
            fn()


if __name__ == "__main__":
    main()
