# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""Phase 1 test: sit on the doorbell's push channel and log button presses.

    python tools/watch_button.py

Press the doorbell; you should see a "DOORBELL BUTTON PRESSED" line. Ctrl-C to
stop. This talks to the camera only -- no SIP involved.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rsb import config, log  # noqa: E402
from rsb.doorbell.events import DoorbellEvents  # noqa: E402

presses = 0


def on_press() -> None:
    global presses
    presses += 1
    stamp = datetime.now().strftime("%H:%M:%S")
    print(f"\n  >>> press #{presses} at {stamp} <<<\n", flush=True)


async def main() -> int:
    log.setup()
    cfg = config.load(require_doorbell=True)
    watcher = DoorbellEvents(
        cfg.doorbell, on_press, debounce=cfg.bridge.ring_debounce,
    )
    try:
        await watcher.run()
    except KeyboardInterrupt:
        pass
    finally:
        await watcher.stop()
    print(f"\nsaw {presses} button press(es)")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\nstopped")
