# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""Save bus audio (16-bit linear PCM) as a WAV, so a test can be listened to."""
from __future__ import annotations

import wave
from pathlib import Path

from . import pcm


def write_wav(path: str | Path, data: bytes, rate: int = pcm.SAMPLE_RATE) -> Path:
    path = Path(path)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(pcm.CHANNELS)
        handle.setsampwidth(pcm.BITS_PER_SAMPLE // 8)
        handle.setframerate(rate)
        handle.writeframes(data)
    return path
