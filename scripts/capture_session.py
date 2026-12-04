"""Log in to a board by hand on YOUR computer and export the session cookies for the VPS.

Use this when automatic login fails (2FA, email codes, CAPTCHA on the login form).

    pip install patchright && patchright install chromium
    python scripts/capture_session.py upwork https://www.upwork.com/ab/account-security/login

A real browser window opens. Log in normally, then come back to the terminal and press Enter.
Copy the resulting sessions/<board>.json to the VPS:  ./data/sessions/<board>.json
The service imports those cookies the next time it starts (docker compose restart).
Re-capture when the session expires (you will get a Telegram block alert / zero results).
"""
import asyncio
import json
import sys
from pathlib import Path

from patchright.async_api import async_playwright


async def main(board: str, url: str):
    out = Path("sessions") / f"{board}.json"
    out.parent.mkdir(exist_ok=True)
    async with async_playwright() as pw:
        ctx = await pw.chromium.launch_persistent_context(
            user_data_dir=str(Path(".capture-profile") / board), headless=False, no_viewport=True)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto(url)
        await asyncio.get_running_loop().run_in_executor(
            None, input, f"\nLog in to {board} in the browser window, then press Enter here... ")
        state = await ctx.storage_state()
        out.write_text(json.dumps(state, indent=2))
        print(f"Saved {len(state['cookies'])} cookies to {out}")
        await ctx.close()


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    asyncio.run(main(sys.argv[1], sys.argv[2]))
