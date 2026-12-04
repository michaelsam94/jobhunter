from __future__ import annotations

import html
import logging
from pathlib import Path

import httpx

from .config import Settings

log = logging.getLogger(__name__)


class Telegram:
    def __init__(self, s: Settings):
        self.enabled = bool(s.telegram_bot_token and s.telegram_chat_id)
        self.chat_id = s.telegram_chat_id
        self.base = f"https://api.telegram.org/bot{s.telegram_bot_token}"

    async def _post(self, method: str, **kw):
        if not self.enabled:
            return
        try:
            async with httpx.AsyncClient(timeout=60) as c:
                r = await c.post(f"{self.base}/{method}", **kw)
                if r.status_code != 200:
                    log.warning("telegram %s failed: %s", method, r.text[:200])
        except httpx.HTTPError as e:
            log.warning("telegram error: %s", e)

    async def text(self, msg: str):
        await self._post("sendMessage", data={
            "chat_id": self.chat_id, "text": msg[:4000], "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        })

    async def document(self, path: Path, caption: str = ""):
        if not path.exists():
            return
        with path.open("rb") as f:
            await self._post("sendDocument", data={"chat_id": self.chat_id, "caption": caption[:1000]},
                             files={"document": (path.name, f, "application/pdf")})

    async def job(self, job, dashboard_url: str = ""):
        e = html.escape
        lines = [
            f"<b>{e(job.title)}</b>",
            f"🏢 {e(job.company or '?')}  ·  📍 {e(job.location or '?')}",
            f"🔎 {e(job.source)}  ·  ⭐ <b>{job.score}</b>/100" + (f"  ·  💰 {e(job.salary)}" if job.salary else ""),
            "",
            e(job.score_reason[:1200]),
        ]
        if job.tailor_notes and "⚠" in job.tailor_notes:
            lines += ["", e(job.tailor_notes.split("\n")[0])]
        lines += ["", f'<a href="{e(job.apply_url or job.url)}">Apply</a>']
        if dashboard_url:
            lines[-1] += f'  ·  <a href="{e(dashboard_url)}">Dashboard</a>'
        await self.text("\n".join(lines))
        if job.cv_pdf_path:
            await self.document(Path(job.cv_pdf_path), "Tailored CV")
        if job.cover_letter_path:
            await self.document(Path(job.cover_letter_path), "Cover letter")
