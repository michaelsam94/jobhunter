"""Markdown CV -> clean, ATS-friendly A4 PDF using the Chromium we already ship."""
from __future__ import annotations

from pathlib import Path

import markdown

try:
    from patchright.async_api import async_playwright
except ImportError:  # pragma: no cover
    from playwright.async_api import async_playwright

CSS = """
@page { size: A4; margin: 14mm 15mm; }
* { box-sizing: border-box; }
body { font-family: "Inter", "Helvetica Neue", Arial, sans-serif; font-size: 10.5pt;
       line-height: 1.4; color: #1a1a1a; margin: 0; }
h1 { font-size: 20pt; margin: 0 0 2pt; letter-spacing: -0.2pt; }
h1 + p { margin: 0 0 8pt; color: #444; font-size: 9.5pt; }
h2 { font-size: 11pt; text-transform: uppercase; letter-spacing: 0.8pt; color: #0b5cad;
     border-bottom: 1px solid #d0d7e2; padding-bottom: 2pt; margin: 11pt 0 5pt; }
h3 { font-size: 10.5pt; margin: 7pt 0 1pt; }
h3 + p, h3 + p em { margin: 0 0 3pt; color: #555; font-size: 9.5pt; }
p { margin: 3pt 0; }
ul { margin: 2pt 0 4pt; padding-left: 14pt; }
li { margin: 1.5pt 0; }
a { color: #0b5cad; text-decoration: none; }
h2, h3 { break-after: avoid; }
li { break-inside: avoid; }
"""

LETTER_CSS = """
@page { size: A4; margin: 25mm 22mm; }
body { font-family: "Inter", Arial, sans-serif; font-size: 11pt; line-height: 1.55; color: #1a1a1a; }
p { margin: 0 0 10pt; }
"""


def md_to_html(md_text: str, css: str = CSS) -> str:
    body = markdown.markdown(md_text, extensions=["extra", "sane_lists"])
    return f"<!doctype html><html><head><meta charset='utf-8'><style>{css}</style></head><body>{body}</body></html>"


def text_to_html(text: str) -> str:
    paras = "".join(f"<p>{p.strip().replace(chr(10), '<br>')}</p>" for p in text.split("\n\n") if p.strip())
    return f"<!doctype html><html><head><meta charset='utf-8'><style>{LETTER_CSS}</style></head><body>{paras}</body></html>"


async def render_pdfs(items: list[tuple[str, Path]], channel: str = "chromium") -> None:
    """items: (html, output_path). One headless browser for the whole batch."""
    if not items:
        return
    async with async_playwright() as pw:
        kw = {"channel": channel} if channel and channel != "chromium" else {}
        browser = await pw.chromium.launch(headless=True, **kw)
        try:
            page = await browser.new_page()
            for html, out in items:
                out.parent.mkdir(parents=True, exist_ok=True)
                await page.set_content(html, wait_until="load")
                await page.pdf(path=str(out), format="A4", print_background=True, prefer_css_page_size=True)
        finally:
            await browser.close()
