# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""The bridge's internal audio bus: 16-bit signed linear PCM, 8 kHz, mono.

That is PJSIP's native format once G.711 is decoded, so the SIP leg needs no
conversion at all. The doorbell's ONVIF backchannel wants mu-law, and its
microphone arrives as 16 kHz AAC; both are converted at their own edge (see
rsb.audio.g711 and the ffmpeg pipelines) rather than in the middle.

8 kHz is deliberate: G.711 is the only codec in play end to end, so running the
conference bridge at 8 kHz avoids a resample on every frame.
"""
from __future__ import annotations

import array
import math
import sys

SAMPLE_RATE = 8000
CHANNELS = 1
BITS_PER_SAMPLE = 16
FRAME_MS = 20

FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000      # 160
FRAME_BYTES = FRAME_SAMPLES * BITS_PER_SAMPLE // 8  # 320

SILENCE_FRAME = b"\x00" * FRAME_BYTES


def rms(pcm: bytes) -> float:
    """Loudness of a PCM buffer, 0.0 (silence) .. 1.0 (full scale)."""
    count = len(pcm) // 2
    if not count:
        return 0.0
    total = 0
    for i in range(0, count * 2, 2):
        sample = int.from_bytes(pcm[i:i + 2], "little", signed=True)
        total += sample * sample
    return math.sqrt(total / count) / 32768.0


def peak(data: bytes) -> int:
    """Loudest sample in a PCM buffer, 0 .. 32768.

    Runs on every frame the buffers consider dropping, hence `array` rather
    than rms()'s Python loop.
    """
    if len(data) < 2:
        return 0
    samples = array.array("h")
    samples.frombytes(data[:len(data) // 2 * 2])
    if sys.byteorder != "little":
        samples.byteswap()
    return max(max(samples), -min(samples))


def tone(frequency: int = 440, milliseconds: int = 1000,
         amplitude: float = 0.3) -> bytes:
    """A sine wave, for proving an audio path end to end."""
    samples = SAMPLE_RATE * milliseconds // 1000
    peak = amplitude * 32767
    return b"".join(
        int(peak * math.sin(2 * math.pi * frequency * n / SAMPLE_RATE))
        .to_bytes(2, "little", signed=True)
        for n in range(samples)
    )
