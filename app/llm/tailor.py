from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from ..config import Settings
from .openrouter import OpenRouter, parse_json
from .prompts import SCORING_SYSTEM, SCORING_USER, TAILOR_SYSTEM, TAILOR_USER

log = logging.getLogger(__name__)

MAX_DESC = 12000


@dataclass
class Score:
    score: int
    summary: str
    matches: list[str]
    gaps: list[str]
    violation: str

    def reason_text(self) -> str:
        parts = [self.summary]
        if self.matches:
            parts.append("+ " + "; ".join(self.matches[:5]))
        if self.gaps:
            parts.append("- " + "; ".join(self.gaps[:5]))
        if self.violation:
            parts.append("!! " + self.violation)
        return "\n".join(parts)


@dataclass
class Tailored:
    cv_markdown: str
    cover_letter: str
    notes: str
    warnings: list[str]


def salvage_score(raw: str) -> dict:
    m = re.search(r'"score"\s*:\s*(\d{1,3})', raw)
    if not m:
        raise ValueError(f"unparseable scoring reply: {raw[:200]!r}")
    s = re.search(r'"summary"\s*:\s*"((?:[^"\\]|\\.)*)"', raw)
    v = re.search(r'"hard_constraint_violation"\s*:\s*"((?:[^"\\]|\\.)+)"', raw)
    return {"score": int(m.group(1)), "summary": s.group(1) if s else "(reply truncated)",
            "matches": [], "gaps": [], "hard_constraint_violation": v.group(1) if v else ""}


async def score_job(llm: OpenRouter, s: Settings, cv: str, job) -> Score:
    user = SCORING_USER.format(
        constraints=s.candidate_constraints or "none",
        cv=cv[:15000], source=job.source, title=job.title, company=job.company or "?",
        location=job.location or "?", salary=job.salary or "?",
        description=(job.description or "(no description)")[:MAX_DESC],
    )
    raw = await llm.chat(s.scoring_model, SCORING_SYSTEM, user, temperature=0, max_tokens=2000, json_mode=True)
    try:
        d = parse_json(raw)
    except ValueError:
        d = salvage_score(raw)  # answer cut off mid-JSON: keep the score and summary if present

    sc = max(0, min(100, int(d.get("score", 0))))
    violation = str(d.get("hard_constraint_violation") or "").strip()
    if violation:
        sc = min(sc, 30)
    return Score(sc, str(d.get("summary", "")), list(d.get("matches") or []), list(d.get("gaps") or []), violation)


def _block(text: str, name: str) -> str:
    m = re.search(rf"===\s*{name}\s*===\s*(.*?)(?=\n===\s*[A-Z_]+\s*===|\Z)", text, re.S)
    return m.group(1).strip() if m else ""


_YEAR = re.compile(r"\b(19|20)\d{2}\b")
_NUM = re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:%|k\b|m\b|\+)", re.I)


def fabrication_check(original: str, tailored: str) -> list[str]:
    """Cheap guard against the model inventing dates or metrics."""
    warnings = []
    orig_years = {m.group(0) for m in _YEAR.finditer(original)}
    new_years = {m.group(0) for m in _YEAR.finditer(tailored)} - orig_years
    if new_years:
        warnings.append(f"years not in original CV: {', '.join(sorted(new_years))}")
    norm = lambda x: re.sub(r"\s+", "", x.lower())  # noqa: E731
    orig_nums = {norm(m.group(0)) for m in _NUM.finditer(original)}
    new_nums = {m.group(0) for m in _NUM.finditer(tailored) if norm(m.group(0)) not in orig_nums}
    if new_nums:
        warnings.append(f"metrics not in original CV: {', '.join(sorted(new_nums))}")
    return warnings


async def tailor_cv(llm: OpenRouter, s: Settings, cv: str, job) -> Tailored:
    user = TAILOR_USER.format(
        cover_letter="yes" if s.cover_letter else "no (output NONE)",
        cv=cv, title=job.title, company=job.company or "?", location=job.location or "?",
        source=job.source, description=(job.description or "")[:MAX_DESC],
    )
    raw = await llm.chat(s.tailoring_model, TAILOR_SYSTEM, user, temperature=0.4, max_tokens=6000)
    cv_md = _block(raw, "CV")
    if not cv_md or not cv_md.lstrip().startswith("#"):
        raise ValueError("model did not return a CV block")
    cover = _block(raw, "COVER_LETTER")
    if cover.strip().upper() == "NONE":
        cover = ""
    return Tailored(cv_md, cover, _block(raw, "NOTES"), fabrication_check(cv, cv_md + "\n" + cover))
