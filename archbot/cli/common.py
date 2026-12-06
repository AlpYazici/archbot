"""What the local (non-HTTP) commands share: logging setup and one Engine per command run."""

from __future__ import annotations

import asyncio
import logging

from ..config import get_settings


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )


def engine_run(coro_fn):
    from ..engine import Engine

    engine = Engine(get_settings())
    try:
        return asyncio.run(coro_fn(engine))
    finally:
        engine.close()
