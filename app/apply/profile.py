"""Applicant profile: the facts used to fill application forms (cv/applicant.yaml)."""
from __future__ import annotations

from pathlib import Path

import yaml

FIELDS = (
    "first_name", "last_name", "email", "phone", "location", "city", "country",
    "linkedin", "github", "portfolio", "current_company", "current_title",
    "years_experience", "notice_period", "salary_expectation", "work_authorization",
    "requires_sponsorship", "willing_to_relocate", "remote_preference", "how_did_you_hear",
    "eeo_answer", "pronouns",
)


class Profile(dict):
    @property
    def full_name(self) -> str:
        return f"{self.get('first_name', '')} {self.get('last_name', '')}".strip()

    @property
    def extra_answers(self) -> dict[str, str]:
        return {str(k).lower(): str(v) for k, v in (self.get("extra_answers") or {}).items()}

    def as_prompt(self) -> str:
        lines = [f"{k}: {self.get(k)}" for k in FIELDS if self.get(k) not in (None, "")]
        for k, v in self.extra_answers.items():
            lines.append(f'answer to "{k}": {v}')
        return "\n".join(lines)


def load_profile(path: Path) -> Profile:
    if not path.exists():
        raise FileNotFoundError(f"applicant profile not found: {path} (copy config/applicant.example.yaml)")
    data = yaml.safe_load(path.read_text()) or {}
    p = Profile({k: ("" if v is None else v) for k, v in data.items()})
    for req in ("first_name", "last_name", "email", "phone"):
        if not p.get(req):
            raise ValueError(f"applicant profile is missing '{req}'")
    return p
