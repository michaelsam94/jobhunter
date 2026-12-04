"""Find the real application form behind a job link.

Supported: Greenhouse, Lever, Ashby (most remote/startup tech roles use one of them).
Job-board pages (LinkedIn, Indeed, Dice...) are not applied through: they need your logged-in
account, and automated applying is what gets accounts restricted.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

ATS_PATTERNS = {
    "greenhouse": re.compile(r"(boards|job-boards)(\.eu)?\.greenhouse\.io/|greenhouse\.io/embed/job_app", re.I),
    "lever": re.compile(r"jobs\.(eu\.)?lever\.co/[^/]+/[0-9a-f-]{20,}", re.I),
    "ashby": re.compile(r"jobs\.ashbyhq\.com/[^/]+/[0-9a-f-]{20,}", re.I),
}

BOARD_DOMAINS = {
    "linkedin.com": "LinkedIn", "indeed.com": "Indeed", "glassdoor.com": "Glassdoor",
    "ziprecruiter.com": "ZipRecruiter", "dice.com": "Dice", "wellfound.com": "Wellfound",
    "upwork.com": "Upwork", "flexjobs.com": "FlexJobs", "monster.com": "Monster",
    "myworkdayjobs.com": "Workday", "smartrecruiters.com": "SmartRecruiters",
    "icims.com": "iCIMS", "taleo.net": "Taleo", "successfactors": "SuccessFactors",
}


@dataclass
class Target:
    ats: str          # greenhouse | lever | ashby
    url: str          # page that contains the form


def detect(url: str) -> str | None:
    for name, rx in ATS_PATTERNS.items():
        if rx.search(url or ""):
            return name
    return None


def board_name(url: str) -> str | None:
    host = (urlparse(url).hostname or "").lower()
    for dom, name in BOARD_DOMAINS.items():
        if dom in host:
            return name
    return None


def form_url(ats: str, url: str) -> str:
    """Normalise a job URL to the URL of its application form."""
    url = url.split("#")[0]
    if ats == "lever":
        m = re.search(r"(https?://jobs\.(?:eu\.)?lever\.co/[^/]+/[0-9a-f-]{20,})", url, re.I)
        return (m.group(1) if m else url.rstrip("/")) + "/apply"
    if ats == "ashby":
        m = re.search(r"(https?://jobs\.ashbyhq\.com/[^/]+/[0-9a-f-]{20,})", url, re.I)
        return (m.group(1) if m else url.rstrip("/")) + "/application"
    return url  # greenhouse: the form is on the job page (or the embed URL)


async def resolve(page, url: str) -> Target | str:
    """Return a Target, or a human-readable reason why it cannot be auto-applied."""
    if ats := detect(url):
        return Target(ats, form_url(ats, url))
    if name := board_name(url):
        return f"application is on {name}, not a supported company form"

    await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    await page.wait_for_timeout(2500)
    if ats := detect(page.url):                      # redirected to the ATS
        return Target(ats, form_url(ats, page.url))
    for frame in page.frames:                        # embedded ATS iframe on a careers page
        if ats := detect(frame.url):
            return Target(ats, form_url(ats, frame.url))
    hrefs = await page.eval_on_selector_all("a[href]", "els => els.map(e => e.href)")
    for h in hrefs:                                  # "Apply" link pointing to the ATS
        if ats := detect(h):
            return Target(ats, form_url(ats, h))
    if name := board_name(page.url):
        return f"application is on {name}, not a supported company form"
    return f"unsupported application site ({urlparse(page.url).hostname})"
