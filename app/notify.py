from __future__ import annotations

import asyncio
import html
import json
import logging
from pathlib import Path
from typing import Awaitable, Callable

import httpx

from .config import Settings

log = logging.getLogger(__name__)
e = html.escape


class Telegram:
    def __init__(self, s: Settings):
        self.s = s
        self.enabled = bool(s.telegram_bot_token and s.telegram_chat_id)
        self.chat_id = str(s.telegram_chat_id)
        self.base = f"https://api.telegram.org/bot{s.telegram_bot_token}"

    async def _post(self, method: str, timeout: float = 60, **kw) -> dict:
        if not self.enabled:
            return {}
        try:
            async with httpx.AsyncClient(timeout=timeout) as c:
                r = await c.post(f"{self.base}/{method}", **kw)
                if r.status_code != 200:
                    log.warning("telegram %s failed: %s", method, r.text[:200])
                    return {}
                return r.json().get("result") or {}
        except httpx.HTTPError as ex:
            log.warning("telegram error: %s", ex)
            return {}

    async def text(self, msg: str, markup: dict | None = None) -> dict:
        data = {"chat_id": self.chat_id, "text": msg[:4000], "parse_mode": "HTML",
                "disable_web_page_preview": "true"}
        if markup:
            data["reply_markup"] = json.dumps(markup)
        return await self._post("sendMessage", data=data)

    async def document(self, path: Path, caption: str = ""):
        if not path.exists():
            return
        with path.open("rb") as f:
            await self._post("sendDocument", data={"chat_id": self.chat_id, "caption": caption[:1000]},
                             files={"document": (path.name, f, "application/pdf")})

    async def photo(self, path: Path, caption: str = ""):
        if not path.exists():
            return
        with path.open("rb") as f:
            r = await self._post("sendPhoto", data={"chat_id": self.chat_id, "caption": caption[:1000],
                                                     "parse_mode": "HTML"},
                                 files={"photo": (path.name, f, "image/png")})
        if not r:  # very tall screenshots are rejected as photos; send as a file instead
            with path.open("rb") as f:
                await self._post("sendDocument", data={"chat_id": self.chat_id, "caption": caption[:1000],
                                                        "parse_mode": "HTML"},
                                 files={"document": (path.name, f, "image/png")})

    # ------------------------------------------------------------ job messages
    def _apply_buttons(self, job) -> dict:
        rows = []
        if self.s.auto_apply_enabled:
            rows.append([{"text": "✅ Apply", "callback_data": f"apply:{job.id}"},
                         {"text": "❌ Skip", "callback_data": f"skip:{job.id}"}])
        rows.append([{"text": "🔗 Open job", "url": job.apply_url or job.url}])
        return {"inline_keyboard": rows}

    async def job(self, job) -> int | None:
        lines = [
            f"<b>{e(job.title)}</b>",
            f"🏢 {e(job.company or '?')}  ·  📍 {e(job.location or '?')}",
            f"🔎 {e(job.source)}  ·  ⭐ <b>{job.score}</b>/100" + (f"  ·  💰 {e(job.salary)}" if job.salary else ""),
            "",
            e(job.score_reason[:1200]),
        ]
        if job.tailor_notes and "⚠" in job.tailor_notes:
            lines += ["", e(job.tailor_notes.split("\n")[0])]
        if job.cv_pdf_path:
            await self.document(Path(job.cv_pdf_path), f"Tailored CV · {job.company}")
        if job.cover_letter_path:
            await self.document(Path(job.cover_letter_path), "Cover letter")
        msg = await self.text("\n".join(lines), self._apply_buttons(job))  # last, so buttons sit at the bottom
        return msg.get("message_id")

    async def set_buttons(self, job, status_text: str | None):
        """Replace the Apply/Skip buttons on the job message with a status label."""
        if not job.tg_message_id:
            return
        rows = [[{"text": status_text, "callback_data": "noop"}]] if status_text else []
        rows.append([{"text": "🔗 Open job", "url": job.apply_url or job.url}])
        await self._post("editMessageReplyMarkup", json={
            "chat_id": self.chat_id, "message_id": job.tg_message_id,
            "reply_markup": {"inline_keyboard": rows}})

    async def apply_result(self, job):
        from .db import JobStatus
        icon, label = {
            JobStatus.APPLIED: ("✅", "Applied"),
            JobStatus.NEEDS_MANUAL: ("✋", "Apply manually"),
            JobStatus.APPLY_FAILED: ("⚠️", "Apply failed"),
        }.get(job.status, ("ℹ️", job.status))
        await self.set_buttons(job, f"{icon} {label}")
        msg = (f"{icon} <b>{label}</b>: {e(job.title)} · {e(job.company or '?')}\n\n"
               f"{e(job.apply_result[:3000])}")
        if job.status != JobStatus.APPLIED:
            msg += f'\n\n<a href="{e(job.apply_url or job.url)}">Open application</a>'
        await self.text(msg)
        if job.apply_screenshot:
            await self.photo(Path(job.apply_screenshot), f"{label} · {e(job.company or '')}")

    # ------------------------------------------------------------ button presses
    async def poll(self, handler: Callable[[str, str], Awaitable[str]]):
        """Long-poll for Apply/Skip taps. Only callbacks from TELEGRAM_CHAT_ID are accepted."""
        if not self.enabled:
            return
        offset = 0
        await self._post("deleteWebhook")
        while True:
            try:
                updates = await self._post_list("getUpdates", offset, timeout=75)
            except asyncio.CancelledError:
                raise
            except Exception as ex:  # noqa: BLE001
                log.warning("telegram poll error: %s", ex)
                await asyncio.sleep(10)
                continue
            for u in updates:
                offset = max(offset, u["update_id"] + 1)
                cq = u.get("callback_query")
                if not cq:
                    continue
                chat = str(((cq.get("message") or {}).get("chat") or {}).get("id", ""))
                if chat != self.chat_id:
                    await self._post("answerCallbackQuery", data={"callback_query_id": cq["id"], "text": "Not allowed"})
                    continue
                data = cq.get("data") or ""
                try:
                    reply = await handler(*data.split(":", 1)) if ":" in data else ""
                except Exception as ex:  # noqa: BLE001
                    log.exception("callback failed")
                    reply = f"error: {ex}"
                await self._post("answerCallbackQuery", data={"callback_query_id": cq["id"], "text": reply[:190]})

    async def _post_list(self, method: str, offset: int, timeout: float) -> list:
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.post(f"{self.base}/{method}", json={
                "offset": offset, "timeout": 60, "allowed_updates": ["callback_query"]})
            r.raise_for_status()
            return r.json().get("result", [])
