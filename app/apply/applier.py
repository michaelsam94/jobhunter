"""Background apply worker: one application at a time, results reported to Telegram."""
from __future__ import annotations

import asyncio
import logging
import random
from datetime import timedelta
from pathlib import Path

from sqlalchemy import func, select

from ..config import Settings
from ..db import Job, JobStatus, session, utcnow
from ..llm.openrouter import OpenRouter
from ..notify import Telegram
from ..scrapers.browser import BrowserPool, wait_out_challenge
from . import ats
from .form import (EXTRACT_JS, NEEDS_HUMAN, fill, group_fields, llm_answers, rule_answer,
                   submit_and_verify)
from .profile import load_profile

log = logging.getLogger(__name__)


class Applier:
    def __init__(self, settings: Settings, pool: BrowserPool, tg: Telegram):
        self.s = settings
        self.pool = pool
        self.tg = tg
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------ queue
    def start(self):
        if not self._task:
            self._task = asyncio.create_task(self._worker())
            with session() as s:  # resume anything interrupted by a restart
                for j in s.scalars(select(Job).where(Job.status.in_([JobStatus.APPLY_QUEUED, JobStatus.APPLYING]))):
                    self.queue.put_nowait(j.id)

    async def stop(self):
        if self._task:
            self._task.cancel()

    def enqueue(self, job_id: str) -> str:
        with session() as s:
            j = s.get(Job, job_id)
            if not j:
                return "job not found"
            if j.status in (JobStatus.APPLIED, JobStatus.APPLYING, JobStatus.APPLY_QUEUED):
                return f"already {j.status}"
            dup = s.scalars(select(Job).where(Job.dedupe_key == j.dedupe_key, Job.id != j.id,
                                              Job.status == JobStatus.APPLIED)).first()
            if dup:
                return f"already applied to this role via {dup.source}"
            j.status = JobStatus.APPLY_QUEUED
            s.commit()
        self.queue.put_nowait(job_id)
        return "queued"

    def _applied_today(self) -> int:
        with session() as s:
            return s.scalar(select(func.count()).select_from(Job).where(
                Job.status == JobStatus.APPLIED, Job.applied_at >= utcnow() - timedelta(days=1))) or 0

    async def _worker(self):
        while True:
            jid = await self.queue.get()
            try:
                await self._apply(jid)
            except Exception as e:  # noqa: BLE001
                log.exception("apply crashed for %s", jid)
                self._finish(jid, JobStatus.APPLY_FAILED, f"internal error: {e}", "")
                await self._report(jid)
            await asyncio.sleep(random.uniform(20, 60))  # space out submissions

    # ------------------------------------------------------------ one application
    def _finish(self, jid: str, status: str, result: str, shot: str):
        with session() as s:
            j = s.get(Job, jid)
            j.status, j.apply_result = status, result[:2000]
            if shot:
                j.apply_screenshot = shot
            if status == JobStatus.APPLIED:
                j.applied_at = utcnow()
            s.commit()

    async def _apply(self, jid: str):
        with session() as s:
            job = s.get(Job, jid)
            if not job or job.status not in (JobStatus.APPLY_QUEUED, JobStatus.APPLYING):
                return
            job.status = JobStatus.APPLYING
            s.commit()
        await self.tg.set_buttons(job, "⏳ Applying…")

        if self._applied_today() >= self.s.max_applies_per_day:
            self._finish(jid, JobStatus.NEEDS_MANUAL, f"daily limit of {self.s.max_applies_per_day} applications reached", "")
            return await self._report(jid)
        if not job.cv_pdf_path or not Path(job.cv_pdf_path).exists():
            self._finish(jid, JobStatus.NEEDS_MANUAL, "no tailored CV PDF for this job", "")
            return await self._report(jid)
        try:
            profile = load_profile(self.s.applicant_profile)
        except (FileNotFoundError, ValueError) as e:
            self._finish(jid, JobStatus.NEEDS_MANUAL, str(e), "")
            return await self._report(jid)

        shot = str(Path(job.cv_pdf_path).parent / "apply.png")
        ctx = await self.pool.context("apply")
        page = await ctx.new_page()
        try:
            target = await ats.resolve(page, job.apply_url or job.url)
            if isinstance(target, str):
                self._finish(jid, JobStatus.NEEDS_MANUAL, target, "")
                return await self._report(jid)

            log.info("[apply] %s via %s: %s", job.title, target.ats, target.url)
            await page.goto(target.url, wait_until="domcontentloaded", timeout=60000)
            await wait_out_challenge(page, self.s, "apply")
            await page.wait_for_timeout(2000)
            raw = await page.evaluate(EXTRACT_JS)
            if len(raw) < 3:  # form hidden behind an "Apply" button
                for sel in ('a:has-text("Apply for this job")', 'button:has-text("Apply for this job")',
                            'a:has-text("Apply now")', 'button:has-text("Apply")', 'a:has-text("Apply")'):
                    b = page.locator(sel)
                    if await b.count():
                        await b.first.click()
                        await page.wait_for_timeout(2500)
                        break
                raw = await page.evaluate(EXTRACT_JS)
            fields = group_fields(raw)
            if not any(f.kind == "file" for f in fields) or len(fields) < 3:
                await page.screenshot(path=shot, full_page=True)
                self._finish(jid, JobStatus.NEEDS_MANUAL, "could not find the application form", shot)
                return await self._report(jid)

            cv_text = Path(job.cv_md_path).read_text() if job.cv_md_path and Path(job.cv_md_path).exists() else ""
            cover_txt_path = Path(job.cv_md_path).parent / "cover_letter.txt" if job.cv_md_path else None
            cover_text = cover_txt_path.read_text() if cover_txt_path and cover_txt_path.exists() else ""
            files = {"cv": Path(job.cv_pdf_path),
                     "cover": Path(job.cover_letter_path) if job.cover_letter_path else None}

            for f in fields:
                f.answer = rule_answer(f, profile, files, cover_text)
                if f.answer is not None:
                    f.source = "rule"
            if self.s.openrouter_api_key:
                llm = OpenRouter(self.s)
                try:
                    await llm_answers(llm, self.s.answer_model or self.s.tailoring_model, fields,
                                      cv_text or self.s.cv_path.read_text(), profile, job)
                finally:
                    await llm.close()

            unresolved = [f for f in fields if f.required and f.answer in (None, NEEDS_HUMAN)]
            if unresolved:
                await page.screenshot(path=shot, full_page=True)
                qs = "\n".join(f"• {f.label}" + (f" [{' / '.join(f.options[:6])}]" if f.options else "")
                               for f in unresolved)
                self._finish(jid, JobStatus.NEEDS_MANUAL,
                             f"required questions I can't answer from your CV/profile:\n{qs}\n"
                             f"Add answers under extra_answers in applicant.yaml to automate these next time.", shot)
                return await self._report(jid)

            failed = []
            for f in fields:
                if not await fill(page, f) and f.required:
                    failed.append(f.label)
                await page.wait_for_timeout(random.randint(150, 450))
            if failed:
                await page.screenshot(path=shot, full_page=True)
                self._finish(jid, JobStatus.NEEDS_MANUAL, "could not fill: " + "; ".join(failed[:6]), shot)
                return await self._report(jid)

            answered = "\n".join(f"• {f.label[:80]} → {str(f.answer)[:80]}" for f in fields
                                 if f.source == "llm" and f.answer not in ("", NEEDS_HUMAN))
            if self.s.apply_dry_run:
                await page.screenshot(path=shot, full_page=True)
                self._finish(jid, JobStatus.NEEDS_MANUAL, "DRY RUN: form filled, not submitted.\n" + answered, shot)
                return await self._report(jid)

            ok, msg = await submit_and_verify(page)
            await page.screenshot(path=shot, full_page=True)
            if ok:
                self._finish(jid, JobStatus.APPLIED, f"{msg} via {target.ats}" + (f"\nAI-answered:\n{answered}" if answered else ""), shot)
            else:
                self._finish(jid, JobStatus.APPLY_FAILED, f"{msg} ({target.ats})", shot)
            await self._report(jid)
        finally:
            await page.close()

    async def _report(self, jid: str):
        with session() as s:
            job = s.get(Job, jid)
        await self.tg.apply_result(job)
