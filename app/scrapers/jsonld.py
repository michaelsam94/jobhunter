"""Parse schema.org JobPosting JSON-LD.

Most job boards embed it on detail pages for Google for Jobs, which makes it far more
stable than CSS selectors: sites redesign their HTML often, but rarely break their SEO markup.
"""
from __future__ import annotations

import json
from typing import Any

from markdownify import markdownify


def _walk(node: Any):
    if isinstance(node, list):
        for n in node:
            yield from _walk(n)
    elif isinstance(node, dict):
        yield node
        for key in ("@graph", "mainEntity", "itemListElement"):
            if key in node:
                yield from _walk(node[key])


def find_job_posting(raw_scripts: list[str]) -> dict | None:
    for raw in raw_scripts:
        try:
            data = json.loads(raw.strip())
        except (json.JSONDecodeError, ValueError):
            continue
        for node in _walk(data):
            t = node.get("@type")
            types = t if isinstance(t, list) else [t]
            if "JobPosting" in types:
                return node
    return None


def _first(v):
    return v[0] if isinstance(v, list) and v else v


def _location(jp: dict) -> str:
    parts = []
    for loc in (jp.get("jobLocation") or []) if isinstance(jp.get("jobLocation"), list) else [jp.get("jobLocation")]:
        if not isinstance(loc, dict):
            continue
        addr = loc.get("address") or {}
        if isinstance(addr, str):
            parts.append(addr)
            continue
        country = addr.get("addressCountry")
        if isinstance(country, dict):
            country = country.get("name")
        p = ", ".join(str(x) for x in (addr.get("addressLocality"), addr.get("addressRegion"), country) if x)
        if p:
            parts.append(p)
    req = jp.get("applicantLocationRequirements")
    for r in req if isinstance(req, list) else [req]:
        if isinstance(r, dict) and r.get("name"):
            parts.append(f"Remote ({r['name']})")
    return " | ".join(dict.fromkeys(parts))


def _salary(jp: dict) -> str:
    bs = jp.get("baseSalary")
    if not isinstance(bs, dict):
        return ""
    cur = bs.get("currency", "")
    val = bs.get("value")
    if isinstance(val, dict):
        lo, hi, unit = val.get("minValue"), val.get("maxValue"), val.get("unitText", "")
        amt = val.get("value")
        rng = f"{lo}-{hi}" if lo or hi else str(amt or "")
        return f"{rng} {cur} / {unit}".strip(" /")
    return f"{val} {cur}".strip() if val else ""


def to_fields(jp: dict) -> dict:
    org = _first(jp.get("hiringOrganization"))
    company = org.get("name", "") if isinstance(org, dict) else str(org or "")
    desc_html = jp.get("description") or ""
    loc_type = str(jp.get("jobLocationType") or "").upper()
    ident = jp.get("identifier")
    return {
        "title": (jp.get("title") or "").strip(),
        "company": company.strip(),
        "location": _location(jp),
        "description": markdownify(desc_html, heading_style="ATX").strip() if "<" in desc_html else desc_html.strip(),
        "salary": _salary(jp),
        "is_remote": True if "TELECOMMUTE" in loc_type else None,
        "posted_at": str(jp.get("datePosted") or ""),
        "external_id": str(ident.get("value", "")) if isinstance(ident, dict) else str(ident or ""),
        "apply_url": str(jp.get("url") or ""),
    }
