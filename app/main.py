"""Entry point: scheduler (every INTERVAL_MINUTES, 24/7) + small authenticated dashboard."""
from __future__ import annotations

import asyncio
import html
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import uvicorn
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy import func, select

from .config import get_settings
from .db import BoardState, Job, JobStatus, init_db, session
from .apply.applier import Applier
from .notify import Telegram
from .pipeline import Pipeline
from .scrapers.browser import BrowserPool

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("jobhunter")

settings = get_settings()
pipeline: Pipeline | None = None
applier: Applier | None = None
scheduler = AsyncIOScheduler(timezone="UTC")
_bg: set[asyncio.Task] = set()


async def on_button(action: str, job_id: str) -> str:
    """Telegram inline-button handler."""
    if action == "apply":
        res = applier.enqueue(job_id)
        if res == "queued":
            with session() as s:
                j = s.get(Job, job_id)
            await pipeline.tg.set_buttons(j, "⏳ Queued…")
            return "Applying… you'll get a message when it's done"
        return res
    if action == "skip":
        with session() as s:
            j = s.get(Job, job_id)
            if not j:
                return "job not found"
            if j.status in (JobStatus.APPLIED, JobStatus.APPLYING):
                return f"already {j.status}"
            j.status = JobStatus.SKIPPED
            s.commit()
        await pipeline.tg.set_buttons(j, "❌ Skipped")
        return "Skipped"
    return ""


@asynccontextmanager
async def lifespan(app: FastAPI):
    global pipeline, applier
    init_db()
    pool, tg = BrowserPool(settings), Telegram(settings)
    applier = Applier(settings, pool, tg)
    pipeline = Pipeline(settings, applier=applier, pool=pool, tg=tg)
    applier.start()
    poller = asyncio.create_task(tg.poll(on_button))
    scheduler.add_job(
        pipeline.run, "interval", minutes=settings.interval_minutes, jitter=settings.jitter_seconds,
        id="crawl", max_instances=1, coalesce=True, misfire_grace_time=300,
        next_run_time=datetime.now(timezone.utc) if settings.run_on_start else None,
    )
    scheduler.start()
    log.info("scheduler started: every %d min, sources=%s, titles=%s",
             settings.interval_minutes, settings.sources, settings.job_titles)
    yield
    scheduler.shutdown(wait=False)
    poller.cancel()
    await applier.stop()
    await pipeline.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)


def auth(request: Request):
    token = settings.dashboard_token
    if not token:
        raise HTTPException(503, "Set DASHBOARD_TOKEN to enable the dashboard")
    given = request.query_params.get("token") or request.cookies.get("jh") or request.headers.get("x-token", "")
    if not secrets.compare_digest(given, token):
        raise HTTPException(401, "bad token")


def _page(body: str, set_cookie: bool = False, request: Request | None = None) -> HTMLResponse:
    css = """body{font:14px/1.45 system-ui,sans-serif;margin:24px;color:#1b1f24;background:#f6f8fa}
    a{color:#0969da;text-decoration:none} table{border-collapse:collapse;width:100%;background:#fff}
    th,td{padding:7px 9px;border-bottom:1px solid #e5e8eb;text-align:left;vertical-align:top}
    th{background:#f0f3f6;font-weight:600} .s{font-weight:700} .hi{color:#1a7f37}.mid{color:#9a6700}.lo{color:#999}
    .card{background:#fff;padding:14px 18px;border:1px solid #e5e8eb;border-radius:8px;margin-bottom:14px}
    pre{white-space:pre-wrap;background:#fff;padding:12px;border:1px solid #e5e8eb;border-radius:6px}
    button{padding:5px 12px;border:1px solid #d0d7de;border-radius:6px;background:#fff;cursor:pointer}
    nav a{margin-right:12px}"""
    r = HTMLResponse(f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                     f"<title>JobHunter</title><style>{css}</style>{body}")
    if set_cookie:
        r.set_cookie("jh", settings.dashboard_token, httponly=True, samesite="strict", max_age=60 * 60 * 24 * 30)
    return r


@app.get("/health")
async def health():
    nxt = scheduler.get_job("crawl")
    return {"ok": True, "running": bool(pipeline and pipeline.lock.locked()),
            "next_run": nxt.next_run_time.isoformat() if nxt and nxt.next_run_time else None,
            "last_run": pipeline.last_run if pipeline else {}}


@app.get("/", dependencies=[Depends(auth)])
async def index(request: Request, status: str = "", min_score: int = 0, source: str = ""):
    e = html.escape
    with session() as s:
        q = select(Job).order_by(Job.first_seen.desc()).limit(300)
        if status:
            q = q.where(Job.status == status)
        else:
            q = q.where(Job.status != JobStatus.FILTERED)
        if min_score:
            q = q.where(Job.score >= min_score)
        if source:
            q = q.where(Job.source == source)
        jobs = list(s.scalars(q))
        counts = dict(s.execute(select(Job.status, func.count()).group_by(Job.status)).all())
        boards = list(s.scalars(select(BoardState).where(~BoardState.board.startswith("_", autoescape=True))))

    lr = pipeline.last_run if pipeline else {}
    nav = " ".join(f'<a href="/?status={k}">{k} ({v})</a>' for k, v in sorted(counts.items()))
    rows = []
    for j in jobs:
        cls = "hi" if (j.score or 0) >= 75 else "mid" if (j.score or 0) >= 50 else "lo"
        files = ""
        if j.cv_pdf_path:
            files += f'<a href="/files/{j.id}/cv">CV</a> '
        if j.cover_letter_path:
            files += f'<a href="/files/{j.id}/cover">Letter</a>'
        rows.append(
            f"<tr><td class='s {cls}'>{j.score if j.score is not None else '–'}</td>"
            f"<td><a href='/jobs/{j.id}'>{e(j.title)}</a><br><small>{e(j.company)} · {e(j.location)}</small></td>"
            f"<td>{e(j.source)}</td><td>{e(j.status)}</td><td>{files}</td>"
            f"<td><a href='{e(j.apply_url or j.url)}' target=_blank>open</a></td>"
            f"<td><small>{j.first_seen:%m-%d %H:%M}</small></td></tr>")
    board_rows = "".join(
        f"<tr><td>{e(b.board)}</td><td>{b.last_ok and f'{b.last_ok:%m-%d %H:%M}' or '–'}</td>"
        f"<td>{b.blocked_until and f'{b.blocked_until:%m-%d %H:%M}' or ''}</td><td><small>{e(b.last_error[-160:])}</small></td></tr>"
        for b in boards)
    body = f"""<h2>JobHunter</h2>
    <div class=card>Last run: {e(str(lr.get('started', 'never')))} · new {lr.get('new', 0)} · scored {lr.get('scored', 0)}
     · tailored {lr.get('tailored', 0)} · {lr.get('seconds', 0)}s
     {f"<div style='color:#cf222e;margin-top:6px'><b>⚠ {e(str(lr['error']))}</b></div>" if lr.get('error') else ''}
     {"<div style='color:#cf222e;margin-top:6px'><b>⚠ Telegram not configured (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)</b></div>" if not pipeline.tg.enabled else ''}
     <form method=post action=/run style="display:inline;margin-left:12px"><button>Run now</button></form></div>
    <nav class=card><a href="/">all</a>{nav} · <a href="/?min_score=70">score ≥ 70</a></nav>
    <table><tr><th>Score</th><th>Job</th><th>Source</th><th>Status</th><th>Files</th><th></th><th>Seen</th></tr>
    {''.join(rows)}</table>
    <h3>Boards</h3><table><tr><th>Board</th><th>Last OK</th><th>Paused until</th><th>Last error</th></tr>{board_rows}</table>"""
    return _page(body, set_cookie="token" in request.query_params)


@app.get("/jobs/{jid}", dependencies=[Depends(auth)])
async def job_detail(jid: str):
    e = html.escape
    with session() as s:
        j = s.get(Job, jid)
    if not j:
        raise HTTPException(404)
    cv = Path(j.cv_md_path).read_text() if j.cv_md_path and Path(j.cv_md_path).exists() else ""
    buttons = (f"<form method=post action='/jobs/{j.id}/apply' style=display:inline><button>🤖 Auto-apply</button></form> "
               if j.cv_pdf_path and j.status not in (JobStatus.APPLIED, JobStatus.APPLYING, JobStatus.APPLY_QUEUED) else "")
    buttons += "".join(
        f"<form method=post action='/jobs/{j.id}/status/{st}' style=display:inline><button>Mark {st}</button></form> "
        for st in (JobStatus.APPLIED, JobStatus.SKIPPED))
    return _page(f"""<a href="/">← back</a><h2>{e(j.title)}</h2>
    <div class=card>{e(j.company)} · {e(j.location)} · {e(j.source)} · {e(j.salary)}<br>
    Score <b>{j.score}</b> · status {e(j.status)} · <a href="{e(j.apply_url or j.url)}" target=_blank>Apply ↗</a>
    <br><br>{buttons}</div>
    <h3>Why</h3><pre>{e(j.score_reason)}</pre>
    {f'<h3>Tailoring notes</h3><pre>{e(j.tailor_notes)}</pre>' if j.tailor_notes else ''}
    {f'<h3>Tailored CV (Markdown)</h3><pre>{e(cv)}</pre>' if cv else ''}
    {f'<h3>Application</h3><pre>{e(j.apply_result)}</pre>' if j.apply_result else ''}
    {f'<p><a href="/files/{j.id}/shot" target=_blank><img src="/files/{j.id}/shot" style="max-width:100%;border:1px solid #ddd"></a></p>' if j.apply_screenshot else ''}
    {f'<h3>Error</h3><pre>{e(j.error)}</pre>' if j.error else ''}
    <h3>Description</h3><pre>{e(j.description[:20000])}</pre>""")


@app.get("/files/{jid}/{kind}", dependencies=[Depends(auth)])
async def files(jid: str, kind: str):
    with session() as s:
        j = s.get(Job, jid)
    path = {"cv": j and j.cv_pdf_path, "cover": j and j.cover_letter_path, "md": j and j.cv_md_path,
            "shot": j and j.apply_screenshot}.get(kind)
    if not path or not Path(path).exists():
        raise HTTPException(404)
    p = Path(path).resolve()
    if settings.output_dir.resolve() not in p.parents:
        raise HTTPException(403)
    return FileResponse(p, filename=p.name)


@app.post("/jobs/{jid}/status/{value}", dependencies=[Depends(auth)])
async def set_status(jid: str, value: str):
    if value not in (JobStatus.APPLIED, JobStatus.SKIPPED):
        raise HTTPException(400)
    with session() as s:
        j = s.get(Job, jid)
        if not j:
            raise HTTPException(404)
        j.status = value
        s.commit()
    return RedirectResponse(f"/jobs/{jid}", status_code=303)


@app.post("/jobs/{jid}/apply", dependencies=[Depends(auth)])
async def apply_job(jid: str):
    applier.enqueue(jid)
    return RedirectResponse(f"/jobs/{jid}", status_code=303)


@app.post("/run", dependencies=[Depends(auth)])
async def run_now():
    if pipeline and not pipeline.lock.locked():
        task = asyncio.create_task(pipeline.run())
        _bg.add(task)
        task.add_done_callback(_bg.discard)
    return RedirectResponse("/", status_code=303)


def main():
    uvicorn.run(app, host="0.0.0.0", port=settings.port, log_level="warning")


if __name__ == "__main__":
    main()
