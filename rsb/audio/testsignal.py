# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""A recognisable test pattern, used to prove an audio path before the real
doorbell audio is wired in: a short beep once a second over silence."""
from __future__ import annotations

from . import pcm


def beep_pattern(frequency: int = 440, beep_ms: int = 200,
                 period_ms: int = 1000) -> bytes:
    """One period of 'beep then silence', as bus-format PCM."""
    beep = pcm.tone(frequency, beep_ms)
    quiet = b"\x00" * (pcm.SAMPLE_RATE * (period_ms - beep_ms) // 1000 * 2)
    return beep + quiet
