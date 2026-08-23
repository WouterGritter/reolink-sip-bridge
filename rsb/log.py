# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""Logging setup shared by every entry point."""
from __future__ import annotations

import logging
import os


def setup(level: str | None = None) -> None:
    logging.basicConfig(
        level=(level or os.getenv("LOG_LEVEL", "INFO")).upper(),
        format="%(asctime)s %(levelname)-7s %(name)-22s %(message)s",
        datefmt="%H:%M:%S",
    )
    # These are chatty at DEBUG and drown out our own output.
    for noisy in ("urllib3", "asyncio", "reolink_aio.api"):
        logging.getLogger(noisy).setLevel(logging.INFO)
