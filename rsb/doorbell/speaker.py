# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""The doorbell's speaker, over the ONVIF backchannel.

The camera offers a `sendonly` audio track alongside its RTSP stream, PCMU/8000
on payload type 0. We SETUP it with the ONVIF backchannel Require header, PLAY,
and push RTP packets *up* the same TCP connection, interleaved.

No transcoding is needed: the SIP leg gives us linear PCM, which becomes mu-law
in one table lookup, and mu-law/8 kHz is what the camera asks for.

Draining is needed. The camera holds about two seconds of audio before it plays
anything and then plays out on its own clock, so at 50 packets a second those
two seconds are the caller-to-door delay for the whole call. Stopping the
stream drains the cushion but starves the camera, and a starved camera plays
nothing again until the stream is rebuilt.

So the stream is never cut. While nobody is talking we send slightly fewer
packets than real time -- one skipped in two -- and the cushion shrinks with
the stream unbroken. Only silence is thinned; thinning speech would chop words.
The budget is fixed rather than draining until it breaks, because how much is
left inside the camera is not observable and the failure mode is unrecoverable.

Measure any of this with tools/latency.py speaker.
"""
from __future__ import annotations

import logging
import random
import threading
import time
from typing import Optional

from ..audio import g711, pcm
from ..audio.buffer import OVER_FLOOR, QUIET_PEAK, FrameBuffer
from ..config import DoorbellConfig
from .rtsp import MediaDescription, RtspClient, RtspError

_LOGGER = logging.getLogger(__name__)

KEEPALIVE_SECONDS = 20.0
CUSHION_MS = 2000       # what the camera holds before it plays anything
# Real time for this long after the stream opens: the cushion has to exist
# before it can be drained.
PRIME_SECONDS = 2.5
# Floor on the wait after speech before thinning. The real wait is whatever the
# camera still holds of that speech, since the packets we drop are the ones
# that would have pushed it out.
QUIET_AFTER = 0.3
# Fraction of packets skipped while draining. Higher drains faster but runs the
# camera closer to starvation.
DRAIN_RATIO = 0.5


class SpeakerError(RuntimeError):
    pass


class RtpPacketizer:
    """Builds RTP packets for one outgoing stream."""

    def __init__(self, payload_type: int, clock_rate: int = pcm.SAMPLE_RATE):
        self.payload_type = payload_type
        self.clock_rate = clock_rate
        self.sequence = random.randint(0, 0xFFFF)
        self.timestamp = random.randint(0, 0xFFFFFFFF)
        self.ssrc = random.randint(0, 0xFFFFFFFF)

    def skip(self, samples: int) -> None:
        """Let time pass without sending anything.

        The timestamp advances across the gap while the sequence number does
        not, which marks the gap as silence rather than a late packet.
        """
        self.timestamp = (self.timestamp + samples) & 0xFFFFFFFF

    def packet(self, payload: bytes, samples: int, marker: bool = False) -> bytes:
        header = bytes([
            0x80,                                          # version 2
            (0x80 if marker else 0) | (self.payload_type & 0x7F),
        ])
        header += self.sequence.to_bytes(2, "big")
        header += self.timestamp.to_bytes(4, "big")
        header += self.ssrc.to_bytes(4, "big")
        self.sequence = (self.sequence + 1) & 0xFFFF
        self.timestamp = (self.timestamp + samples) & 0xFFFFFFFF
        return header + payload


class DoorbellSpeaker:
    """Streams bus-format PCM to the doorbell's speaker."""

    def __init__(
        self,
        cfg: DoorbellConfig,
        stream: Optional[str] = None,
        buffer_ms: int = 200,
        target_ms: int = 60,
        interleaved_channel: int = 0,
        drain_ms: int = 1600,
        quiet_peak: int = QUIET_PEAK,
        over_floor: float = OVER_FLOOR,
    ) -> None:
        self.cfg = cfg
        self.stream = stream or cfg.stream
        self.channel = interleaved_channel
        self.buffer = FrameBuffer(max_ms=buffer_ms, target_ms=target_ms,
                                  name="doorbell-speaker",
                                  quiet_peak=quiet_peak, over_floor=over_floor)
        self.codec = ""
        self._client: Optional[RtspClient] = None
        self._packetizer: Optional[RtpPacketizer] = None
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._talking = False
        self.drain_ms = drain_ms
        self._drained_ms = 0.0
        self._skip_credit = 0.0
        self._drained = threading.Event()
        self.started_at = 0.0
        self._paused = False
        self.frames_sent = 0
        self.frames_skipped = 0

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        client = RtspClient(
            self.cfg.rtsp_url(self.stream, credentials=False),
            self.cfg.username, self.cfg.password,
        )
        client.connect()
        self._client = client

        response, medias = client.describe(backchannel=True)
        if response.status != 200:
            raise SpeakerError(
                f"DESCRIBE failed: {response.status} {response.reason}")
        media = self._pick_backchannel(medias)

        payload_type = int(media.payload_types[0]) if media.payload_types else 0
        self.codec = media.codec(str(payload_type))
        if not self.codec.upper().startswith("PCMU"):
            raise SpeakerError(
                f"backchannel offers {self.codec}, but only PCMU/8000 is "
                f"supported here")

        control = client.resolve(media.control)
        setup = client.setup_backchannel(control, self.channel)
        if setup.status != 200:
            raise SpeakerError(f"SETUP failed: {setup.status} {setup.reason}")
        self.channel = self._interleaved_channel(setup.header("transport"))

        play = client.play(backchannel=True)
        if play.status != 200:
            raise SpeakerError(f"PLAY failed: {play.status} {play.reason}")

        self._packetizer = RtpPacketizer(payload_type)
        self.started_at = time.monotonic()
        self._stop.clear()
        if self.drain_ms <= 0:
            self._drained.set()
        for target, name in ((self._send_loop, "speaker-send"),
                             (self._drain_loop, "speaker-drain")):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self._threads.append(thread)
        _LOGGER.info("speaker %s up: %s on interleaved channel %s, "
                     "reclaiming %sms of the camera's cushion",
                     id(self) & 0xFFFF, self.codec, self.channel, self.drain_ms)

    def stop(self) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=3.0)
        self._threads.clear()
        if self._client is not None:
            try:
                self._client.close()
            except Exception as exc:
                _LOGGER.debug("closing speaker session: %s", exc)
            self._client = None

    def __enter__(self) -> "DoorbellSpeaker":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    @property
    def running(self) -> bool:
        return bool(self._threads) and not self._stop.is_set()

    # -- audio --------------------------------------------------------------
    def write(self, data: bytes) -> None:
        """Queue bus-format PCM (16-bit LE, 8 kHz mono) for the speaker."""
        self.buffer.write(data)

    def clear(self) -> None:
        self.buffer.clear()

    def pause(self, paused: bool = True) -> None:
        """Stop feeding the camera. Measurement only: this starves it."""
        self._paused = paused

    def wait_until_drained(self, timeout: float) -> bool:
        """Block until the camera's cushion has been reclaimed.

        The drain needs several seconds of silence, which a conversation will
        not provide -- so wait before connecting a call, not during one.
        """
        return self._drained.wait(timeout)

    @property
    def uptime(self) -> float:
        return time.monotonic() - self.started_at if self.started_at else 0.0

    @property
    def drained_ms(self) -> float:
        """How much of the camera's cushion we have reclaimed so far."""
        return self._drained_ms

    # -- internals ----------------------------------------------------------
    @staticmethod
    def _pick_backchannel(medias: list[MediaDescription]) -> MediaDescription:
        for media in medias:
            if media.media == "audio" and media.direction == "sendonly":
                return media
        offered = ", ".join(f"{m.media}/{m.direction or 'sendrecv'}"
                            for m in medias) or "nothing"
        raise SpeakerError(
            f"camera offered no sendonly audio track (got: {offered}). "
            f"Two-way audio may need a firmware update.")

    def _interleaved_channel(self, transport: str) -> int:
        """Honour the channel the camera picked, which need not be ours."""
        for part in transport.split(";"):
            if part.strip().startswith("interleaved="):
                try:
                    return int(part.split("=", 1)[1].split("-")[0])
                except ValueError:
                    break
        return self.channel

    def _send_loop(self) -> None:
        """One 20 ms packet per tick, less the packets dropped to claw back the
        camera's cushion."""
        assert self._client is not None and self._packetizer is not None
        next_tick = time.monotonic()
        last_keepalive = time.monotonic()
        primed_at = time.monotonic() + PRIME_SECONDS
        last_speech = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            chunk = self.buffer.read(pcm.FRAME_BYTES)
            if self.buffer.is_speech(chunk):
                last_speech = now

            # Nobody talking and delay still owed: drop this packet. The
            # camera receives a real-time stream with a shorter pause in it, so
            # everything after the pause plays that much sooner.
            quiet_after = max(QUIET_AFTER,
                              (CUSHION_MS - self._drained_ms) / 1000.0)
            skip = False
            if (not self._paused
                    and now > primed_at
                    and now - last_speech > quiet_after
                    and self._drained_ms < self.drain_ms):
                self._skip_credit += DRAIN_RATIO
                if self._skip_credit >= 1.0:
                    self._skip_credit -= 1.0
                    self._drained_ms += pcm.FRAME_MS
                    skip = True
                    if self._drained_ms >= self.drain_ms:
                        self._drained.set()

            if skip or self._paused:
                self._packetizer.skip(pcm.FRAME_SAMPLES)
                self.frames_skipped += 1
                self._talking = False
            else:
                try:
                    # Marker on the first packet after a gap.
                    packet = self._packetizer.packet(
                        g711.pcm16_to_ulaw(chunk), pcm.FRAME_SAMPLES,
                        marker=not self._talking)
                    self._client.send_interleaved(self.channel, packet)
                    self.frames_sent += 1
                    self._talking = True
                except (RtspError, OSError) as exc:
                    if not self._stop.is_set():
                        _LOGGER.warning("speaker stream failed: %s", exc)
                    return

            if now - last_keepalive > KEEPALIVE_SECONDS:
                last_keepalive = now
                try:
                    self._client.keepalive()
                except Exception as exc:
                    _LOGGER.debug("keepalive: %s", exc)

            next_tick += pcm.FRAME_MS / 1000.0
            time.sleep(max(0.0, next_tick - time.monotonic()))

    def _drain_loop(self) -> None:
        """Discard whatever the camera sends back, or the socket buffer fills
        and the connection stalls."""
        assert self._client is not None
        sock = self._client.raw_socket()
        sock.settimeout(1.0)
        while not self._stop.is_set():
            try:
                if not sock.recv(65536):
                    return
            except OSError:
                continue
