# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""The doorbell's microphone, as a stream of bus-format PCM.

The camera only offers its microphone inside the RTSP stream, as 16 kHz AAC
(`MPEG4-GENERIC/16000`), so ffmpeg does the decode and resample for us. We ask
the RTSP demuxer for the audio track only -- otherwise ffmpeg would pull and
discard the whole H.264 video stream just to reach it.

Output goes into a FrameBuffer that PJSIP drains directly on its media thread.
The buffer is deliberately shallow: ffmpeg hands over one 64 ms AAC frame at a
time and sometimes three at once, and every millisecond held is a millisecond
the visitor waits to be heard.
"""
from __future__ import annotations

import logging
import shutil
import subprocess
import threading
import time
from typing import Optional

from ..audio import pcm
from ..audio.buffer import OVER_FLOOR, QUIET_PEAK, FrameBuffer
from ..config import DoorbellConfig

_LOGGER = logging.getLogger(__name__)

READ_CHUNK = pcm.FRAME_BYTES * 2        # 40 ms per read
RESTART_DELAY = 2.0


class MicError(RuntimeError):
    pass


class DoorbellMic:
    """Runs ffmpeg against the doorbell's RTSP stream and buffers the audio."""

    def __init__(
        self,
        cfg: DoorbellConfig,
        ffmpeg: str = "ffmpeg",
        stream: Optional[str] = None,
        buffer_ms: int = 200,
        target_ms: int = 60,
        gain_db: Optional[float] = None,
        agc: Optional[bool] = None,
        quiet_peak: int = QUIET_PEAK,
        over_floor: float = OVER_FLOOR,
    ) -> None:
        self.cfg = cfg
        self.ffmpeg = ffmpeg
        self.stream = stream or cfg.stream
        self.gain_db = cfg.mic_gain_db if gain_db is None else gain_db
        self.agc = cfg.mic_agc if agc is None else agc
        self.buffer = FrameBuffer(max_ms=buffer_ms, target_ms=target_ms,
                                  name="doorbell-mic", quiet_peak=quiet_peak,
                                  over_floor=over_floor)
        self._process: Optional[subprocess.Popen] = None
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._first_audio = threading.Event()
        self.bytes_read = 0

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        if shutil.which(self.ffmpeg) is None:
            raise MicError(f"ffmpeg not found: {self.ffmpeg!r}")
        self._stop.clear()
        thread = threading.Thread(target=self._supervise, name="mic-supervisor",
                                  daemon=True)
        thread.start()
        self._threads.append(thread)

    def stop(self) -> None:
        self._stop.set()
        self._kill()
        for thread in self._threads:
            thread.join(timeout=3.0)
        self._threads.clear()

    def __enter__(self) -> "DoorbellMic":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    def wait_for_audio(self, timeout: float = 15.0) -> bool:
        """Block until the first real audio arrives (i.e. ffmpeg connected)."""
        return self._first_audio.wait(timeout)

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    # -- audio --------------------------------------------------------------
    def read(self, frames: int = 1) -> bytes:
        return self.buffer.read(pcm.FRAME_BYTES * frames)

    def read_available(self) -> bytes:
        return self.buffer.read_available()

    # -- internals ----------------------------------------------------------
    def _command(self) -> list[str]:
        command = [
            self.ffmpeg,
            "-hide_banner",
            "-loglevel", "warning",
            "-rtsp_transport", "tcp",       # survives better than UDP here
            "-allowed_media_types", "audio",  # do not pull the video track
            "-fflags", "nobuffer",
            "-flags", "low_delay",
            "-i", self.cfg.rtsp_url(self.stream),
            "-vn",
            "-map", "0:a:0",
        ]
        filters = []
        if self.gain_db:
            filters.append(f"volume={self.gain_db}dB")
        if self.agc:
            # Rides the gain on speech itself, so a visitor standing back is
            # levelled up without amplifying the gaps between words.
            filters.append("speechnorm=e=12.5:r=0.0001:l=1")
        if filters:
            # Before the resample, so these work on the float samples ffmpeg
            # decoded rather than on quantised 16-bit output.
            command += ["-af", ",".join(filters)]
        command += [
            "-acodec", "pcm_s16le",
            "-ar", str(pcm.SAMPLE_RATE),
            "-ac", str(pcm.CHANNELS),
            "-f", "s16le",
            "-",
        ]
        return command

    def _supervise(self) -> None:
        """Keep ffmpeg alive: the camera drops RTSP sessions now and then."""
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self._run_once()
            except Exception as exc:
                _LOGGER.warning("microphone pipeline failed: %s", exc)
            if self._stop.is_set():
                break
            uptime = time.monotonic() - started
            _LOGGER.info("microphone stream ended after %.1fs, restarting", uptime)
            self._stop.wait(RESTART_DELAY)

    def _run_once(self) -> None:
        # The URL carries credentials, so log the sanitised form instead.
        _LOGGER.info("opening %s", self.cfg.rtsp_url(self.stream, credentials=False))
        process = subprocess.Popen(
            self._command(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self._process = process

        errors = threading.Thread(target=self._drain_stderr, args=(process,),
                                  name="mic-stderr", daemon=True)
        errors.start()

        try:
            while not self._stop.is_set():
                assert process.stdout is not None
                chunk = process.stdout.read(READ_CHUNK)
                if not chunk:
                    break
                self.buffer.write(chunk)
                self.bytes_read += len(chunk)
                if not self._first_audio.is_set():
                    self._first_audio.set()
                    _LOGGER.info("microphone audio flowing")
        finally:
            self._kill()
            errors.join(timeout=2.0)

    # The camera stamps consecutive AAC frames with the same time now and
    # then. Raw PCM carries no timestamps for that to matter to.
    HARMLESS = ("non monotonically increasing dts",)

    def _drain_stderr(self, process: subprocess.Popen) -> None:
        assert process.stderr is not None
        for raw in process.stderr:
            line = raw.decode(errors="replace").strip()
            if not line:
                continue
            if any(noise in line for noise in self.HARMLESS):
                _LOGGER.debug("ffmpeg: %s", line)
            else:
                _LOGGER.warning("ffmpeg: %s", line)

    def _kill(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        try:
            process.terminate()
            process.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            process.kill()
        except Exception:
            pass
