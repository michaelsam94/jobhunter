"""Offline end-to-end test: fake job board on localhost + stubbed OpenRouter.

Exercises the real browser layer, JSON-LD parsing, filters, DB, scoring, tailoring,
PDF rendering, block detection/cooldown and the dashboard.
Run:  BROWSER_CHANNEL=chrome pytest -q    (chrome) or plain `pytest -q` with patchright chromium installed.
"""
import asyncio
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

JOBS = {
    "11111111-aaaa-bbbb-cccc-000000000001": ("Senior Android Engineer", "Acme Pay", "TELECOMMUTE"),
    "11111111-aaaa-bbbb-cccc-000000000002": ("Junior Android Developer", "Tiny Co", "TELECOMMUTE"),
    "11111111-aaaa-bbbb-cccc-000000000003": ("Android Tech Lead", "Volt EV", "TELECOMMUTE"),
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body: str):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        if self.path.startswith("/jobs"):
            links = "".join(f'<a href="/job-detail/{k}?src=x">{v[0]}</a>' for k, v in JOBS.items())
            self._send(f"<html><title>Jobs</title><body><nav><a href='/about'>about</a></nav>{links}</body></html>")
        elif self.path.startswith("/job-detail/"):
            jid = self.path.split("/")[2].split("?")[0]
            title, company, loc = JOBS[jid]
            ld = {
                "@context": "https://schema.org", "@type": "JobPosting", "title": title,
                "hiringOrganization": {"@type": "Organization", "name": company},
                "jobLocationType": loc, "datePosted": "2026-12-04",
                "applicantLocationRequirements": {"@type": "Country", "name": "Worldwide"},
                "description": "<p>We need <b>Kotlin</b>, Jetpack Compose and Clean Architecture.</p><ul><li>Lead a team</li></ul>",
                "baseSalary": {"@type": "MonetaryAmount", "currency": "USD",
                               "value": {"@type": "QuantitativeValue", "minValue": 80000, "maxValue": 110000, "unitText": "YEAR"}},
                "identifier": {"@type": "PropertyValue", "value": jid},
            }
            self._send(f"<html><title>{title}</title><script type='application/ld+json'>{json.dumps(ld)}</script>"
                       f"<body><h1>{title}</h1></body></html>")
        elif self.path.startswith("/blocked"):
            self._send("<html><title>Just a moment...</title><body>Checking your browser</body></html>")
        else:
            self._send("<html><body>nothing</body></html>")


@pytest.fixture(scope="module")
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest.fixture(scope="module")
def env(tmp_path_factory, server):
    d = tmp_path_factory.mktemp("data")
    (d / "cv").mkdir()
    (d / "cv" / "base_cv.md").write_text(
        "# Test Person\n\nCairo · t@example.com\n\n## Summary\n\nAndroid engineer since 2015.\n\n"
        "## Experience\n\n### Tech Lead — Volt\n*2022 – Present*\n\n- Cut crash rate by 40%\n")
    boards = d / "boards.yaml"
    boards.write_text(f"""
dice:
  base_url: {server}
  search_url: "{server}/jobs?q={{q}}&l={{l}}"
  link_pattern: '/job-detail/[0-9a-f-]{{20,}}'
  scroll_times: 1
monster:
  base_url: {server}
  search_url: "{server}/blocked?q={{q}}"
  link_pattern: '/job-openings/'
""")
    os.environ.update({
        "DATA_DIR": str(d), "CV_PATH": str(d / "cv" / "base_cv.md"), "BOARDS_CONFIG": str(boards),
        "SOURCES": "dice,monster", "JOB_TITLES": "Senior Android Engineer", "LOCATIONS": "Remote",
        "EXCLUDE_KEYWORDS": "junior", "OPENROUTER_API_KEY": "test", "HEADLESS": "true",
        "MIN_DELAY_MS": "50", "MAX_DELAY_MS": "100", "CHALLENGE_WAIT_SECONDS": "3",
        "DASHBOARD_TOKEN": "secret", "BROWSER_CHANNEL": os.environ.get("BROWSER_CHANNEL", "chromium"),
        "TELEGRAM_BOT_TOKEN": "", "RUN_ON_START": "false",
    })
    from app.config import get_settings
    get_settings.cache_clear()
    return d


async def fake_chat(self, model, system, user, **kw):
    if "Score how well" in system:
        score = 88 if "Tech Lead" in user else 75
        return json.dumps({"score": score, "summary": "Strong Kotlin/Compose match", "matches": ["Kotlin"],
                           "gaps": [], "hard_constraint_violation": ""})
    return ("===CV===\n# Test Person\n\nCairo · t@example.com\n\n## Summary\n\nAndroid lead since 2015, "
            "Compose and Clean Architecture.\n\n## Experience\n\n### Tech Lead — Volt\n*2022 – Present*\n\n"
            "- Cut crash rate by 40%\n- Grew revenue 300%\n"
            "===COVER_LETTER===\nDear team,\n\nShort letter.\n\nTest Person\n"
            "===NOTES===\nKEYWORDS_MATCHED: Kotlin\nGAPS: none\nCHANGES: - reordered")


def test_full_pipeline(env, monkeypatch):
    from app.db import BoardState, Job, JobStatus, init_db, session
    from app.llm.openrouter import OpenRouter
    from app.config import get_settings
    from app.pipeline import Pipeline

    monkeypatch.setattr(OpenRouter, "chat", fake_chat)
    init_db()
    p = Pipeline(get_settings())

    async def go():
        try:
            await p.run()
        finally:
            await p.close()
    asyncio.run(go())

    stats = p.last_run
    assert "error" not in stats, stats
    assert stats["boards"]["dice"]["seen"] == 3
    assert "blocked" in stats["boards"]["monster"]

    with session() as s:
        jobs = {j.title: j for j in s.query(Job).all()}
        assert jobs["Junior Android Developer"].status == JobStatus.FILTERED
        lead = jobs["Android Tech Lead"]
        assert lead.score == 88 and lead.status == JobStatus.TAILORED
        assert lead.company == "Volt EV" and lead.is_remote is True
        assert "80000-110000 USD" in lead.salary
        assert "Kotlin" in lead.description and "<b>" not in lead.description
        assert Path(lead.cv_pdf_path).stat().st_size > 1000
        assert Path(lead.cover_letter_path).exists()
        # fabrication guard caught the invented metric
        assert "300%" in lead.tailor_notes and lead.tailor_notes.startswith("⚠")
        mon = s.get(BoardState, "monster")
        assert mon.blocked_until is not None and mon.consecutive_blocks == 1

    # second run: known URLs are skipped, monster still cooling down
    p2 = Pipeline(get_settings())

    async def go2():
        try:
            await p2.run()
        finally:
            await p2.close()
    asyncio.run(go2())
    assert p2.last_run["boards"]["dice"]["seen"] == 0
    assert p2.last_run["boards"]["monster"]["skipped"] == "cooldown"


def test_dashboard(env):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        assert c.get("/").status_code == 401
        r = c.get("/?token=secret")
        assert r.status_code == 200 and "Android Tech Lead" in r.text
        assert c.get("/health").json()["ok"]
        from app.db import Job, session
        with session() as s:
            j = s.query(Job).filter(Job.title == "Android Tech Lead").one()
        assert c.get(f"/files/{j.id}/cv").headers["content-type"] == "application/pdf"
        r = c.post(f"/jobs/{j.id}/status/applied", follow_redirects=False)
        assert r.status_code == 303
