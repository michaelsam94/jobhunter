"""Auto-apply against fake Lever/Greenhouse-style forms on localhost, with a stubbed LLM."""
import asyncio
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

LEVER_FORM = """<html><title>Apply</title><body><form method="post" action="/submitted" enctype="multipart/form-data">
<div class="application-question"><label for="resume">Resume/CV *</label><input type="file" id="resume" name="resume" required></div>
<div><label for="name">Full name *</label><input id="name" name="name" required></div>
<div><label for="email">Email *</label><input id="email" name="email" type="email" required></div>
<div><label for="phone">Phone</label><input id="phone" name="phone"></div>
<div><label for="org">Current company</label><input id="org" name="org"></div>
<div><label for="li">LinkedIn URL</label><input id="li" name="urls[LinkedIn]"></div>
<div><label for="auth">Are you legally authorized to work from your country of residence? *</label>
  <select id="auth" name="auth" required><option>Select...</option><option>Yes</option><option>No</option></select></div>
<fieldset><legend>Will you require visa sponsorship? *</legend>
  <label><input type="radio" name="spons" value="yes" required> Yes</label>
  <label><input type="radio" name="spons" value="no"> No</label></fieldset>
<div><label for="why">Why do you want to work at Acme? *</label><textarea id="why" name="why" required></textarea></div>
<fieldset><legend>Gender</legend>
  <label><input type="radio" name="gender" value="m"> Male</label>
  <label><input type="radio" name="gender" value="f"> Female</label>
  <label><input type="radio" name="gender" value="d"> Decline to self-identify</label></fieldset>
%EXTRA%
<label><input type="checkbox" name="consent" required> I agree to the privacy policy *</label>
<button type="submit">Submit application</button></form></body></html>"""

HARD_Q = """<div><label for="sal">What are your salary expectations (USD)? *</label><input id="sal" name="sal" required></div>"""

RECEIVED = {}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        if self.path.startswith("/easy"):
            self._send(LEVER_FORM.replace("%EXTRA%", ""))
        elif self.path.startswith("/hard"):
            self._send(LEVER_FORM.replace("%EXTRA%", HARD_Q))
        else:
            self._send("<html>nothing</html>")

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n)
        RECEIVED["body"] = body
        self._send("<html><body><h2>Thank you for applying!</h2><p>Your application has been received.</p></body></html>")


@pytest.fixture(scope="module")
def srv():
    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_port}"
    s.shutdown()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    (tmp_path / "cv").mkdir()
    (tmp_path / "cv" / "base_cv.md").write_text("# Michael Test\n\n## Experience\n\n### Tech Lead — Volt\n*2022 – Present*\n- Kotlin, Compose\n")
    (tmp_path / "applicant.yaml").write_text(
        "first_name: Michael\nlast_name: Test\nemail: m@example.com\nphone: '+20 100'\n"
        "current_company: Volt\nlinkedin: https://linkedin.com/in/m\nrequires_sponsorship: 'No'\n"
        "work_authorization: Egyptian citizen working remotely\nsalary_expectation: ''\n")
    os.environ.update({
        "DATA_DIR": str(tmp_path), "CV_PATH": str(tmp_path / "cv" / "base_cv.md"),
        "APPLICANT_PROFILE": str(tmp_path / "applicant.yaml"), "OPENROUTER_API_KEY": "x",
        "TELEGRAM_BOT_TOKEN": "", "HEADLESS": "true", "APPLY_DRY_RUN": "false",
        "BROWSER_CHANNEL": os.environ.get("BROWSER_CHANNEL", "chromium"),
    })
    import app.db as db
    from app.config import get_settings
    get_settings.cache_clear()
    db._engine = None
    db.init_db()
    return tmp_path


async def fake_chat(self, model, system, user, **kw):
    qs = json.loads(user.split("QUESTIONS:\n", 1)[1])
    out = {}
    for q in qs:
        t = q["question"].lower()
        if "authorized" in t:
            out[q["key"]] = "Yes"
        elif "sponsorship" in t:
            out[q["key"]] = "No"
        elif "why do you want" in t:
            out[q["key"]] = "I build Kotlin and Compose apps and Acme's product fits my EV-charging experience."
        else:
            out[q["key"]] = "NEEDS_HUMAN"
    return json.dumps(out)


def _make_job(tmp: Path, url: str):
    from app.db import Job, JobStatus, session
    folder = tmp / "output" / "job1"
    folder.mkdir(parents=True)
    (folder / "cv.md").write_text("# Michael Test\n")
    (folder / "cover_letter.txt").write_text("Dear Acme")
    pdf = folder / "CV_Acme.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    with session() as s:
        s.add(Job(id="j1", dedupe_key="d1", source="indeed", title="Senior Android Engineer", company="Acme",
                  url=url, apply_url=url, status=JobStatus.NOTIFIED, score=90,
                  cv_md_path=str(folder / "cv.md"), cv_pdf_path=str(pdf)))
        s.commit()


def _run(monkeypatch, url):
    from app.apply import applier as ap
    from app.apply.ats import Target
    from app.config import get_settings
    from app.llm.openrouter import OpenRouter
    from app.notify import Telegram
    from app.scrapers.browser import BrowserPool

    monkeypatch.setattr(OpenRouter, "chat", fake_chat)

    async def fake_resolve(page, u):
        return Target("lever", u)
    monkeypatch.setattr(ap.ats, "resolve", fake_resolve)
    s = get_settings()
    pool = BrowserPool(s)
    a = ap.Applier(s, pool, Telegram(s))

    async def go():
        try:
            assert a.enqueue("j1") == "queued"
            await a._apply(await a.queue.get())
        finally:
            await pool.close()
    asyncio.run(go())
    from app.db import Job, session
    with session() as ss:
        return ss.get(Job, "j1")


def test_apply_success(env, srv, monkeypatch):
    _make_job(env, f"{srv}/easy")
    job = _run(monkeypatch, f"{srv}/easy")
    assert job.status == "applied", job.apply_result
    assert job.applied_at is not None and Path(job.apply_screenshot).exists()
    body = RECEIVED["body"].decode(errors="ignore")
    for expected in ("Michael Test", "m@example.com", "Volt", "linkedin.com/in/m", 'name="spons"\r\n\r\nno',
                     'name="auth"\r\n\r\nYes', "EV-charging", 'name="gender"\r\n\r\nd', "CV_Acme.pdf",
                     'name="consent"'):
        assert expected in body, expected


def test_unanswerable_goes_manual(env, srv, monkeypatch):
    RECEIVED.clear()
    _make_job(env, f"{srv}/hard")
    job = _run(monkeypatch, f"{srv}/hard")
    assert job.status == "needs_manual"
    assert "salary expectations" in job.apply_result
    assert "body" not in RECEIVED  # never submitted


def test_ats_detection():
    from app.apply.ats import board_name, detect, form_url
    lever = "https://jobs.lever.co/acme/0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b?lever-source=x"
    assert detect(lever) == "lever"
    assert form_url("lever", lever).endswith("0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b/apply")
    assert detect("https://job-boards.greenhouse.io/acme/jobs/4567") == "greenhouse"
    ash = "https://jobs.ashbyhq.com/acme/7a1b2c3d-4e5f-6a7b-8c9d-0e1f2a3b4c5d"
    assert form_url("ashby", ash).endswith("/application")
    assert detect("https://www.linkedin.com/jobs/view/123") is None
    assert board_name("https://www.linkedin.com/jobs/view/123") == "LinkedIn"


def test_openrouter_bad_model_fails_fast():
    import httpx
    from app.config import Settings
    from app.llm.openrouter import LLMConfigError, OpenRouter

    calls = []

    def handler(req):
        calls.append(req.url.path)
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "google/gemini-3.8-flash"},
                                                      {"id": "anthropic/claude-sonnet-5"}]})
        return httpx.Response(404, json={"error": {"message": "No endpoints found"}})

    llm = OpenRouter(Settings(openrouter_api_key="k", data_dir="/tmp/x"))
    llm.client = httpx.AsyncClient(base_url="https://openrouter.ai/api/v1", transport=httpx.MockTransport(handler))

    async def go():
        with pytest.raises(LLMConfigError) as e1:
            await llm.check_models("google/gemini-2.5-flash", "anthropic/claude-sonnet-5")
        assert "gemini-3.8-flash" in str(e1.value)
        with pytest.raises(LLMConfigError):
            await llm.chat("google/gemini-2.5-flash", "s", "u")
    asyncio.run(go())
    assert calls.count("/api/v1/chat/completions") == 1  # no retries on 404


def test_gemini_provider_quota_and_rate_limit():
    import httpx
    from app.config import Settings
    from app.llm.openrouter import LLMQuotaError, OpenRouter

    seen = {"n": 0}

    def handler(req):
        seen["url"] = str(req.url)
        seen["auth"] = req.headers.get("authorization")
        seen["body"] = json.loads(req.content)
        seen["n"] += 1
        if seen["n"] == 1:   # per-minute limit -> retried after retryDelay
            return httpx.Response(429, text='{"error":{"status":"RESOURCE_EXHAUSTED","details":[{"retryDelay":"0s"}]}}')
        if seen["n"] == 2:
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 5}})
        return httpx.Response(429, text='{"error":{"message":"Quota exceeded for metric GenerateRequestsPerDayPerProjectPerModel-FreeTier"}}')

    s = Settings(llm_provider="gemini", gemini_api_key="g-key", llm_reasoning_effort="low", data_dir="/tmp/x")
    llm = OpenRouter(s)
    assert str(llm.client.base_url).startswith("https://generativelanguage.googleapis.com/v1beta/openai")
    llm.client = httpx.AsyncClient(base_url=str(llm.client.base_url), headers=dict(llm.client.headers),
                                   transport=httpx.MockTransport(handler))

    async def go():
        assert await llm.chat("gemini-3.7-flash", "s", "u") == "ok"
        assert seen["auth"] == "Bearer g-key" and seen["body"]["reasoning_effort"] == "low"
        assert seen["url"].endswith("/v1beta/openai/chat/completions")
        with pytest.raises(LLMQuotaError):
            await llm.chat("gemini-3.7-flash", "s", "u")
    asyncio.run(go())
    assert seen["n"] == 3  # daily quota is not retried


def test_overload_falls_back_then_gives_up_transiently(monkeypatch):
    import httpx
    from app.config import Settings
    from app.llm import openrouter as orm

    async def no_sleep(*_):
        return None
    monkeypatch.setattr(orm.asyncio, "sleep", no_sleep)
    models_tried = []

    def handler(req):
        m = json.loads(req.content)["model"]
        models_tried.append(m)
        if m == "fb-ok":
            return httpx.Response(200, json={"choices": [{"message": {"content": "from fallback"}}]})
        return httpx.Response(503, text='{"error":{"status":"UNAVAILABLE","message":"The model is overloaded."}}')

    def client(s):
        llm = orm.OpenRouter(s)
        llm.client = httpx.AsyncClient(base_url="https://x/v1", transport=httpx.MockTransport(handler))
        return llm

    async def go():
        llm = client(Settings(llm_provider="gemini", gemini_api_key="k", llm_fallback_models="fb-ok", data_dir="/tmp/x"))
        assert await llm.chat("main", "s", "u") == "from fallback"
        assert models_tried[:3] == ["main", "main", "fb-ok"]
        llm2 = client(Settings(llm_provider="gemini", gemini_api_key="k", data_dir="/tmp/x"))
        with pytest.raises(orm.LLMTransientError):
            await llm2.chat("main", "s", "u")
    asyncio.run(go())


def test_daily_quota_moves_to_next_model(monkeypatch):
    import httpx
    from app.config import Settings
    from app.llm import openrouter as orm

    async def no_sleep(*_):
        return None
    monkeypatch.setattr(orm.asyncio, "sleep", no_sleep)
    orm._EXHAUSTED.clear()
    tried = []

    def handler(req):
        m = json.loads(req.content)["model"]
        tried.append(m)
        if m == "a":
            return httpx.Response(429, text='{"error":{"message":"Quota exceeded for metric GenerateRequestsPerDayPerProjectPerModel-FreeTier"}}')
        return httpx.Response(200, json={"choices": [{"message": {"content": "b answered"}}]})

    s = Settings(llm_provider="gemini", gemini_api_key="k", llm_fallback_models="b", data_dir="/tmp/x")
    llm = orm.OpenRouter(s)
    llm.client = httpx.AsyncClient(base_url="https://x/v1", transport=httpx.MockTransport(handler))

    async def go():
        assert await llm.chat("a", "s", "u") == "b answered"
        assert await llm.chat("a", "s", "u") == "b answered"   # 'a' skipped until reset
    asyncio.run(go())
    assert tried == ["a", "b", "b"]
    orm._EXHAUSTED.clear()


def test_gemini_falls_back_to_openrouter(monkeypatch):
    import httpx
    from app.config import Settings
    from app.llm import openrouter as orm

    async def no_sleep(*_):
        return None
    monkeypatch.setattr(orm.asyncio, "sleep", no_sleep)
    orm._EXHAUSTED.clear()
    orm.FallbackLLM._skip_primary_until = None
    calls = []

    def handler(req):
        body = json.loads(req.content)
        calls.append((req.url.host, body["model"]))
        if req.url.host == "gemini.test":
            return httpx.Response(429, text='{"error":{"message":"GenerateRequestsPerDayPerProjectPerModel-FreeTier"}}')
        return httpx.Response(200, json={"choices": [{"message": {"content": f"openrouter:{body['model']}"}}]})

    s = Settings(llm_provider="gemini", gemini_api_key="g", openrouter_api_key="o",
                 scoring_model="gemini-3.7-flash", tailoring_model="gemini-3.8-flash",
                 openrouter_scoring_model="google/gemini-3.7-flash",
                 openrouter_tailoring_model="anthropic/claude-sonnet-4.5", data_dir="/tmp/x")
    llm = orm.make_llm(s)
    assert isinstance(llm, orm.FallbackLLM)
    llm.primary.client = httpx.AsyncClient(base_url="https://gemini.test/v1", transport=httpx.MockTransport(handler))
    llm.secondary.client = httpx.AsyncClient(base_url="https://or.test/v1", transport=httpx.MockTransport(handler))

    async def go():
        assert await llm.chat("gemini-3.7-flash", "s", "u") == "openrouter:google/gemini-3.7-flash"
        assert await llm.chat("gemini-3.8-flash", "s", "u") == "openrouter:anthropic/claude-sonnet-4.5"
    asyncio.run(go())
    # Gemini tried once, then skipped until its quota resets
    assert [c[0] for c in calls] == ["gemini.test", "or.test", "or.test"]
    orm._EXHAUSTED.clear()
    orm.FallbackLLM._skip_primary_until = None
    assert isinstance(orm.make_llm(Settings(llm_provider="gemini", gemini_api_key="g", openrouter_api_key="", data_dir="/tmp/x")), orm.OpenRouter)
