from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class JobPosting:
    source: str
    title: str
    url: str
    company: str = ""
    location: str = ""
    description: str = ""
    apply_url: str = ""
    salary: str = ""
    is_remote: bool | None = None
    posted_at: str = ""
    external_id: str = ""
    extra: dict = field(default_factory=dict)


class BlockedError(Exception):
    """The board served a CAPTCHA / bot wall we could not pass. Triggers a cooldown."""


class Scraper(ABC):
    name: str

    @abstractmethod
    async def search(self, term: str, location: str, known: set[str]) -> list[JobPosting]:
        """Return postings for one query. `known` = URLs already in the DB (skip detail fetches)."""

    async def close(self) -> None:  # pragma: no cover
        pass
