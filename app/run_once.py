"""Run one pipeline pass from the CLI, useful for testing config changes.

    docker compose run --rm jobhunter xvfb-run -a python -m app.run_once
    docker compose run --rm jobhunter xvfb-run -a python -m app.run_once --sources dice,upwork
"""
import argparse
import asyncio
import json
import logging

from .config import get_settings
from .db import init_db
from .pipeline import Pipeline

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


async def _main(sources: str | None):
    s = get_settings()
    if sources:
        s.sources = [x.strip() for x in sources.split(",") if x.strip()]
    init_db()
    p = Pipeline(s)
    try:
        await p.run()
        print(json.dumps(p.last_run, indent=2, default=str))
    finally:
        await p.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", help="comma-separated subset of SOURCES")
    asyncio.run(_main(ap.parse_args().sources))
