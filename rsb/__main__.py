# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the bridge.

    python -m rsb

Runs until interrupted: answers calls to our extension, and dials RING_TARGET
when the doorbell button is pressed.
"""
from __future__ import annotations

import logging
import sys

from . import config, log
from .bridge import Bridge

_LOGGER = logging.getLogger("rsb")


def main() -> int:
    log.setup()
    try:
        cfg = config.load(require_doorbell=True, require_sip=True)
    except config.ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2

    bridge = Bridge(cfg)
    try:
        bridge.run()
    except KeyboardInterrupt:
        pass
    except Exception:
        _LOGGER.exception("bridge failed")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
