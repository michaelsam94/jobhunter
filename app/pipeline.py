"""One run = crawl all boards -> filter -> LLM score -> tailor CV -> notify."""
from __future__ import annotations

import asyncio
import html
import logging
import random
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from .config import Settings
from .db import BoardState, Job, JobStatus, dedupe_key, job_id, known_urls, session, utcnow
from .llm.openrouter import LLMConfigError, LLMTransientError, OpenRouter, make_llm
from .llm.tailor import score_job, tailor_cv
from .notify import Telegram
from .render import md_to_html, render_pdfs, text_to_html
from .scrapers.base import BlockedError, JobPosting, Scraper
from .scrapers.boards import BoardScraper, load_board_configs
from .scrapers.browser import BrowserPool
from .scrapers.jobspy_scraper import JobSpyScraper

log = logging.getLogger(__name__)

JOBSPY_SITES = {"linkedin", "indeed", "glassdoor", "google", "zip_recruiter"}
ALERT_EVERY = timedelta(hours=6)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _safe(s: str, n: int = 40) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", s or "").strip("_")[:n] or "x"


class Pipeline:
    def __init__(self, settings: Settings, applier=None, pool: BrowserPool | None = None,
                 tg: Telegram | None = None):
        self.s = settings
        self.pool = pool or BrowserPool(settings)
        self.tg = tg or Telegram(settings)
        self.applier = applier
        self.lock = asyncio.Lock()
        self.scrapers: list[Scraper] = self._build_scrapers()
        self.last_run: dict = {}

    def _build_scrapers(self) -> list[Scraper]:
        out: list[Scraper] = []
        boards = load_board_configs(self.s.boards_config) if self.s.boards_config.exists() else {}
        for src in self.s.sources:
            if src in JOBSPY_SITES:
                out.append(JobSpyScraper(src, self.s))
            elif src in boards and boards[src].enabled:
                out.append(BoardScraper(boards[src], self.pool, self.s))
            else:
                log.warning("source %s has no config, skipped", src)
        return out

    # ================================================================ run
    async def run(self):
        if self.lock.locked():
            log.info("previous run still in progress, skipping")
            return
        async with self.lock:
            started = utcnow()
            stats = {"started": started.isoformat(), "new": 0, "scored": 0, "tailored": 0,
                     "notified": 0, "boards": {}}
            try:
                # 1) jobs already waiting are scored/tailored/notified first, so a slow crawl or a
                #    restart never delays them; 2) crawl; 3) process what the crawl found.
                await self._process(stats)
                await self.crawl(stats)
                await self._process(stats)
            except Exception as e:  # noqa: BLE001
                log.exception("run failed")
                stats["error"] = str(e)
            stats["seconds"] = round((utcnow() - started).total_seconds())
            self.last_run = stats
            log.info("run finished: %s", {k: v for k, v in stats.items() if k != "boards"})

    async def _process(self, stats: dict):
        cv = self._load_cv()
        if not cv:
            stats["error"] = f"CV not found at {self.s.cv_path} - jobs are not scored"
        elif not self.s.llm_api_key:
            key = "GEMINI_API_KEY" if self.s.llm_provider == "gemini" else "OPENROUTER_API_KEY"
            stats["error"] = f"{key} is empty - jobs are not scored"
        else:
            llm = make_llm(self.s)
            try:
                self._requeue_llm_errors()
                await llm.check_models(self.s.scoring_model, self.s.tailoring_model,
                                       self.s.answer_model or self.s.tailoring_model)
                stats["scored"] = stats.get("scored", 0) + await self.evaluate(llm, cv)
                stats["tailored"] = stats.get("tailored", 0) + await self.tailor(llm, cv)
                stats.pop("error", None)
            except LLMConfigError as e:
                stats["error"] = f"LLM config: {e}"
                log.error("LLM configuration problem, scoring paused: %s", e)
                await self._alert("llm", f"🛑 <b>AI model problem - jobs are not being scored</b>\n{html.escape(str(e))[:1500]}")
            finally:
                u = stats.setdefault("llm_usage", {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0})
                for k in u:
                    u[k] += llm.usage.get(k, 0)
                await llm.close()
        stats["notified"] = stats.get("notified", 0) + await self.notify()

    def _requeue_llm_errors(self):
        """Jobs that failed because of a bad model/key (older versions marked them ERROR) get retried."""
        with session() as s:
            for j in s.scalars(select(Job).where(Job.status == JobStatus.ERROR,
                                                 Job.error.like("score:%"))):
                if any(k in j.error for k in ("404", "401", "402", "429", "500", "502", "503", "504",
                                               "OpenRouter", "Gemini", "Unterminated", "Expecting",
                                               "unparseable", "JSON", "overloaded", "UNAVAILABLE")):
                    j.status, j.error = JobStatus.NEW, ""
            s.commit()

    async def _alert(self, key: str, msg: str):
        """Telegram alert, at most once per ALERT_EVERY per key."""
        with session() as s:
            st = self._board_state(s, f"_alert_{key}")
            if st.last_alert and _aware(st.last_alert) > utcnow() - ALERT_EVERY:
                return
            st.last_alert = utcnow()
            s.commit()
        await self.tg.text(msg)

    def _load_cv(self) -> str:
        p = self.s.cv_path
        if not p.exists() or not p.read_text().strip():
            log.error("CV not found at %s - scoring and tailoring skipped", p)
            self._cv_missing = str(p)
            return ""
        return p.read_text()

    # ================================================================ crawl
    async def crawl(self, stats: dict):
        sem = asyncio.Semaphore(3)  # at most 3 boards at once (RAM on a small VPS)

        async def one(scraper: Scraper):
            async with sem:
                stats["boards"][scraper.name] = await self._crawl_board(scraper)

        await asyncio.gather(*(one(sc) for sc in self.scrapers))
        stats["new"] = sum(b.get("new", 0) for b in stats["boards"].values())

    def _board_state(self, s, name: str) -> BoardState:
        st = s.get(BoardState, name)
        if not st:
            st = BoardState(board=name)
            s.add(st)
        return st

    async def _crawl_board(self, scraper: Scraper) -> dict:
        name = scraper.name
        with session() as s:
            st = self._board_state(s, name)
            until = _aware(st.blocked_until)
            if until and until > utcnow():
                log.info("[%s] cooling down until %s", name, until.isoformat())
                return {"skipped": "cooldown", "until": until.isoformat()}
            s.commit()

        result = {"new": 0, "seen": 0, "errors": 0}
        if isinstance(scraper, BoardScraper):
            scraper.reset_run()
        known = known_urls(name)
        queries = [(t, l) for t in self.s.job_titles for l in self.s.locations]
        random.shuffle(queries)  # avoid an identical request pattern every run
        for term, loc in queries:
            try:
                postings = await scraper.search(term, loc, known)
                result["seen"] += len(postings)
                result["new"] += self._store(postings, term)
                known.update(p.url for p in postings)
            except BlockedError as e:
                await self._on_block(scraper, str(e))
                result["blocked"] = str(e)[:200]
                return result
            except Exception as e:  # noqa: BLE001
                result["errors"] += 1
                first = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
                log.warning("[%s] '%s' @ %s failed: %s", name, term, loc, first)
                if isinstance(scraper, BoardScraper) and ("Timeout" in first or "ERR_" in first):
                    await self.pool.rotate(name)  # dead proxy / hung browser: fresh context next query
                with session() as s:
                    self._board_state(s, name).last_error = f"{utcnow():%F %T} {e}"[:1000]
                    s.commit()
            await asyncio.sleep(random.uniform(3, 10))

        with session() as s:
            st = self._board_state(s, name)
            st.consecutive_blocks = 0
            st.blocked_until = None
            if result["errors"] < len(queries):
                st.last_ok = utcnow()
            s.commit()
        log.info("[%s] %s", name, result)
        return result

    async def _on_block(self, scraper: Scraper, msg: str):
        name = scraper.name
        with session() as s:
            st = self._board_state(s, name)
            st.consecutive_blocks += 1
            minutes = self.s.block_cooldown_minutes * (2 ** min(st.consecutive_blocks - 1, 4))
            st.blocked_until = utcnow() + timedelta(minutes=minutes)
            st.last_error = f"{utcnow():%F %T} BLOCKED {msg}"[:1000]
            send = not st.last_alert or _aware(st.last_alert) < utcnow() - ALERT_EVERY
            if send:
                st.last_alert = utcnow()
            s.commit()
        log.warning("[%s] blocked, pausing %d min: %s", name, minutes, msg)
        if isinstance(scraper, BoardScraper):
            await self.pool.rotate(name)
        if send:
            await self.tg.text(
                f"⚠️ <b>{name}</b> served a bot check and is paused for {minutes} min.\n"
                f"If this repeats: add/rotate residential PROXIES, or import a logged-in session "
                f"(scripts/capture_session.py).")

    # ================================================================ store + rules
    def _rule_filter(self, p: JobPosting) -> str:
        title = p.title.lower()
        for kw in self.s.exclude_keywords:
            if kw.lower() in title:
                return f"title contains excluded keyword '{kw}'"
        comp = (p.company or "").lower()
        for c in self.s.exclude_companies:
            if c.lower() and c.lower() in comp:
                return f"excluded company '{c}'"
        if self.s.include_keywords:
            hay = f"{title}\n{(p.description or '').lower()}"
            if not any(kw.lower() in hay for kw in self.s.include_keywords):
                return "no include keyword"
        if self.s.remote_only and p.is_remote is False and "remote" not in (p.location or "").lower():
            return "not remote"
        return ""

    def _store(self, postings: list[JobPosting], term: str) -> int:
        added = 0
        with session() as s:
            for p in postings:
                if not p.title or not p.url:
                    continue
                jid = job_id(p.source, p.url, p.external_id)
                if s.get(Job, jid):
                    continue
                dk = dedupe_key(p.title, p.company)
                status, reason = JobStatus.NEW, ""
                dup = s.scalars(select(Job).where(Job.dedupe_key == dk, Job.id != jid).limit(1)).first()
                if dup and p.company:
                    status, reason = JobStatus.FILTERED, f"duplicate of {dup.source} listing"
                elif why := self._rule_filter(p):
                    status, reason = JobStatus.FILTERED, why
                s.add(Job(
                    id=jid, dedupe_key=dk, source=p.source, search_term=term,
                    title=p.title[:300], company=(p.company or "")[:300], location=(p.location or "")[:300],
                    url=p.url, apply_url=p.apply_url or p.url, description=p.description or "",
                    salary=(p.salary or "")[:200], is_remote=p.is_remote, posted_at=p.posted_at[:40],
                    status=status, score_reason=reason,
                ))
                s.flush()
                if status == JobStatus.NEW:
                    added += 1
            s.commit()
        return added

    # ================================================================ LLM
    async def evaluate(self, llm: OpenRouter, cv: str) -> int:
        with session() as s:
            jobs = list(s.scalars(select(Job).where(Job.status == JobStatus.NEW)
                                  .order_by(Job.first_seen.desc()).limit(self.s.max_scores_per_run)))
        sem = asyncio.Semaphore(4)
        state = {"ok": 0, "transient": 0}

        async def one(job: Job):
            async with sem:
                if state["transient"] >= 3:
                    return  # provider is struggling: stop for this run, the job stays NEW
                try:
                    sc = await score_job(llm, self.s, cv, job)
                    job.score, job.score_reason, job.status = sc.score, sc.reason_text(), JobStatus.SCORED
                    state["ok"] += 1
                except LLMConfigError:
                    raise  # leave the job NEW; it is scored once the config is fixed
                except LLMTransientError as e:
                    state["transient"] += 1
                    if state["transient"] == 3:
                        log.warning("AI provider unavailable (%s) - pausing scoring until the next run", e)
                    return
                except Exception as e:  # noqa: BLE001
                    log.warning("score failed %s: %s", job.title, e)
                    job.status, job.error = JobStatus.ERROR, f"score: {e}"[:1000]
                with session() as s:
                    s.merge(job)
                    s.commit()

        await asyncio.gather(*(one(j) for j in jobs))
        return state["ok"]

    async def tailor(self, llm: OpenRouter, cv: str) -> int:
        with session() as s:
            jobs = list(s.scalars(select(Job).where(
                Job.status == JobStatus.SCORED, Job.score >= self.s.min_score_to_tailor,
            ).order_by(Job.score.desc()).limit(self.s.max_tailors_per_run)))
        if not jobs:
            return 0

        sem = asyncio.Semaphore(2)
        pdf_jobs: list[tuple[str, object]] = []

        async def one(job: Job):
            async with sem:
                try:
                    t = await tailor_cv(llm, self.s, cv, job)
                except LLMConfigError:
                    raise
                except LLMTransientError as e:
                    log.warning("tailor postponed for %s: %s", job.title, e)
                    return  # stays SCORED, tailored next run
                except Exception as e:  # noqa: BLE001
                    log.warning("tailor failed %s: %s", job.title, e)
                    job.status, job.error = JobStatus.ERROR, f"tailor: {e}"[:1000]
                    return
                folder = (self.s.output_dir / f"{utcnow():%Y-%m-%d}" /
                          f"{_safe(job.company, 30)}_{_safe(job.title, 40)}_{job.id[:8]}")
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "cv.md").write_text(t.cv_markdown)
                (folder / "job.md").write_text(f"# {job.title}\n{job.company}\n{job.apply_url}\n\n{job.description}")
                notes = t.notes
                if t.warnings:
                    notes = "⚠ CHECK BEFORE SENDING: " + " | ".join(t.warnings) + "\n" + notes
                (folder / "notes.txt").write_text(notes)
                job.cv_md_path = str(folder / "cv.md")
                job.cv_pdf_path = str(folder / f"CV_{_safe(job.company, 30)}_{_safe(job.title, 40)}.pdf")
                pdf_jobs.append((md_to_html(t.cv_markdown), job.cv_pdf_path))
                if t.cover_letter:
                    (folder / "cover_letter.txt").write_text(t.cover_letter)
                    job.cover_letter_path = str(folder / f"CoverLetter_{_safe(job.company, 30)}.pdf")
                    pdf_jobs.append((text_to_html(t.cover_letter), job.cover_letter_path))
                job.tailor_notes = notes
                job.status = JobStatus.TAILORED

        await asyncio.gather(*(one(j) for j in jobs))
        try:
            await render_pdfs([(html, Path(p)) for html, p in pdf_jobs], self.s.browser_channel)
        except Exception as e:  # noqa: BLE001  - keep the Markdown even if PDF rendering fails
            log.error("PDF rendering failed: %s", e)
            for j in jobs:
                j.cv_pdf_path = j.cover_letter_path = ""
        with session() as s:
            for j in jobs:
                s.merge(j)
            s.commit()
        return sum(j.status == JobStatus.TAILORED for j in jobs)

    # ================================================================ notify
    async def notify(self) -> int:
        sent = 0
        if self.tg.enabled:
            with session() as s:
                jobs = list(s.scalars(select(Job).where(
                    Job.status == JobStatus.TAILORED, Job.score >= self.s.notify_min_score,
                ).order_by(Job.score.desc())))
            for job in jobs:
                job.tg_message_id = await self.tg.job(job)
                job.status = JobStatus.NOTIFIED
                with session() as s:
                    s.merge(job)
                    s.commit()
                sent += 1
                await asyncio.sleep(1.2)  # Telegram rate limit

        if self.applier and self.s.auto_apply_min_score <= 100:
            with session() as s:
                auto = list(s.scalars(select(Job.id).where(
                    Job.status.in_([JobStatus.TAILORED, JobStatus.NOTIFIED]),
                    Job.score >= self.s.auto_apply_min_score)))
            for jid in auto:
                log.info("auto-apply queued: %s -> %s", jid, self.applier.enqueue(jid))
        return sent

    async def close(self):
        await self.pool.close()
