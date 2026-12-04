"""All runtime configuration comes from environment variables (.env on the VPS)."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

CSV = Annotated[list[str], NoDecode]

ALL_SOURCES = [
    "linkedin", "indeed", "glassdoor", "google", "zip_recruiter",   # via JobSpy (HTTP)
    "wellfound", "flexjobs", "monster", "upwork", "dice",           # via stealth browser
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # ---------- what to search ----------
    job_titles: CSV = ["Senior Android Engineer"]
    locations: CSV = ["Remote"]
    remote_only: bool = True
    sources: CSV = ALL_SOURCES
    hours_old: int = 24                      # only jobs posted in the last N hours
    results_per_query: int = 25              # per source x title x location
    country_indeed: str = "usa"
    include_keywords: CSV = []               # at least one must appear (title+description), empty = no check
    exclude_keywords: CSV = []               # any hit in the title => drop
    exclude_companies: CSV = []

    # ---------- schedule ----------
    interval_minutes: int = 30
    run_on_start: bool = True
    jitter_seconds: int = 120                # random delay added to each run

    # ---------- LLM ----------
    llm_provider: str = "openrouter"         # "openrouter" (paid) or "gemini" (Google AI Studio, free tier)
    gemini_api_key: str = ""
    llm_rpm: int = 0                         # max requests per minute (0 = no limit); set for the free tier
    llm_reasoning_effort: str = ""           # e.g. "low" to make thinking models use fewer tokens
    llm_fallback_models: CSV = []            # tried in order when the main model is overloaded (503)
    openrouter_api_key: str = ""
    # With LLM_PROVIDER=gemini and an OPENROUTER_API_KEY set, OpenRouter takes over when Gemini is
    # out of free quota or overloaded, using these models:
    openrouter_scoring_model: str = "google/gemini-3.7-flash"
    openrouter_tailoring_model: str = "anthropic/claude-sonnet-4.5"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    scoring_model: str = "google/gemini-2.5-flash"
    tailoring_model: str = "anthropic/claude-sonnet-4.5"
    min_score_to_tailor: int = 70
    max_scores_per_run: int = 60             # cost guard
    max_tailors_per_run: int = 8             # cost guard
    candidate_constraints: str = ""          # e.g. "Remote only. Based in Cairo (UTC+2). Cannot relocate."
    cover_letter: bool = True

    # ---------- anti-bot / browser ----------
    proxies: CSV = []                        # http://user:pass@host:port, comma separated; rotated
    # Only these sources use PROXIES; the rest connect directly (saves bandwidth, and proxies
    # can make sites that already work worse). "all" = every source.
    proxy_sites: CSV = ["linkedin", "google", "zip_recruiter", "monster", "upwork"]
    headless: bool = False                   # False + Xvfb (Docker default) is harder to fingerprint
    browser_channel: str = "chromium"        # "chrome" = real Google Chrome (amd64 only), best stealth
    min_delay_ms: int = 1500
    max_delay_ms: int = 4500
    detail_pages_per_query: int = 15         # max job detail pages opened per board query
    block_cooldown_minutes: int = 120        # pause a board after it serves a CAPTCHA / block
    challenge_wait_seconds: int = 25         # time allowed for JS challenges (Cloudflare) to clear

    # ---------- board credentials (optional; logged-in sessions see more jobs) ----------
    wellfound_email: str = ""
    wellfound_password: str = ""
    flexjobs_email: str = ""
    flexjobs_password: str = ""
    upwork_email: str = ""
    upwork_password: str = ""
    dice_email: str = ""
    dice_password: str = ""
    monster_email: str = ""
    monster_password: str = ""

    # ---------- notifications ----------
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    notify_min_score: int = 70

    # ---------- auto-apply ----------
    auto_apply_enabled: bool = True          # show Apply/Skip buttons on Telegram job messages
    auto_apply_min_score: int = 101          # >= this score applies WITHOUT asking (101 = never)
    apply_dry_run: bool = False              # fill the form + screenshot, but do not press Submit
    max_applies_per_day: int = 25
    apply_use_proxy: bool = False            # ATS forms rarely block datacenter IPs
    answer_model: str = ""                   # model for screening questions (default: tailoring_model)
    applicant_profile: Path = Path("/data/applicant.yaml")

    # ---------- dashboard ----------
    dashboard_token: str = ""                # required to open the dashboard
    port: int = 8080

    # ---------- paths ----------
    data_dir: Path = Path("/data")
    cv_path: Path = Path("/data/cv/base_cv.md")
    boards_config: Path = Path("config/boards.yaml")

    @field_validator(
        "job_titles", "locations", "sources", "include_keywords", "exclude_keywords",
        "exclude_companies", "proxies", "proxy_sites", "llm_fallback_models", mode="before",
    )
    @classmethod
    def _split_csv(cls, v):
        if isinstance(v, str):
            return [x.strip() for x in v.split(",") if x.strip()]
        return v

    @field_validator("sources")
    @classmethod
    def _known_sources(cls, v):
        bad = [s for s in v if s not in ALL_SOURCES]
        if bad:
            raise ValueError(f"Unknown sources {bad}. Valid: {ALL_SOURCES}")
        return v

    @property
    def llm_api_key(self) -> str:
        return self.gemini_api_key if self.llm_provider == "gemini" else self.openrouter_api_key

    @field_validator("llm_provider")
    @classmethod
    def _provider(cls, v):
        v = (v or "openrouter").strip().lower()
        if v not in ("openrouter", "gemini"):
            raise ValueError("LLM_PROVIDER must be 'openrouter' or 'gemini'")
        return v

    def uses_proxy(self, source: str) -> bool:
        return bool(self.proxies) and ("all" in self.proxy_sites or source in self.proxy_sites)

    def credentials(self, board: str) -> tuple[str, str] | None:
        email = getattr(self, f"{board}_email", "")
        password = getattr(self, f"{board}_password", "")
        return (email, password) if email and password else None

    @property
    def db_url(self) -> str:
        return f"sqlite:///{self.data_dir / 'jobhunter.db'}"

    @property
    def output_dir(self) -> Path:
        return self.data_dir / "output"

    @property
    def browser_dir(self) -> Path:
        return self.data_dir / "browser"

    @property
    def sessions_dir(self) -> Path:
        return self.data_dir / "sessions"


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    for d in (s.data_dir, s.output_dir, s.browser_dir, s.sessions_dir, s.cv_path.parent):
        d.mkdir(parents=True, exist_ok=True)
    return s
