"""Generic application-form handling: read every field, decide answers, fill, submit, verify.

Answers come from three places, in order:
  1. rules       - name, email, phone, links, CV upload, EEO "decline" ... (no LLM)
  2. extra_answers in applicant.yaml - exact answers you give for recurring questions
  3. LLM         - other questions, answered ONLY from your CV + profile; anything it cannot
                   answer truthfully comes back as NEEDS_HUMAN, and if that question is required
                   the application stops and you get the job for manual applying.
"""
from __future__ import annotations

import difflib
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from .profile import Profile

log = logging.getLogger(__name__)

NEEDS_HUMAN = "NEEDS_HUMAN"

EXTRACT_JS = r"""
() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim().slice(0, 400);
  const textOf = el => el ? clean(el.innerText || el.textContent) : '';
  const ownLabel = el => {
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) return textOf(l); }
    const l = el.closest('label'); if (l) return textOf(l);
    const by = el.getAttribute('aria-labelledby');
    if (by) return clean(by.split(/\s+/).map(id => textOf(document.getElementById(id))).join(' '));
    return clean(el.getAttribute('aria-label') || '');
  };
  const questionLabel = el => {
    const fs = el.closest('fieldset');
    if (fs) { const lg = fs.querySelector('legend'); if (lg) return textOf(lg); }
    let c = el.parentElement;
    for (let i = 0; c && i < 6; i++, c = c.parentElement) {
      const l = c.querySelector(':scope > label, :scope > legend, :scope > .application-label, :scope > [class*="label"], :scope > [class*="question"], :scope > p, :scope > span');
      if (l && !l.contains(el)) { const t = textOf(l); if (t) return t; }
    }
    return '';
  };
  const out = [];
  let i = 0;
  for (const el of document.querySelectorAll('input, textarea, select')) {
    const type = (el.type || el.tagName).toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset', 'search', 'password'].includes(type)) continue;
    const visible = !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
    if (!visible && !['file', 'radio', 'checkbox'].includes(type)) continue;
    if (el.disabled) continue;
    el.setAttribute('data-jh', String(i));
    const own = ownLabel(el);
    const q = (type === 'radio' || type === 'checkbox') ? questionLabel(el) : (own || questionLabel(el));
    out.push({
      idx: i, tag: el.tagName.toLowerCase(), type, name: el.name || '', id: el.id || '',
      label: q || own || clean(el.placeholder) || el.name || '',
      option_label: (type === 'radio' || type === 'checkbox') ? own : '',
      required: !!(el.required || el.getAttribute('aria-required') === 'true' || /\*\s*$/.test(q || own)),
      role: el.getAttribute('role') || '', value: el.value || '',
      options: el.tagName === 'SELECT' ? Array.from(el.options).map(o => clean(o.text)).filter(t => t && !/^(select|choose|--|please select)/i.test(t)) : [],
      accept: el.getAttribute('accept') || '',
    });
    i++;
  }
  return out;
}
"""


@dataclass
class Field:
    key: str                      # stable id for the LLM round-trip
    kind: str                     # text | textarea | select | radio | checkboxes | checkbox | file | combobox
    label: str
    required: bool
    idx: list[int]                # data-jh indexes (several for radio/checkbox groups)
    options: list[str] = field(default_factory=list)
    name: str = ""
    accept: str = ""
    answer: str | None = None
    source: str = ""

    def hay(self) -> str:
        return f"{self.label} {self.name}".lower()


def group_fields(raw: list[dict]) -> list[Field]:
    fields: list[Field] = []
    groups: dict[str, Field] = {}
    for r in raw:
        t = r["type"]
        if t in ("radio", "checkbox") and r["name"] and sum(1 for x in raw if x["name"] == r["name"]) > 1:
            g = groups.get(r["name"])
            if not g:
                g = Field(f"f{len(fields)}", "radio" if t == "radio" else "checkboxes",
                          r["label"], r["required"], [], [], r["name"])
                groups[r["name"]] = g
                fields.append(g)
            g.idx.append(r["idx"])
            g.options.append(r["option_label"] or r["value"])
            g.required = g.required or r["required"]
            continue
        if t == "checkbox":
            kind = "checkbox"
            label = r["option_label"] or r["label"]
        elif t == "file":
            kind, label = "file", r["label"]
        elif r["tag"] == "select":
            kind, label = "select", r["label"]
        elif r["role"] == "combobox":
            kind, label = "combobox", r["label"]
        elif r["tag"] == "textarea":
            kind, label = "textarea", r["label"]
        else:
            kind, label = "text", r["label"]
        fields.append(Field(f"f{len(fields)}", kind, label, r["required"], [r["idx"]],
                            r["options"], r["name"], r.get("accept", "")))
    return fields


# ------------------------------------------------------------------ rules
DECLINE = re.compile(r"decline|don.?t wish|do not wish|prefer not|not to (say|answer|disclose)|choose not", re.I)
EEO = re.compile(r"\b(gender|race|ethnic|hispanic|latino|veteran|disabilit|sexual orientation|transgender)\b", re.I)


def rule_answer(f: Field, p: Profile, files: dict[str, Path], cover_text: str) -> str | None:
    h = f.hay()
    if f.kind == "file":
        if re.search(r"cover", h):
            return str(files["cover"]) if files.get("cover") else ""
        if re.search(r"resume|cv\b|curriculum", h) or not f.label.strip() or "attach" in h:
            return str(files["cv"])
        return ""
    for k, v in p.extra_answers.items():          # user-provided exact answers win
        if k and k in h:
            return v
    if EEO.search(h):
        return p.get("eeo_answer") or "Decline to self-identify"
    if f.kind in ("text", "combobox"):
        if re.search(r"first.?name|given.?name|forename", h):
            return p["first_name"]
        if re.search(r"last.?name|surname|family.?name", h):
            return p["last_name"]
        if re.search(r"preferred.?name", h):
            return p["first_name"]
        if re.search(r"\b(full.?)?name\b", h) and not re.search(r"company|employer|school|reference|manager", h):
            return p.full_name
        if re.search(r"e-?mail", h):
            return p["email"]
        if re.search(r"phone|mobile|tel\b", h):
            return str(p["phone"])
        if re.search(r"linkedin", h):
            return p.get("linkedin", "")
        if re.search(r"github", h):
            return p.get("github", "")
        if re.search(r"portfolio|website|personal.?site|blog|other.?(link|url)", h):
            return p.get("portfolio", "")
        if re.search(r"current.?(company|employer)|company.?name|employer", h):
            return p.get("current_company", "")
        if re.search(r"current.?(title|role|position)|job.?title", h):
            return p.get("current_title", "")
        if re.search(r"\bcity\b", h) and p.get("city"):
            return p["city"]
        if re.search(r"\bcountry\b", h) and p.get("country"):
            return p["country"]
        if re.search(r"location|where.*(based|located|live)|address", h):
            return p.get("location", "")
        if re.search(r"pronoun", h) and p.get("pronouns"):
            return p["pronouns"]
    if re.search(r"cover.?letter", h) and f.kind == "textarea":
        return cover_text
    if re.search(r"how did you (hear|find|learn)|source|referr", h) and p.get("how_did_you_hear"):
        return p["how_did_you_hear"]
    if f.kind == "checkbox" and re.search(r"privacy|consent|agree|acknowledge|terms|accurate|certify|gdpr|data", h):
        return "yes"
    return None


# ------------------------------------------------------------------ LLM
ANSWER_SYSTEM = """You fill in a job application form for the candidate below. Answer each question
ONLY with facts from the candidate's CV and profile. Rules:
- Never invent experience, numbers, dates, certifications, legal status or preferences.
- If a truthful answer is not determined by the CV/profile, answer exactly NEEDS_HUMAN.
- For select/radio questions answer with one option copied EXACTLY from the given options.
- For checkboxes (multi) answer with a JSON list of exact options.
- Yes/No questions about having a skill: "Yes" only if the CV shows it.
- Short free-text questions: 1-3 sentences, first person, specific, no fluff.
- "Years of experience with X": derive from CV dates only when unambiguous, else NEEDS_HUMAN.
Return ONLY a JSON object mapping each key to its answer."""


async def llm_answers(llm, model: str, fields: list[Field], cv: str, p: Profile, job) -> None:
    pending = [f for f in fields if f.answer is None and f.kind not in ("file",)]
    if not pending:
        return
    qs = [{"key": f.key, "question": f.label, "type": f.kind, "required": f.required,
           **({"options": f.options} if f.options else {})} for f in pending]
    user = (f"JOB: {job.title} at {job.company}\n\nCANDIDATE PROFILE:\n{p.as_prompt()}\n\n"
            f"CANDIDATE CV:\n{cv[:14000]}\n\nQUESTIONS:\n{json.dumps(qs, ensure_ascii=False, indent=1)}")
    from ..llm.openrouter import parse_json
    raw = await llm.chat(model, ANSWER_SYSTEM, user, temperature=0, max_tokens=2500, json_mode=True)
    data = parse_json(raw)
    for f in pending:
        v = data.get(f.key)
        if isinstance(v, list):
            v = json.dumps(v)
        f.answer = NEEDS_HUMAN if v is None else str(v).strip()
        f.source = "llm"


# ------------------------------------------------------------------ filling
def best_option(answer: str, options: list[str]) -> int | None:
    if not options:
        return None
    a = answer.strip().lower()
    for i, o in enumerate(options):
        if o.strip().lower() == a:
            return i
    if DECLINE.search(a):
        for i, o in enumerate(options):
            if DECLINE.search(o):
                return i
    for i, o in enumerate(options):
        if a and (a in o.lower() or o.lower() in a) and len(o) > 1:
            return i
    m = difflib.get_close_matches(a, [o.lower() for o in options], n=1, cutoff=0.6)
    return [o.lower() for o in options].index(m[0]) if m else None


async def fill(page, f: Field) -> bool:
    if f.answer in (None, "", NEEDS_HUMAN):
        return f.answer == ""  # empty = intentionally skipped optional field
    loc = lambda i: page.locator(f'[data-jh="{i}"]')  # noqa: E731
    a = f.answer
    try:
        if f.kind == "file":
            await loc(f.idx[0]).set_input_files(a)
        elif f.kind in ("text", "textarea"):
            await loc(f.idx[0]).fill(a)
        elif f.kind == "combobox":
            el = loc(f.idx[0])
            await el.click()
            await el.fill(a)
            await page.wait_for_timeout(900)
            await el.press("Enter")
        elif f.kind == "select":
            i = best_option(a, f.options)
            if i is None:
                return False
            await loc(f.idx[0]).select_option(label=f.options[i])
        elif f.kind == "radio":
            i = best_option(a, f.options)
            if i is None:
                return False
            await loc(f.idx[i]).check(force=True)
        elif f.kind == "checkboxes":
            wanted = json.loads(a) if a.startswith("[") else [a]
            ok = False
            for w in wanted:
                i = best_option(str(w), f.options)
                if i is not None:
                    await loc(f.idx[i]).check(force=True)
                    ok = True
            return ok
        elif f.kind == "checkbox":
            if a.lower() in ("yes", "true", "1", "checked"):
                await loc(f.idx[0]).check(force=True)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("fill failed for %r: %s", f.label, e)
        return False


# ------------------------------------------------------------------ submit + verify
SUCCESS = re.compile(
    r"thank(s| you)[^.]{0,40}(appl|submi|interest)|application (has been |was )?(received|submitted|sent)"
    r"|we('ve| have) received your application|successfully (submitted|applied)|application complete",
    re.I)
SUBMIT_SELECTORS = [
    'button[type="submit"]:visible', 'input[type="submit"]:visible',
    'button:has-text("Submit application"):visible', 'button:has-text("Submit Application"):visible',
    'button:has-text("Submit"):visible', 'button:has-text("Apply"):visible',
]


async def submit_and_verify(page) -> tuple[bool, str]:
    before = page.url
    btn = None
    for sel in SUBMIT_SELECTORS:
        cand = page.locator(sel)
        if await cand.count():
            btn = cand.last
            break
    if btn is None:
        return False, "submit button not found"
    await btn.click()
    for _ in range(20):
        await page.wait_for_timeout(1000)
        try:
            body = await page.inner_text("body", timeout=3000)
        except Exception:  # noqa: BLE001
            continue
        if SUCCESS.search(body) or re.search(r"confirm|thank|success", page.url, re.I) and page.url != before:
            return True, "application submitted"
        if await page.locator("iframe[src*='recaptcha/api2/bframe']:visible, iframe[src*='hcaptcha'][src*='challenge']:visible").count():
            return False, "CAPTCHA challenge after submit"
    errors = await page.eval_on_selector_all(
        "[aria-invalid='true'], .error:visible, .field-error, [class*='error-message'], [role='alert']",
        "els => els.map(e => (e.innerText || e.getAttribute('name') || '').trim()).filter(Boolean).slice(0, 6)")
    return False, "no confirmation after submit" + (f" - form errors: {'; '.join(errors)}" if errors else "")
