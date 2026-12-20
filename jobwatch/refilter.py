"""Recalculate which stored adverts count as relevant, using the current
rules in filters.py. Run this after changing the rules. Adverts that become
relevant get their descriptions fetched on the next normal run (if still open).

Usage: python3 -m jobwatch.refilter
"""
from . import filters, store
from .run import DB_PATH


def main() -> None:
    db = store.connect(DB_PATH)
    before = db.execute("SELECT SUM(relevant) FROM jobs").fetchone()[0] or 0
    rows = db.execute("SELECT id, source, title, location FROM jobs").fetchall()
    for r in rows:
        if r["source"].startswith("Adzuna"):
            rel = filters.keyword_match(r["title"])   # region is the search country
        else:
            rel = filters.is_relevant(r["title"], r["location"])
        db.execute("UPDATE jobs SET relevant=? WHERE id=?", (int(rel), r["id"]))
    db.commit()
    after = db.execute("SELECT SUM(relevant) FROM jobs").fetchone()[0] or 0
    print(f"Relevant adverts: {before} -> {after} (of {len(rows)})")


if __name__ == "__main__":
    main()
