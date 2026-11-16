# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""The "the door is not ready yet" tone.

Silence on a picked-up call is indistinguishable from a dead line, so the few
seconds before the doorbell's audio is usable get a short 425 Hz pip: 150 ms
on, 450 ms off.

The wait is only a few seconds, and the first moment of it is lost bringing
the phone to the ear. The Dutch ringing tone (one second on, four off) was
tried and failed exactly there: miss its first beep and four seconds of
silence follow, as long as the whole wait, and the line sounds dead. A pip
every second (200/800) was better but still easy to miss: people took a gap
for "connected" and started talking. At 600 ms the next pip is never more
than 450 ms away, too short a silence to mistake for the open line.

The Dutch plan uses 425 Hz throughout with meaning carried by cadence: dial
tone continuous, busy 500/500, congestion 250/250, and a three-tone
information signal at 950/1400/1800 Hz. A short pip with a long gap is none
of those, in particular not busy or congestion, which tell people to hang up.
"""
from __future__ import annotations

import math

from . import pcm

FREQUENCY_HZ = 425
ON_MS = 150
OFF_MS = 450
AMPLITUDE = 0.25
FADE_MS = 10            # ramp at each end; a sine cut at full amplitude clicks


class HoldTone:
    """The hold pip, endlessly, read one frame at a time."""

    def __init__(self, frequency: int = FREQUENCY_HZ, on_ms: int = ON_MS,
                 off_ms: int = OFF_MS, amplitude: float = AMPLITUDE) -> None:
        self._pattern = self._build(frequency, on_ms, off_ms, amplitude)
        self._offset = 0

    @staticmethod
    def _build(frequency: int, on_ms: int, off_ms: int,
               amplitude: float) -> bytes:
        samples = pcm.SAMPLE_RATE * on_ms // 1000
        fade = max(1, pcm.SAMPLE_RATE * FADE_MS // 1000)
        peak = amplitude * 32767
        out = bytearray()
        for n in range(samples):
            ramp = min(1.0, n / fade, (samples - n) / fade)
            value = peak * ramp * math.sin(2 * math.pi * frequency * n
                                           / pcm.SAMPLE_RATE)
            out += int(value).to_bytes(2, "little", signed=True)
        out += b"\x00" * (pcm.SAMPLE_RATE * off_ms // 1000 * 2)
        return bytes(out) or pcm.SILENCE_FRAME

    def read(self, size: int = pcm.FRAME_BYTES) -> bytes:
        out = bytearray()
        while len(out) < size:
            chunk = self._pattern[self._offset:self._offset + size - len(out)]
            self._offset += len(chunk)
            if self._offset >= len(self._pattern):
                self._offset = 0
            out += chunk
        return bytes(out)
