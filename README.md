# JobHunter

A 24/7 service that crawls 10 job boards every `INTERVAL_MINUTES` for your job titles. It scores
each new job against your CV with a cheap LLM. For the good matches it writes a tailored CV and
cover letter as PDFs through OpenRouter, then sends them to Telegram with the apply link.

## Architecture

```
APScheduler (every N min, jitter, never overlaps)
  │
  ├─ 1. CRAWL ──────────────────────────────────────────────────────────────
  │    JobSpy (HTTP + TLS impersonation, no login)     Stealth browser (patchright + Xvfb)
  │      linkedin · indeed · glassdoor                    dice · monster · wellfound
  │      google (for Jobs) · zip_recruiter                flexjobs · upwork
  │                                                       search page → job links (regex)
  │                                                       → detail page → JSON-LD JobPosting
  │    per-board cooldown + proxy rotation + Telegram alert when a bot wall appears
  │
  ├─ 2. STORE + FILTER (SQLite)
  │    URL dedupe · cross-board dedupe (title+company) · include/exclude keywords · remote check
  │
  ├─ 3. SCORE (SCORING_MODEL, cheap)       0-100 vs your CV + hard constraints (location, relocation)
  │
  ├─ 4. TAILOR (TAILORING_MODEL, strong)   score ≥ MIN_SCORE_TO_TAILOR
  │    tailored CV (Markdown → PDF) + cover letter, rules against inventing anything,
  │    plus an automatic check that flags years and metrics that are not in your CV
  │
  └─ 5. NOTIFY: Telegram message + both PDFs
       Dashboard (FastAPI): browse, filter, download, mark applied/skipped, "Run now"
```

| Board | Method | Login needed | Notes |
|---|---|---|---|
| LinkedIn | JobSpy guest API | No | Logged out on purpose: automation on your real account risks a restriction |
| Indeed | JobSpy mobile API | No | Most reliable source |
| Glassdoor | JobSpy GraphQL | No | Often blocks datacenter IPs → use proxies |
| Google for Jobs | JobSpy | No | Also brings in jobs from company career pages |
| ZipRecruiter | JobSpy | No | Mostly US/CA jobs |
| Dice | Browser + JSON-LD | Optional | |
| Monster | Browser + JSON-LD | Optional | DataDome; needs residential proxy |
| Wellfound | Browser + JSON-LD | Recommended | DataDome; role pages `/role/r/<slug>` |
| FlexJobs | Browser | **Yes** (paid) | Non-members see limited details |
| Upwork | Browser | Recommended | Cloudflare; freelance contracts |

## Auto-apply

Every Telegram job message has **✅ Apply / ❌ Skip** buttons. When you tap Apply:

1. The service follows the job link to the real application form. **Greenhouse, Lever and Ashby** are
   supported, which covers most remote tech roles at startups and scale-ups.
2. It fills the form from `cv/applicant.yaml`, uploads the tailored CV PDF, adds the cover letter,
   and answers screening questions with the LLM, using **only** facts from your CV and profile.
3. It submits, waits for the confirmation page, and sends you **✅ Applied** with a screenshot.

It stops and sends you **✋ Apply manually** (with the reason and the link) when:
- the application is on LinkedIn, Indeed, Workday or another unsupported site, or
- a required question can't be answered truthfully from your data, e.g. salary, notice period,
  or sponsorship when those are empty in `applicant.yaml`. Add answers under `extra_answers` to automate them next time.

Options (`.env`): `AUTO_APPLY_MIN_SCORE=85` applies to jobs scoring 85 or more without asking.
`APPLY_DRY_RUN=true` fills the form and sends a screenshot without submitting, which is good for your
first few. `MAX_APPLIES_PER_DAY=25`. The dashboard also has an **Auto-apply** button on each job.

## Anti-bot measures

1. **patchright**: a Playwright fork that removes the CDP/automation leaks that Cloudflare and DataDome detect.
2. **Headful Chromium in Xvfb**: avoids the headless fingerprint. Set `BROWSER_CHANNEL=chrome` and
   build arg `INSTALL_CHROME=true` on amd64 to use real Google Chrome, which is the strongest option.
3. **Persistent profile per board**: cookies and clearance tokens survive restarts, so the service looks like a returning visitor.
4. **Sticky proxy per board** (`PROXIES`), which rotates after a block. On a VPS this matters most:
   datacenter IPs are flagged by Monster, Wellfound, Upwork and Glassdoor. Use residential or ISP proxies.
5. **Human pacing**: random delays, incremental scroll and mouse movement, and a shuffled query order every run.
6. **Back off instead of fighting**: if a challenge does not clear by itself within `CHALLENGE_WAIT_SECONDS`,
   the board pauses for `BLOCK_COOLDOWN_MINUTES`, doubling on repeated blocks. You get one Telegram alert.
   CAPTCHAs are **not** solved automatically. Retrying against a board that has already flagged you burns
   the IP and the account. The fix is a better proxy or an imported session.
7. **Session import** for logins with 2FA or CAPTCHA: `scripts/capture_session.py` (see below).

## Deploy on the VPS

Requirements: Ubuntu 22.04+ (or any Docker host), **2 vCPU / 4 GB RAM** recommended (2 GB works with
`SOURCES` limited to fewer browser boards), Docker + Compose plugin.

```bash
# 1. install docker
curl -fsSL https://get.docker.com | sh

# 2. copy the project and configure
scp -r jobhunter/ user@vps:~/      # or git clone your repo
cd ~/jobhunter
cp .env.example .env && nano .env   # OpenRouter key, titles, Telegram, DASHBOARD_TOKEN (openssl rand -hex 24)

# 3. your CV and applicant profile live in the repo's cv/ folder (mounted read-only):
#    cv/base_cv.md       - your CV in Markdown
#    cv/applicant.yaml   - form-filling facts (see config/applicant.example.yaml)

# 4. start
docker compose up -d --build
docker compose logs -f
```

Open the dashboard through an SSH tunnel. It is bound to localhost on purpose:

```bash
ssh -L 8080:localhost:8080 user@vps
# then browse http://localhost:8080/?token=YOUR_DASHBOARD_TOKEN   (sets a 30-day cookie)
```

If you want it public, put Caddy in front of it (`reverse_proxy localhost:8080` gives automatic HTTPS) and keep the token.

### Useful commands

```bash
docker compose run --rm jobhunter xvfb-run -a python -m app.run_once --sources dice,indeed   # one test pass
docker compose restart                       # reload .env / boards.yaml
docker compose exec jobhunter sqlite3 /data/jobhunter.db "select source,status,count(*) from jobs group by 1,2"
```

### Logins that need 2FA or a CAPTCHA

On your own computer:

```bash
pip install patchright && patchright install chromium
python scripts/capture_session.py wellfound https://wellfound.com/login
scp sessions/wellfound.json user@vps:~/jobhunter/data/sessions/
ssh user@vps "cd jobhunter && docker compose restart"
```

## Costs (OpenRouter)

These are rough per-job figures with the default models: scoring ≈ 4k input tokens on Gemini Flash (fractions of a cent).
Tailoring ≈ 8k in + 2.5k out on Claude Sonnet (a few cents). `MAX_SCORES_PER_RUN` and
`MAX_TAILORS_PER_RUN` cap spending. Set a credit limit on the OpenRouter key as well.

## Files

```
app/
  main.py               scheduler + dashboard (entry point)
  pipeline.py           crawl → filter → score → tailor → notify
  config.py             every setting, read from env
  db.py                 SQLite models (jobs, board health)
  scrapers/
    jobspy_scraper.py   LinkedIn, Indeed, Glassdoor, Google, ZipRecruiter
    boards.py           config-driven browser scraper + login flows
    browser.py          stealth browser pool, challenge detection, human pacing
    jsonld.py           schema.org JobPosting parser
  llm/                  OpenRouter client, prompts, scoring, tailoring, fabrication check
  render.py             Markdown → PDF via Chromium
  notify.py             Telegram
config/boards.yaml      URLs, link regexes, selectors, login steps (edit without rebuilding)
scripts/capture_session.py
tests/test_e2e.py       offline end-to-end test against a fake board
```

## Maintenance: when a board returns 0 jobs

Sites change their markup. The log prints `[board] N new job links` on every run, and the dashboard
shows each board's last success and last error. To fix a board, open its search URL in a normal browser and
copy the href of a job link. Then adjust `link_pattern` (or the URL params) in `config/boards.yaml` and run
`docker compose restart`. Detail pages are parsed from JSON-LD, so usually only the link regex needs updating.

## Notes

- Automated scraping is against the terms of service of most of these sites. Keep the volume low.
  The defaults (30 min interval, 1-2 pages, 15 detail pages per query) are close to what a person
  searching often would generate. Accounts you log in with can be restricted.
- The service **prepares** applications. It does not submit them. Read the tailored CV before you send it,
  especially when Telegram shows the "⚠ CHECK BEFORE SENDING" warning.
