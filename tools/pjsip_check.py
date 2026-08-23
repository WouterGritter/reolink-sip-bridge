# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""Sanity-check the native SIP stack in whatever environment we are running in.

No network, no PBX -- just: does PJSIP start without a sound card, and do our
Python audio callbacks actually get called? Worth keeping around, because this
is the first thing to run when the container behaves differently to a plain
venv on the host.

    python tools/pjsip_check.py
"""
from __future__ import annotations

import gc
import sys
import time

import pjsua2 as pj

CLOCK_RATE = 8000
SAMPLES_PER_FRAME = CLOCK_RATE * 20 // 1000     # 20 ms
BYTES_PER_FRAME = SAMPLES_PER_FRAME * 2         # 16-bit linear

counters = {"requested": 0, "received": 0, "bytes_in": 0}


class LoopbackPort(pj.AudioMediaPort):
    """Emits a constant pattern and counts whatever is handed back."""

    def onFrameRequested(self, frame):
        counters["requested"] += 1
        frame.type = pj.PJMEDIA_FRAME_TYPE_AUDIO
        frame.buf = pj.ByteVector(b"\x11\x22" * SAMPLES_PER_FRAME)

    def onFrameReceived(self, frame):
        counters["received"] += 1
        counters["bytes_in"] += len(frame.buf)


def main() -> int:
    print(f"python           {sys.version.split()[0]}")
    print(f"directors        {'yes' if hasattr(pj.AudioMediaPort, '__disown__') else 'NO'}")

    endpoint = pj.Endpoint()
    endpoint.libCreate()

    config = pj.EpConfig()
    config.logConfig.level = 1
    config.logConfig.consoleLevel = 1
    endpoint.libInit(config)
    print(f"pjsip            {endpoint.libVersion().full}")

    transport = pj.TransportConfig()
    transport.port = 0                       # ephemeral, we are not registering
    endpoint.transportCreate(pj.PJSIP_TRANSPORT_UDP, transport)

    # No sound card here or in the container; the null device still drives the
    # conference bridge clock, which is what pumps our callbacks.
    endpoint.audDevManager().setNullDev()
    endpoint.libStart()
    print("endpoint         started (null audio device)")

    fmt = pj.MediaFormatAudio()
    fmt.type = pj.PJMEDIA_TYPE_AUDIO
    fmt.clockRate = CLOCK_RATE
    fmt.channelCount = 1
    fmt.bitsPerSample = 16
    fmt.frameTimeUsec = 20000

    port = LoopbackPort()
    port.createPort("rsb-check", fmt)
    print(f"custom port      created ({port.getPortInfo().name})")

    # Wire the port to itself so frames have somewhere to go.
    port.startTransmit(port)
    time.sleep(2.0)
    port.stopTransmit(port)

    expected = 2.0 / 0.020
    print(f"frames requested {counters['requested']} (expected ~{expected:.0f})")
    print(f"frames received  {counters['received']}, {counters['bytes_in']} bytes")

    # The port must be destroyed while the conference bridge still exists.
    # Dropping the last Python reference runs the C++ destructor; if we left it
    # to interpreter shutdown it would fire after libDestroy() and abort with
    # "pjmedia_conf_remove_port: Assertion `port < conf->max_ports' failed".
    del port
    gc.collect()

    endpoint.libDestroy()
    print("shutdown         clean")

    ok = counters["requested"] > expected * 0.5 and counters["received"] > 0
    print("\nRESULT:", "audio callbacks work" if ok else "!! callbacks NOT firing")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
