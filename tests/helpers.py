"""Shared test helpers: a throwaway database and a fake source."""
from __future__ import annotations

import tempfile
from pathlib import Path

from jobwatch import adapters, store
from jobwatch.adapters import Listing


def temp_db():
    """A fresh database in a temporary folder (deleted with the returned dir)."""
    tmp = tempfile.TemporaryDirectory()
    db = store.connect(Path(tmp.name) / "jobs.db")
    return db, tmp


def listing(ext_id: str, title: str = "Automation Scientist",
            location: str = "London, United Kingdom") -> Listing:
    return Listing(ext_id=ext_id, title=title, location=location,
                   url=f"https://example.com/jobs/{ext_id}")


class FakeSource:
    """Stands in for a platform adapter: each run returns whatever `adverts`
    holds at the time, or raises if `fail` is set. Never touches the network."""
    ats = "fake"

    def __init__(self):
        self.adverts: list[Listing] = []
        self.fail = False
        adapters.LISTERS[self.ats] = self.list

    def list(self, slug):
        if self.fail:
            raise ConnectionError("feed unreachable")
        return list(self.adverts)

    def remove(self):
        adapters.LISTERS.pop(self.ats, None)
