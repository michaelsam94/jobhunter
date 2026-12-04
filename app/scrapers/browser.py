"""Stealth browser layer used by the browser-based boards.

Anti-bot measures, in order of impact:
  1. patchright  - a Playwright fork that removes the automation leaks (Runtime.enable,
                   navigator.webdriver, console API hooks) that Cloudflare/DataDome look for.
  2. Headful under Xvfb (HEADLESS=false in Docker) - headless Chrome has a different fingerprint.
  3. Persistent profile per board - cookies, localStorage and clearance tokens survive restarts,
                   so you look like a returning visitor, not a fresh bot every 30 minutes.
  4. Sticky residential proxy per board (PROXIES), rotated only after a block.
  5. Human pacing - random delays, incremental scrolling, mouse movement.
  6. Backoff - if a CAPTCHA wall appears and does not clear by itself, the board is paused
     (BLOCK_COOLDOWN_MINUTES, doubling on repeats) and you get a Telegram alert. We do NOT
     solve CAPTCHAs; hammering a board that has flagged you only burns the IP and account.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
from urllib.parse import urlparse, unquote

from ..config import Settings
from .base import BlockedError

try:  # patchright is a drop-in replacement for playwright with stealth patches
    from patchright.async_api import BrowserContext, Page, async_playwright
except ImportError:  # pragma: no cover - local dev fallback
    from playwright.async_api import BrowserContext, Page, async_playwright

log = logging.getLogger(__name__)

CHALLENGE_TITLES = (
    "just a moment", "attention required", "access denied", "pardon our interruption",
    "are you a robot", "security check", "verify you are human", "please wait",
)
CHALLENGE_BODY = (
    "captcha-delivery.com", "challenges.cloudflare.com", "px-captcha", "cf-chl-",
    "verify you are human", "checking your browser", "unusual traffic",
    "press & hold", "press and hold", "enable javascript and cookies to continue",
)


def proxy_dict(url: str) -> dict:
    p = urlparse(url)
    d = {"server": f"{p.scheme or 'http'}://{p.hostname}:{p.port}"}
    if p.username:
        d["username"] = unquote(p.username)
    if p.password:
        d["password"] = unquote(p.password)
    return d


class BrowserPool:
    """One persistent Chromium context per board, created lazily."""

    def __init__(self, settings: Settings):
        self.s = settings
        self._pw = None
        self._ctx: dict[str, BrowserContext] = {}
        self._proxy_idx: dict[str, int] = {}
        self._lock = asyncio.Lock()

    async def _start(self):
        if self._pw is None:
            self._pw = await async_playwright().start()

    def _pick_proxy(self, board: str) -> dict | None:
        if board == "apply":
            if not (self.s.proxies and self.s.apply_use_proxy):
                return None
        elif not self.s.uses_proxy(board):
            return None
        if board not in self._proxy_idx:
            self._proxy_idx[board] = random.randrange(len(self.s.proxies))
        return proxy_dict(self.s.proxies[self._proxy_idx[board] % len(self.s.proxies)])

    async def context(self, board: str) -> BrowserContext:
        async with self._lock:
            if board in self._ctx:
                return self._ctx[board]
            await self._start()
            profile = self.s.browser_dir / board
            profile.mkdir(parents=True, exist_ok=True)
            kwargs = dict(
                user_data_dir=str(profile),
                headless=self.s.headless,
                no_viewport=True,          # real window size; fixed viewports are a fingerprint
                locale="en-US",
                args=["--start-maximized"],  # patchright handles the automation flags itself
            )
            if self.s.browser_channel and self.s.browser_channel != "chromium":
                kwargs["channel"] = self.s.browser_channel
            proxy = self._pick_proxy(board)
            if proxy:
                kwargs["proxy"] = proxy
            ctx = await self._pw.chromium.launch_persistent_context(**kwargs)
            await self._import_session(board, ctx)
            self._ctx[board] = ctx
            return ctx

    async def _import_session(self, board: str, ctx: BrowserContext):
        """Cookies captured on your own machine with scripts/capture_session.py."""
        f = self.s.sessions_dir / f"{board}.json"
        if f.exists():
            try:
                state = json.loads(f.read_text())
                await ctx.add_cookies(state.get("cookies", []))
                log.info("[%s] imported %d session cookies", board, len(state.get("cookies", [])))
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] could not import session: %s", board, e)

    async def rotate(self, board: str):
        """Drop the context and move to the next proxy (called after a block)."""
        async with self._lock:
            ctx = self._ctx.pop(board, None)
            if ctx:
                await ctx.close()
            if self.s.proxies:
                self._proxy_idx[board] = self._proxy_idx.get(board, 0) + 1

    async def close(self):
        for ctx in list(self._ctx.values()):
            try:
                await ctx.close()
            except Exception:  # noqa: BLE001
                pass
        self._ctx.clear()
        if self._pw:
            await self._pw.stop()
            self._pw = None


# ---------------------------------------------------------------- human-like helpers

async def pause(s: Settings, factor: float = 1.0):
    await asyncio.sleep(random.uniform(s.min_delay_ms, s.max_delay_ms) / 1000 * factor)


async def human_scroll(page: Page, times: int = 4):
    for _ in range(times):
        try:
            await page.mouse.move(random.randint(100, 900), random.randint(150, 650), steps=random.randint(5, 15))
            await page.mouse.wheel(0, random.randint(500, 1100))
        except Exception:  # noqa: BLE001
            return
        await asyncio.sleep(random.uniform(0.6, 1.6))


async def human_type(page: Page, selector: str, text: str):
    loc = page.locator(selector).first
    await loc.click()
    await asyncio.sleep(random.uniform(0.2, 0.6))
    await loc.press_sequentially(text, delay=random.randint(60, 140))


async def is_challenge(page: Page) -> bool:
    try:
        title = (await page.title()).lower()
        if any(t in title for t in CHALLENGE_TITLES):
            return True
        html = (await page.content())[:300_000].lower()
        return any(m in html for m in CHALLENGE_BODY) and len(html) < 60_000
    except Exception:  # noqa: BLE001 - page navigating
        return False


async def wait_out_challenge(page: Page, s: Settings, board: str):
    """Give JS challenges (Cloudflare 'Just a moment') time to clear by themselves."""
    if not await is_challenge(page):
        return
    log.info("[%s] challenge page detected, waiting up to %ss", board, s.challenge_wait_seconds)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + s.challenge_wait_seconds
    while loop.time() < deadline:
        await asyncio.sleep(2)
        try:
            await page.mouse.move(random.randint(200, 800), random.randint(200, 600), steps=8)
        except Exception:  # noqa: BLE001
            pass
        if not await is_challenge(page):
            log.info("[%s] challenge cleared", board)
            return
    raise BlockedError(f"{board}: bot challenge did not clear ({page.url})")
