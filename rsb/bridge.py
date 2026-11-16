# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""The bridge itself: doorbell <-> SIP, in both directions.

Two ways a call starts:

* someone dials our extension -> answer once the door is ready, connect them;
* someone presses the button -> dial RING_TARGET immediately, open the camera's
  audio once its chime has finished, and hold whoever answers on a tone until
  both ends are ready.

Once a call is up the doorbell is wired straight into its media callbacks, so
PJSIP's media thread carries frames both ways and nothing here touches audio.
This module starts things, watches them, and stops them.

Echo needs no handling: the camera mutes its own microphone while its speaker
plays, which is half-duplex echo suppression for free.
"""
from __future__ import annotations

import asyncio
import logging
import signal
import threading
import time
from typing import Optional

from .audio.hold import HoldTone
from .config import Config
from .doorbell.events import DoorbellEvents
from .doorbell.mic import DoorbellMic
from .doorbell.speaker import DoorbellSpeaker
from .sip.phone import CallSession, SipPhone

_LOGGER = logging.getLogger(__name__)

Doorbell = tuple[DoorbellMic, DoorbellSpeaker]

DOORBELL_START_TIMEOUT = 20.0
# How long a caller may wait while the camera's cushion drains. Past this we
# connect anyway: some delay beats a doorbell that will not pick up.
DRAIN_TIMEOUT = 9.0


class Bridge:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.phone = SipPhone(
            cfg.sip,
            on_call=self._bridge_call,
            auto_answer=cfg.bridge.auto_answer,
            on_ringing=self._prepare_doorbell,
        )
        self.events: Optional[DoorbellEvents] = None
        self._stop = threading.Event()
        self.calls_handled = 0

    # -- lifecycle ----------------------------------------------------------
    def run(self) -> None:
        """Start everything and block until stopped."""
        self.phone.start()
        self.events = DoorbellEvents(
            self.cfg.doorbell,
            on_press=self._on_button,
            debounce=self.cfg.bridge.ring_debounce,
        )
        _LOGGER.info(
            "bridge up: extension %s answers%s; the button dials %s",
            self.cfg.sip.username,
            "" if self.cfg.bridge.auto_answer else " (auto-answer OFF)",
            self.cfg.bridge.ring_target or "nobody (RING_TARGET unset)",
        )
        for direction in self._pauses_disabled():
            _LOGGER.warning(
                "pause detection is off for %s: no audio will ever be cut "
                "there, but delay can no longer be shed between words and "
                "will sit wherever a burst leaves it", direction)
        try:
            asyncio.run(self._serve())
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    async def _serve(self) -> None:
        # SIGUSR1 presses the button: the whole outbound flow, rings, hold
        # tone and doorbell audio included, without anyone at the door.
        # `docker kill -s USR1 <container>`. Not on Windows, which has no USR1.
        if hasattr(signal, "SIGUSR1"):
            asyncio.get_running_loop().add_signal_handler(
                signal.SIGUSR1, self._simulate_press)
        await self.events.run()

    def _simulate_press(self) -> None:
        _LOGGER.info("SIGUSR1: simulating a button press")
        self._on_button()

    def stop(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        self.phone.stop()
        _LOGGER.info("bridge stopped after %s call(s)", self.calls_handled)

    # -- inbound: somebody called our extension -----------------------------
    def _prepare_doorbell(self) -> Doorbell:
        """Get the doorbell ready while the caller still hears ringback.

        Draining the camera's cushion needs several seconds of silence, which a
        conversation will not provide. Ringing is dead time; spend it here.
        """
        doorbell = self._open_doorbell()
        mic, speaker = doorbell
        mic.wait_for_audio(DOORBELL_START_TIMEOUT)
        if not speaker.wait_until_drained(DRAIN_TIMEOUT):
            _LOGGER.info("answering with %.0fms of the camera's cushion left",
                         speaker.drain_ms - speaker.drained_ms)
        return doorbell

    def _bridge_call(self, session: CallSession) -> None:
        """Runs on its own thread for the life of an answered inbound call."""
        self._connect_doorbell(session, session.prepared)

    # -- outbound: the button was pressed -----------------------------------
    def _on_button(self) -> None:
        """Called from the asyncio loop; must not block it."""
        target = self.cfg.bridge.ring_target
        if not target:
            _LOGGER.warning("button pressed but RING_TARGET is not set")
            return
        _LOGGER.info("button pressed, dialling %s", target)
        threading.Thread(target=self._ring_out, args=(target,),
                         name="button-call", daemon=True).start()

    def _ring_out(self, target: str) -> None:
        """Dial out, and get the doorbell ready alongside rather than first.

        The phone has to ring immediately, because a visitor who pressed a
        button expects something to happen. The camera's audio must *not* open
        immediately, because the camera is playing its own chime: the
        backchannel would cut it off, and audio sent during it is discarded
        rather than played, so the drain would run against a speaker that is
        not listening and reclaim nothing while reporting success.

        So ring now, open the audio once the chime is done, and hold whoever
        answers on a tone if they get there first.
        """
        session: Optional[CallSession] = None
        doorbell: Optional[Doorbell] = None
        ready = threading.Event()

        def warm_up() -> None:
            nonlocal doorbell
            try:
                self._stop.wait(self.cfg.bridge.chime_ms / 1000.0)
                if self._stop.is_set():
                    return
                doorbell = self._open_doorbell()
                doorbell[0].wait_for_audio(DOORBELL_START_TIMEOUT)
                doorbell[1].wait_until_drained(DRAIN_TIMEOUT)
                _LOGGER.info("doorbell ready to talk")
            except Exception:
                _LOGGER.exception("could not get the doorbell ready")
            finally:
                ready.set()

        threading.Thread(target=warm_up, name="doorbell-warmup",
                         daemon=True).start()
        try:
            session = self.phone.place_call(target, self.cfg.bridge.ring_timeout)
            if session is None:
                _LOGGER.info("nobody answered the doorbell")
                return
            self._hold(session, ready)
            if doorbell is None:
                _LOGGER.warning("no doorbell audio to bridge; hanging up")
                return
            self._connect_doorbell(session, doorbell)
            doorbell = None                 # _connect_doorbell owns it now
        except Exception:
            _LOGGER.exception("failed to ring %s", target)
        finally:
            ready.wait(DRAIN_TIMEOUT + 5.0)     # let warm_up finish first
            if doorbell is not None:
                doorbell[1].stop()
                doorbell[0].stop()
            if session is not None:
                session.hangup()

    def _hold(self, session: CallSession, ready: threading.Event) -> None:
        """Play a hold tone at whoever answered until the door can hear them.

        Silence is indistinguishable from a dead line; they would hang up
        before the doorbell ever said hello.
        """
        if ready.is_set():
            return
        _LOGGER.info("holding %s while the doorbell gets ready", session.peer)
        started = time.monotonic()
        tone = HoldTone()
        session.bridge(source=tone.read, sink=lambda _data: None)
        while not ready.is_set() and session.active and not self._stop.is_set():
            time.sleep(0.05)
        session.bridge(None, None)
        _LOGGER.info("held for %.1fs", time.monotonic() - started)

    # -- the actual bridging ------------------------------------------------
    def _pauses_disabled(self) -> list[str]:
        """Directions with no pause detection, for the warning at startup."""
        bridge = self.cfg.bridge
        directions = (
            ("doorbell -> caller",
             bridge.mic_quiet_peak, bridge.mic_quiet_over_floor),
            ("caller -> doorbell",
             bridge.speaker_quiet_peak, bridge.speaker_quiet_over_floor),
        )
        return [name for name, peak, floor in directions if not (peak or floor)]

    def _open_doorbell(self) -> Doorbell:
        bridge = self.cfg.bridge
        target = bridge.audio_target_ms
        mic = DoorbellMic(self.cfg.doorbell, bridge.ffmpeg_path,
                          target_ms=target,
                          quiet_peak=bridge.mic_quiet_peak,
                          over_floor=bridge.mic_quiet_over_floor)
        speaker = DoorbellSpeaker(
            self.cfg.doorbell, target_ms=target,
            drain_ms=bridge.speaker_drain_ms,
            quiet_peak=bridge.speaker_quiet_peak,
            over_floor=bridge.speaker_quiet_over_floor)
        mic.start()
        speaker.start()
        return mic, speaker

    def _connect_doorbell(self, session: CallSession,
                          doorbell: Optional[Doorbell] = None) -> None:
        self.calls_handled += 1
        mic, speaker = doorbell if doorbell else self._open_doorbell()
        try:
            if not mic.wait_for_audio(DOORBELL_START_TIMEOUT):
                _LOGGER.warning("no doorbell audio; the caller will hear silence")
            # Open on live audio, not on whatever accumulated while the
            # doorbell was connecting.
            mic.buffer.clear()
            speaker.clear()
            _LOGGER.info("doorbell ready after %.1fs: %.0f of %sms cushion "
                         "reclaimed", speaker.uptime, speaker.drained_ms,
                         speaker.drain_ms)
            # From here PJSIP's media thread does all the work, asking the
            # microphone buffer for a frame every 20 ms and dropping the
            # caller's frames straight into the speaker.
            session.bridge(source=mic.buffer.read, sink=speaker.write)
            self._watch(session, mic, speaker)
        except Exception:
            _LOGGER.exception("doorbell audio failed for call with %s",
                              session.peer)
        finally:
            session.bridge(None, None)
            speaker.stop()
            mic.stop()

    def _watch(self, session: CallSession, mic: DoorbellMic,
               speaker: DoorbellSpeaker) -> None:
        """Wait out the call, keeping an eye on how much delay is building."""
        limit = self.cfg.bridge.max_call_seconds
        started = time.monotonic()
        deadline = started + limit if limit else float("inf")
        _LOGGER.info("audio bridged with %s", session.peer)
        ticks = 0

        while session.active and not self._stop.is_set():
            if time.monotonic() > deadline:
                _LOGGER.info("call hit the %ss limit, hanging up", limit)
                break
            ticks += 1
            if ticks % 25 == 0:                     # every 5s
                _LOGGER.debug(
                    "delay: door->caller %.0fms, caller->door %.0fms "
                    "(%.0f/%sms of the camera's cushion reclaimed)",
                    mic.buffer.buffered_ms, speaker.buffer.buffered_ms,
                    speaker.drained_ms, speaker.drain_ms)
            time.sleep(0.2)

        _LOGGER.info("call with %s ended after %.1fs", session.peer,
                     time.monotonic() - started)
        _LOGGER.info("  %s", mic.buffer.stats())
        _LOGGER.info("  %s", speaker.buffer.stats())
