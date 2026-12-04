"""LinkedIn, Indeed, Glassdoor, Google for Jobs and ZipRecruiter through python-jobspy.

JobSpy talks to the boards' guest/mobile endpoints over plain HTTP with TLS-fingerprint
impersonation, so no account is needed. LinkedIn is deliberately scraped logged-out:
automated activity on a logged-in account is the fastest way to get it restricted.
"""
from __future__ import annotations

import asyncio
import logging
import math
import random

from jobspy import scrape_jobs

from ..config import Settings
from .base import BlockedError, JobPosting, Scraper

log = logging.getLogger(__name__)

BLOCK_HINTS = ("429", "403", "blocked", "captcha", "rate limit", "too many requests")


def _s(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and math.isnan(v):
        return ""
    if isinstance(v, dict):  # Location model dumped as dict
        return ", ".join(str(x) for x in (v.get("city"), v.get("state"), v.get("country")) if x)
    return str(v)


def _salary(row) -> str:
    lo, hi, cur, iv = (row.get(k) for k in ("min_amount", "max_amount", "currency", "interval"))
    lo, hi = _s(lo), _s(hi)
    if not lo and not hi:
        return ""
    return f"{lo}-{hi} {_s(cur)} / {_s(iv)}".strip()


class JobSpyScraper(Scraper):
    def __init__(self, site: str, settings: Settings):
        self.name = site
        self.site = site
        self.s = settings

    def _kwargs(self, term: str, location: str) -> dict:
        s = self.s
        remote_loc = location.lower() in ("remote", "anywhere", "worldwide", "")
        kw: dict = dict(
            site_name=[self.site],
            search_term=term,
            results_wanted=s.results_per_query,
            description_format="markdown",
            verbose=0,
        )
        if s.uses_proxy(self.site):
            kw["proxies"] = random.sample(s.proxies, k=min(len(s.proxies), 5))
        if not remote_loc:
            kw["location"] = location

        if self.site == "indeed":
            # Indeed accepts only ONE of hours_old / (is_remote, job_type) / easy_apply.
            kw["hours_old"] = s.hours_old
            kw["country_indeed"] = s.country_indeed
            if remote_loc:
                kw["location"] = "remote"
        elif self.site == "linkedin":
            kw["hours_old"] = s.hours_old
            kw["is_remote"] = s.remote_only
            kw["linkedin_fetch_description"] = True  # slower but needed for scoring/tailoring
        elif self.site == "google":
            when = "since yesterday" if s.hours_old <= 24 else "in the last week"
            where = "remote" if remote_loc else f"near {location}"
            kw["google_search_term"] = f"{term} jobs {where} {when}"
        else:  # glassdoor, zip_recruiter
            kw["hours_old"] = s.hours_old
            kw["is_remote"] = s.remote_only
            if self.site == "glassdoor":
                kw["country_indeed"] = s.country_indeed
        return kw

    async def search(self, term: str, location: str, known: set[str]) -> list[JobPosting]:
        kw = self._kwargs(term, location)
        df = await asyncio.to_thread(scrape_jobs, **kw)

        errors = (df.attrs or {}).get("errors", {}) if hasattr(df, "attrs") else {}
        if errors and df.empty:
            msg = "; ".join(f"{k}: {v}" for k, v in errors.items())
            if "no job data returned" in msg.lower():
                # Google returned a page without job cards (no results, or a consent/captcha page).
                # Treat as an empty result, not a failure, so it does not flood the log every run.
                log.info("[%s] no results for '%s'", self.site, term)
                return []
            if any(h in msg.lower() for h in BLOCK_HINTS):
                raise BlockedError(msg)
            raise RuntimeError(msg)

        out: list[JobPosting] = []
        for row in df.to_dict(orient="records"):
            url = _s(row.get("job_url"))
            if not url:
                continue
            out.append(JobPosting(
                source=self.site,
                external_id=_s(row.get("id")),
                title=_s(row.get("title")),
                company=_s(row.get("company")),
                location=_s(row.get("location")),
                url=url,
                apply_url=_s(row.get("job_url_direct")) or url,
                description=_s(row.get("description")),
                salary=_salary(row),
                is_remote=bool(row["is_remote"]) if _s(row.get("is_remote")) else None,
                posted_at=_s(row.get("date_posted")),
            ))
        return out
