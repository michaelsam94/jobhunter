"""Config-driven scraper for boards that need a real browser:
Wellfound, FlexJobs, Monster, Upwork, Dice (see config/boards.yaml).

Flow per query:
  search page(s) -> collect links matching `link_pattern` -> skip URLs already in DB ->
  open each new detail page -> JSON-LD JobPosting (fallback: CSS selectors / page text).

When a site changes its layout you edit boards.yaml, not Python.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote_plus, urljoin

import yaml

from ..config import Settings
from .base import BlockedError, JobPosting, Scraper
from .browser import BrowserPool, human_scroll, human_type, pause, wait_out_challenge
from .jsonld import find_job_posting, to_fields

log = logging.getLogger(__name__)

SENIORITY = re.compile(r"\b(senior|sr\.?|junior|jr\.?|lead|staff|principal|mid|ii|iii)\b", re.I)
REMOTE_WORDS = {"remote", "anywhere", "worldwide", ""}


@dataclass
class LoginStep:
    action: str          # fill | click | wait | press
    selector: str = ""
    value: str = ""      # for fill: "email" | "password" | literal
    ms: int = 0


@dataclass
class LoginConfig:
    url: str
    steps: list[LoginStep]
    logged_in_selector: str = ""
    login_path_hint: str = "login"


@dataclass
class BoardConfig:
    name: str
    base_url: str
    search_url: str
    link_pattern: str
    remote_params: str = ""
    max_pages: int = 1
    scroll_times: int = 4
    wait_for: str = ""
    title_selector: str = "h1"
    company_selector: str = ""
    description_selector: str = ""
    ignore_location: bool = False
    slugify_query: bool = False
    login: LoginConfig | None = None
    enabled: bool = True
    extra: dict = field(default_factory=dict)


def load_board_configs(path: Path) -> dict[str, BoardConfig]:
    raw = yaml.safe_load(path.read_text()) or {}
    out = {}
    for name, c in raw.items():
        login = None
        if c.get("login"):
            lc = c["login"]
            login = LoginConfig(
                url=lc["url"],
                logged_in_selector=lc.get("logged_in_selector", ""),
                login_path_hint=lc.get("login_path_hint", "login"),
                steps=[LoginStep(**s) for s in lc.get("steps", [])],
            )
        known = set(BoardConfig.__dataclass_fields__) - {"name", "login", "extra"}
        out[name] = BoardConfig(
            name=name, login=login,
            **{k: v for k, v in c.items() if k in known},
            extra={k: v for k, v in c.items() if k not in known and k != "login"},
        )
    return out


def _slug(term: str) -> str:
    t = SENIORITY.sub(" ", term.lower())
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")


class BoardScraper(Scraper):
    def __init__(self, cfg: BoardConfig, pool: BrowserPool, settings: Settings):
        self.name = cfg.name
        self.cfg = cfg
        self.pool = pool
        self.s = settings
        self._login_checked = False
        self._link_re = re.compile(cfg.link_pattern)
        self._fetched: set[str] = set()

    # ------------------------------------------------------------ login
    async def _ensure_login(self, page):
        if self._login_checked or not self.cfg.login:
            return
        self._login_checked = True
        creds = self.s.credentials(self.name)
        if not creds:
            return
        lc = self.cfg.login
        await page.goto(lc.url, wait_until="domcontentloaded")
        await wait_out_challenge(page, self.s, self.name)
        await pause(self.s)
        if lc.login_path_hint not in page.url or (
            lc.logged_in_selector and await page.locator(lc.logged_in_selector).count()
        ):
            log.info("[%s] session already logged in", self.name)
            return
        email, password = creds
        for st in lc.steps:
            if st.action == "fill":
                val = {"email": email, "password": password}.get(st.value, st.value)
                await page.locator(st.selector).first.wait_for(timeout=15000)
                await human_type(page, st.selector, val)
            elif st.action == "click":
                await page.locator(st.selector).first.click()
            elif st.action == "press":
                await page.keyboard.press(st.value or "Enter")
            elif st.action == "wait":
                await page.wait_for_timeout(st.ms or 2000)
            await pause(self.s, 0.5)
        await page.wait_for_load_state("domcontentloaded")
        await wait_out_challenge(page, self.s, self.name)
        if lc.login_path_hint in page.url:
            log.warning("[%s] still on login page after submitting - 2FA/email code or wrong selectors. "
                        "Use scripts/capture_session.py to import a session instead.", self.name)
        else:
            log.info("[%s] logged in", self.name)

    # ------------------------------------------------------------ search
    def _search_urls(self, term: str, location: str) -> list[str]:
        remote = location.strip().lower() in REMOTE_WORDS
        mapped = (self.cfg.extra.get("query_map") or {}).get(term)
        q_slug = mapped or _slug(term)
        q = mapped or (_slug(term) if self.cfg.slugify_query else quote_plus(term))
        l = "" if (remote or self.cfg.ignore_location) else quote_plus(location)
        urls = []
        for page_no in range(1, max(1, self.cfg.max_pages) + 1):
            u = self.cfg.search_url.format(q=q, l=l, page=page_no, q_slug=q_slug)
            if self.s.remote_only and self.cfg.remote_params:
                u += self.cfg.remote_params
            urls.append(u)
            if "{page}" not in self.cfg.search_url:
                break
        return urls

    async def _collect_links(self, page) -> list[str]:
        hrefs = await page.eval_on_selector_all("a[href]", "els => els.map(e => e.getAttribute('href'))")
        links = []
        for h in hrefs:
            if h and self._link_re.search(h):
                links.append(urljoin(self.cfg.base_url, h.split("#")[0]))
        return list(dict.fromkeys(links))

    def reset_run(self):
        self._fetched.clear()

    async def search(self, term: str, location: str, known: set[str]) -> list[JobPosting]:
        ctx = await self.pool.context(self.name)
        page = await ctx.new_page()
        try:
            await self._ensure_login(page)
            links: list[str] = []
            for url in self._search_urls(term, location):
                if url in self._fetched:
                    continue  # another title already mapped to this page during this run
                self._fetched.add(url)
                log.info("[%s] %s", self.name, url)
                await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                await wait_out_challenge(page, self.s, self.name)
                if self.cfg.wait_for:
                    try:
                        await page.locator(self.cfg.wait_for).first.wait_for(timeout=15000)
                    except Exception:  # noqa: BLE001
                        pass
                await pause(self.s)
                await human_scroll(page, self.cfg.scroll_times)
                found = await self._collect_links(page)
                if not found and await page.locator("iframe[src*='captcha'], #px-captcha, .cf-turnstile").count():
                    raise BlockedError(f"{self.name}: captcha on search page")
                links.extend(found)
                if not found:
                    break
                await pause(self.s)

            links = [u for u in dict.fromkeys(links) if u not in known][: self.s.detail_pages_per_query]
            log.info("[%s] %d new job links for '%s'", self.name, len(links), term)

            jobs = []
            for link in links:
                try:
                    job = await self._detail(page, link)
                    if job and job.title:
                        jobs.append(job)
                except BlockedError:
                    raise
                except Exception as e:  # noqa: BLE001
                    log.warning("[%s] detail failed %s: %s", self.name, link, e)
                await pause(self.s)
            return jobs
        finally:
            await page.close()

    async def _text(self, page, selector: str) -> str:
        if not selector:
            return ""
        loc = page.locator(selector).first
        try:
            if await loc.count():
                return (await loc.inner_text(timeout=5000)).strip()
        except Exception:  # noqa: BLE001
            pass
        return ""

    async def _detail(self, page, url: str) -> JobPosting | None:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        await wait_out_challenge(page, self.s, self.name)
        await human_scroll(page, 2)

        scripts = await page.locator('script[type="application/ld+json"]').all_text_contents()
        jp = find_job_posting(scripts)
        if jp:
            f = to_fields(jp)
            if not f["description"] and self.cfg.description_selector:
                f["description"] = await self._text(page, self.cfg.description_selector)
            return JobPosting(source=self.name, url=url, **{**f, "apply_url": f["apply_url"] or url})

        # Fallback: selectors, then the main content text
        title = await self._text(page, self.cfg.title_selector)
        desc = await self._text(page, self.cfg.description_selector) or await self._text(page, "main") \
            or await self._text(page, "article") or await self._text(page, "body")
        company = await self._text(page, self.cfg.company_selector)
        if not title:
            return None
        return JobPosting(
            source=self.name, url=url, apply_url=url, title=title.splitlines()[0][:300],
            company=company.splitlines()[0][:300] if company else "",
            description=desc[:20000],
            is_remote=True if self.name == "upwork" else None,
        )
