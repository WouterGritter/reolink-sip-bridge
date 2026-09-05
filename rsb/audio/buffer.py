# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""A thread-safe audio buffer sitting between a producer and PJSIP.

PJSIP pulls a frame every 20 ms on its own thread and will not wait, so every
hand-off needs a buffer. Three rules shape this one:

* underrun returns silence rather than blocking; a late frame must never stall
  the media thread;
* the backlog is capped, and overflow drops the *oldest* audio. For an intercom
  latency matters more than completeness.
* the backlog is actively pulled back down to `target_ms`. A reader taking one
  20 ms frame every 20 ms runs at exactly the right average rate and so can
  never work off a backlog: whatever depth a burst leaves behind is kept
  forever, and depth is delay.

Shedding takes pauses first, so latency disappears between words rather than in
the middle of one. What counts as a pause is tunable, and can be turned off
entirely (`quiet_peak` and `over_floor` both 0), which leaves only digital
silence droppable: nothing is ever cut, but backlog then has nowhere to go and
sits as delay until the hard `max_ms` cap sheds it the ugly way.

`target_ms` is only a floor. The cushion a producer needs depends on how evenly
it feeds us, so the buffer finds it: grow on running dry *while someone is
speaking*, give it back once the trouble stops. Running dry during a pause is
free and ignored -- an intercom is silent most of the time, and padding for
silent underruns would grow the buffer without ever making it useful.
"""
from __future__ import annotations

import threading
import time

from . import pcm

# A pause is measured against the room, not an absolute level: mic gain and a
# noisy doorway both lift room tone above any fixed threshold, and then nothing
# is ever quiet. Both halves are per-buffer, so AUDIO_QUIET_PEAK and
# AUDIO_QUIET_OVER_FLOOR can retune or disable them.
QUIET_PEAK = 600        # hard floor, about -35 dBFS
OVER_FLOOR = 1.8        # this far above the noise floor is somebody talking
FLOOR_RISE = 1.02       # per write: falls to a new quiet at once, rises slowly

GROW_MS = 40            # cushion added after an audible dropout
GROW_COOLDOWN = 0.5     # one gap is one dropout, however many frames it spans
SHRINK_MS = 20          # handed back after a spell without one
SHRINK_AFTER = 5.0      # seconds of calm before giving any back
SPEECH_MEMORY = 0.5     # an underrun this soon after speech was audible


def _bytes_for(milliseconds: int) -> int:
    return pcm.SAMPLE_RATE * milliseconds // 1000 * 2


class FrameBuffer:
    def __init__(self, max_ms: int = 200, target_ms: int | None = None,
                 name: str = "", quiet_peak: int = QUIET_PEAK,
                 over_floor: float = OVER_FLOOR) -> None:
        self.name = name
        self.quiet_peak = max(0, quiet_peak)
        self.over_floor = max(0.0, over_floor)
        self.max_bytes = _bytes_for(max_ms)
        self.floor_bytes = (self.max_bytes if target_ms is None
                            else min(_bytes_for(target_ms), self.max_bytes))
        self.target_bytes = self.floor_bytes
        self._data = bytearray()
        self._lock = threading.Lock()
        self._last_loud = 0.0
        self._last_dropout = 0.0
        self._floor = 0.0
        self.underruns = 0
        self.dropouts = 0
        self.dropped_bytes = 0
        self.trimmed_bytes = 0
        self.written_bytes = 0

    def write(self, data: bytes) -> None:
        with self._lock:
            level = pcm.peak(data)
            # Minimum statistics. Never seeded from the first chunk: if that
            # were someone shouting the floor would latch above every later
            # sound and nothing would count as speech again.
            self._floor = min(level, self._floor * FLOOR_RISE + 1)
            if level > self._quiet_level:
                self._last_loud = time.monotonic()
            self._data += data
            self.written_bytes += len(data)
            excess = len(self._data) - self.max_bytes
            if excess > 0:
                del self._data[:excess]
                self.dropped_bytes += excess

    def read(self, size: int = pcm.FRAME_BYTES) -> bytes:
        """Exactly `size` bytes, silence-padded if we are short."""
        with self._lock:
            now = time.monotonic()
            self._relax(now)
            self._trim(size)
            if len(self._data) >= size:
                chunk = bytes(self._data[:size])
                del self._data[:size]
                return chunk
            chunk = bytes(self._data)
            self._data.clear()
            self.underruns += 1
            if now - self._last_loud < SPEECH_MEMORY:
                self._grow(now)
        return chunk + b"\x00" * (size - len(chunk))

    def read_available(self, limit: int | None = None) -> bytes:
        """Whatever is buffered right now, without padding."""
        with self._lock:
            end = len(self._data) if limit is None else min(limit, len(self._data))
            chunk = bytes(self._data[:end])
            del self._data[:end]
            return chunk

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    @property
    def buffered_ms(self) -> float:
        with self._lock:
            return len(self._data) / 2 / pcm.SAMPLE_RATE * 1000

    def is_speech(self, frame: bytes) -> bool:
        """Is this frame somebody talking, or just the room?"""
        with self._lock:
            return pcm.peak(frame) > self._quiet_level

    @property
    def _quiet_level(self) -> float:
        """Peak below which a frame is a pause. Lock held.

        Zero on both halves leaves this at 0, and since a frame has to be *at
        or below* it to count, only digital silence is then a pause.
        """
        return max(self.quiet_peak, self._floor * self.over_floor)

    @property
    def target_ms(self) -> float:
        """The cushion the buffer has settled on."""
        return self.target_bytes / 2 / pcm.SAMPLE_RATE * 1000

    # -- internals ----------------------------------------------------------
    def _grow(self, now: float) -> None:
        """Ran dry mid-speech, so buy some cushion.

        One gap starves several frames in a row but is a single problem, hence
        the cooldown: otherwise a 100 ms gap buys 200 ms of cushion.
        """
        if now - self._last_dropout < GROW_COOLDOWN:
            return
        self.dropouts += 1
        self._last_dropout = now
        self.target_bytes = min(self.max_bytes,
                                self.target_bytes + _bytes_for(GROW_MS))

    def _relax(self, now: float) -> None:
        """Nothing has gone wrong for a while: try holding less audio."""
        if self.target_bytes <= self.floor_bytes:
            return
        if now - self._last_dropout < SHRINK_AFTER:
            return
        self._last_dropout = now        # one step per calm spell, not per frame
        self.target_bytes = max(self.floor_bytes,
                                self.target_bytes - _bytes_for(SHRINK_MS))

    def _trim(self, keeping: int) -> None:
        """Drop pauses from the front until the backlog is back at target.

        `keeping` is what the caller is about to take; only what stays behind
        becomes delay. Lock held.
        """
        excess = len(self._data) - keeping - self.target_bytes
        if excess <= 0:
            return
        frame = pcm.FRAME_BYTES
        quiet = self._quiet_level
        kept = bytearray()
        index = dropped = 0
        while index + frame <= len(self._data) and dropped < excess:
            chunk = self._data[index:index + frame]
            if pcm.peak(chunk) <= quiet:
                dropped += frame
            else:
                kept += chunk
            index += frame
        if dropped:
            self._data[:index] = kept
            self.trimmed_bytes += dropped

    def stats(self) -> str:
        def as_ms(value: int) -> float:
            return value / 2 / pcm.SAMPLE_RATE * 1000

        return (f"{self.name or 'buffer'}: {self.buffered_ms:.0f}ms buffered, "
                f"target settled at {self.target_ms:.0f}ms, "
                f"noise floor {self._floor:.0f}, "
                f"pause at/below {self._quiet_level:.0f}, "
                f"{self.dropouts} dropouts ({self.underruns} underruns), "
                f"{as_ms(self.trimmed_bytes):.0f}ms trimmed, "
                f"{as_ms(self.dropped_bytes):.0f}ms dropped")
