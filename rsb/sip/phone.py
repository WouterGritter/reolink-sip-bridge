# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""SIP endpoint built on PJSIP: registers, answers calls, places calls.

Nothing above this module imports pjsua2; the rest of the bridge sees only
`SipPhone` and `CallSession`, whose audio is plain bus-format PCM.

Three threading rules, all easy to get wrong:

* PJSIP invokes callbacks on its own threads, and any of *our* threads calling
  into pjsua2 must be registered first -- see `_register_thread`.
* media objects must be destroyed while the endpoint is still alive, or the C++
  destructor aborts the process on shutdown.
* a `pj.Call` and our media port must never be left to the garbage collector,
  nor destroyed right after a call ends -- see `_destroy_old_calls`.
"""
from __future__ import annotations

import gc
import logging
import threading
import time
from typing import Callable, Optional

import pjsua2 as pj

from ..audio import pcm
from ..audio.buffer import FrameBuffer
from ..config import SipConfig

_LOGGER = logging.getLogger(__name__)

# Everything else is disabled, so the SDP stays small and the PBX cannot pick
# something we would have to transcode.
WANTED_CODECS = ("PCMU/8000", "PCMA/8000")

# Receive jitter buffer. This is all one LAN; the defaults are sized for the
# open internet and only buy delay.
JITTER_INIT_MS = 40
JITTER_MIN_MS = 20
JITTER_MAX_PREFETCH_MS = 80
JITTER_MAX_MS = 200

# A finished pj.Call is only destroyed once it has been disconnected this long,
# so PJSIP is done tearing it down -- see SipPhone._destroy_old_calls.
CALL_DESTROY_AFTER = 5.0


class SipError(RuntimeError):
    pass


class CallSession:
    """One call. Audio in and out is bus-format PCM (16-bit LE, 8 kHz, mono)."""

    def __init__(self, phone: "SipPhone", inbound: bool, peer: str = "") -> None:
        self._phone = phone
        self.inbound = inbound
        self.peer = peer
        self.started_at = time.monotonic()

        self.from_caller = FrameBuffer(name="from-caller")
        self.to_caller = FrameBuffer(name="to-caller")
        # Bridged calls bypass those buffers entirely -- see bridge().
        self._source: Optional[Callable[[int], bytes]] = None
        self._sink: Optional[Callable[[bytes], None]] = None

        self._call: Optional[pj.Call] = None
        self._port: Optional[_BridgePort] = None
        self._call_audio: Optional[pj.AudioMedia] = None
        self._media_ready = threading.Event()  # a media session is wired up
        self._confirmed = threading.Event()    # far end actually answered
        self._connected = threading.Event()    # both of the above
        self._finished = threading.Event()     # call is over
        self._closed = False
        self._close_lock = threading.Lock()
        self._on_close: Optional[Callable[[], None]] = None
        self.prepared: object = None    # whatever on_ringing built

    # -- state --------------------------------------------------------------
    @property
    def active(self) -> bool:
        return self._connected.is_set() and not self._finished.is_set()

    @property
    def ended(self) -> bool:
        return self._finished.is_set()

    @property
    def duration(self) -> float:
        return time.monotonic() - self.started_at

    def wait_answered(self, timeout: float) -> bool:
        """Block until the far end answered *and* media is flowing.

        Both halves matter: a PBX sends ringback as early media, so audio can
        flow while the callee's phone is still ringing.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._connected.is_set():
                return True
            if self._finished.is_set():
                return False
            time.sleep(0.05)
        return False

    def wait_finished(self, timeout: Optional[float] = None) -> bool:
        return self._finished.wait(timeout)

    # -- audio --------------------------------------------------------------
    def read(self, frames: int = 1) -> bytes:
        """Audio from the caller: exactly `frames` x 20 ms, silence-padded."""
        return self.from_caller.read(pcm.FRAME_BYTES * frames)

    def read_available(self) -> bytes:
        """Whatever the caller has sent since last time, unpadded."""
        return self.from_caller.read_available()

    def write(self, data: bytes) -> None:
        """Send audio to the caller."""
        self.to_caller.write(data)

    def bridge(self, source: Optional[Callable[[int], bytes]],
               sink: Optional[Callable[[bytes], None]]) -> None:
        """Pull audio straight from `source` and hand received audio to `sink`.

        This is the low-latency path, and it makes PJSIP's media thread the
        only clock on the SIP side. Left unbridged, a session parks audio in
        its own buffers and something else has to shuttle frames out of them on
        a second clock; the buffer in between absorbs the drift and, since a
        reader taking 20 ms every 20 ms can never catch up, keeps it forever.

        Pass (None, None) to unbridge.
        """
        self._source = source
        self._sink = sink

    def _pull(self, size: int) -> bytes:
        source = self._source
        return source(size) if source is not None else self.to_caller.read(size)

    def _push(self, data: bytes) -> None:
        sink = self._sink
        if sink is not None:
            sink(data)
        else:
            self.from_caller.write(data)

    # -- control ------------------------------------------------------------
    def answer(self) -> None:
        if self._call is None:
            raise SipError("no call to answer")
        self._phone._register_thread()
        param = pj.CallOpParam()
        param.statusCode = 200
        self._call.answer(param)
        self.started_at = time.monotonic()
        _LOGGER.info("answered call from %s", self.peer or "unknown")

    def hangup(self) -> None:
        """End the call and release the phone's single-call slot. Idempotent."""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        try:
            if self._call is not None and not self._finished.is_set():
                self._phone._register_thread()
                param = pj.CallOpParam()
                param.statusCode = 603          # Decline / terminate
                self._call.hangup(param)
        except pj.Error as exc:
            _LOGGER.debug("hangup: %s", exc.info())
        except Exception as exc:
            _LOGGER.debug("hangup: %s", exc)
        finally:
            self._finished.set()
            self._teardown_media()
            if self._on_close is not None:
                self._on_close()

    # -- internals, called from PJSIP threads -------------------------------
    def _attach_media(self, audio: pj.AudioMedia) -> None:
        """Wire the call's audio to our port, replacing any previous wiring.

        Runs on every media state change, not just the first: a call that
        starts with early media gets a *new* media session when it is answered,
        and staying bound to the old one leaves audio arriving at PJSIP but
        never reaching us.
        """
        if self._closed:                # torn down already; nothing to wire
            return
        if self._port is None:
            fmt = pj.MediaFormatAudio()
            fmt.type = pj.PJMEDIA_TYPE_AUDIO
            fmt.clockRate = pcm.SAMPLE_RATE
            fmt.channelCount = pcm.CHANNELS
            fmt.bitsPerSample = pcm.BITS_PER_SAMPLE
            fmt.frameTimeUsec = pcm.FRAME_MS * 1000
            port = _BridgePort(self)
            port.createPort(f"rsb-call-{id(self) & 0xFFFF}", fmt)
            self._port = port
        else:
            self._disconnect_audio()

        audio.startTransmit(self._port)         # caller -> us
        self._port.startTransmit(audio)         # us -> caller
        self._call_audio = audio
        self._media_ready.set()
        _LOGGER.debug("media wired for %s", self.peer or "unknown")
        self._check_connected()

    def _disconnect_audio(self) -> None:
        """Unhook the current media session, keeping the port and its buffers."""
        audio, self._call_audio = self._call_audio, None
        if audio is None or self._port is None:
            return
        try:
            audio.stopTransmit(self._port)
            self._port.stopTransmit(audio)
        except Exception as exc:
            _LOGGER.debug("stopTransmit: %s", exc)

    def _detach_media(self) -> None:
        """Media went inactive (hold, or renegotiation in progress)."""
        self._disconnect_audio()
        self._media_ready.clear()
        self._connected.clear()

    def _on_confirmed(self) -> None:
        self._confirmed.set()
        self.started_at = time.monotonic()
        self._check_connected()

    def _check_connected(self) -> None:
        if self._media_ready.is_set() and self._confirmed.is_set():
            if not self._connected.is_set():
                self._connected.set()
                _LOGGER.info("audio path up with %s", self.peer or "unknown")

    def _teardown_media(self) -> None:
        """Unhook our port, but keep it: SipPhone._destroy_old_calls frees it.

        PJSIP applies conference changes asynchronously, on a later tick of
        the media clock, and says not to assume a port stops getting frames
        when stopTransmit or its removal returns. Destroying it here let a
        tick already under way call into freed memory and corrupt the heap.
        """
        self.bridge(None, None)
        self._disconnect_audio()

    def _on_disconnected(self) -> None:
        self._connected.clear()
        self._media_ready.clear()
        self._finished.set()


class _BridgePort(pj.AudioMediaPort):
    """Moves frames between PJSIP's conference bridge and a session."""

    def __init__(self, session: CallSession) -> None:
        super().__init__()
        self._session = session

    def onFrameRequested(self, frame) -> None:
        frame.type = pj.PJMEDIA_FRAME_TYPE_AUDIO
        frame.buf = pj.ByteVector(self._session._pull(pcm.FRAME_BYTES))

    def onFrameReceived(self, frame) -> None:
        self._session._push(bytes(frame.buf))


class _Call(pj.Call):
    def __init__(self, account: pj.Account, session: CallSession,
                 call_id: int = pj.PJSUA_INVALID_ID) -> None:
        super().__init__(account, call_id)
        self._session = session
        session._call = self
        self.disconnected_at: Optional[float] = None
        session._phone._calls[id(self)] = self      # see _destroy_old_calls

    def onCallState(self, prm) -> None:
        try:
            info = self.getInfo()
        except pj.Error:
            return
        _LOGGER.debug("call state: %s", info.stateText)
        if info.state == pj.PJSIP_INV_STATE_CONFIRMED:
            _LOGGER.info("%s answered", self._session.peer or "call")
            self._session._on_confirmed()
        elif info.state == pj.PJSIP_INV_STATE_DISCONNECTED:
            _LOGGER.info("call with %s disconnected (%s %s)",
                         self._session.peer, info.lastStatusCode,
                         info.lastReason)
            self.disconnected_at = time.monotonic()
            self._session._on_disconnected()
            self._session.hangup()

    def onCallMediaState(self, prm) -> None:
        info = self.getInfo()
        for index, media in enumerate(info.media):
            if (media.type == pj.PJMEDIA_TYPE_AUDIO
                    and media.status == pj.PJSUA_CALL_MEDIA_ACTIVE):
                self._session._attach_media(self.getAudioMedia(index))
                return
        # No active audio: on hold, or between renegotiations.
        self._session._detach_media()


class _Account(pj.Account):
    def __init__(self, phone: "SipPhone") -> None:
        super().__init__()
        self._phone = phone
        self.registered = threading.Event()
        self.register_failed: Optional[str] = None

    def onRegState(self, prm) -> None:
        info = self.getInfo()
        if info.regIsActive and prm.code // 100 == 2:
            self.register_failed = None
            self.registered.set()
            _LOGGER.info("registered (%s %s)", prm.code, prm.reason)
        else:
            self.registered.clear()
            if prm.code // 100 != 2:
                self.register_failed = f"{prm.code} {prm.reason}"
                _LOGGER.warning("registration failed: %s", self.register_failed)
            else:
                _LOGGER.info("deregistered (%s %s)", prm.code, prm.reason)

    def onIncomingCall(self, prm) -> None:
        self._phone._handle_incoming(self, prm.callId)


class SipPhone:
    """Registers as one extension and hands calls to a handler."""

    def __init__(
        self,
        cfg: SipConfig,
        on_call: Optional[Callable[[CallSession], None]] = None,
        auto_answer: bool = True,
        on_ringing: Optional[Callable[[], object]] = None,
    ) -> None:
        self.cfg = cfg
        self.on_call = on_call
        self.on_ringing = on_ringing
        self.auto_answer = auto_answer
        self._endpoint: Optional[pj.Endpoint] = None
        self._account: Optional[_Account] = None
        self._busy = threading.Lock()
        self._started = False
        # Every pj.Call we made that is not destroyed yet. The strong
        # reference keeps them away from the garbage collector.
        self._calls: dict[int, _Call] = {}

    # -- lifecycle ----------------------------------------------------------
    def start(self, timeout: float = 15.0, log_level: int = 1) -> None:
        endpoint = pj.Endpoint()
        endpoint.libCreate()

        config = pj.EpConfig()
        config.logConfig.level = log_level
        config.logConfig.consoleLevel = log_level
        config.uaConfig.userAgent = "reolink-sip-bridge"
        # Run the whole media stack at 8 kHz: G.711 is the only codec in play,
        # so this avoids resampling every frame.
        config.medConfig.clockRate = pcm.SAMPLE_RATE
        config.medConfig.channelCount = pcm.CHANNELS
        config.medConfig.audioFramePtime = pcm.FRAME_MS
        # No echo canceller: it costs a delay line, and the camera already
        # mutes its microphone while its speaker plays.
        config.medConfig.ecTailLen = 0
        # PJSIP leaves silence suppression on. Below an adaptive threshold of
        # its own it stops sending RTP at all, which clips the start of a word
        # and can swallow a visitor who talks quietly -- a third gate on top of
        # the two the bridge already applies, and the only one we cannot see.
        # The bandwidth it saves is meaningless for one G.711 call on a LAN.
        config.medConfig.noVad = not self.cfg.vad
        config.medConfig.jbInit = JITTER_INIT_MS
        config.medConfig.jbMinPre = JITTER_MIN_MS
        config.medConfig.jbMaxPre = JITTER_MAX_PREFETCH_MS
        config.medConfig.jbMax = JITTER_MAX_MS
        endpoint.libInit(config)

        transport = pj.TransportConfig()
        transport.port = self.cfg.bind_port
        if self.cfg.bind_ip and self.cfg.bind_ip != "0.0.0.0":
            transport.boundAddress = self.cfg.bind_ip
        endpoint.transportCreate(pj.PJSIP_TRANSPORT_UDP, transport)

        # No sound card on a headless host or in the container; audio goes
        # through our own ports.
        endpoint.audDevManager().setNullDev()
        endpoint.libStart()
        self._endpoint = endpoint
        self._started = True
        self._restrict_codecs(endpoint)
        _LOGGER.info("pjsip %s started on %s:%s",
                     endpoint.libVersion().full,
                     self.cfg.bind_ip or "0.0.0.0", self.cfg.bind_port)
        if self.cfg.vad:
            _LOGGER.info("SIP_VAD is on: PJSIP will stop sending RTP below its "
                         "own silence threshold, so quiet audio to the caller "
                         "may be suppressed between words")

        account = _Account(self)
        account.create(self._account_config())
        self._account = account

        _LOGGER.info("registering %s@%s:%s",
                     self.cfg.username, self.cfg.server, self.cfg.port)
        if not account.registered.wait(timeout):
            reason = account.register_failed or f"no response within {timeout:.0f}s"
            self.stop()
            raise SipError(f"registration failed: {reason}")
        _LOGGER.info("registered as extension %s", self.cfg.username)

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        try:
            # Now, while the endpoint lives, not at interpreter exit after
            # libDestroy(), which aborts.
            self._destroy_old_calls(everything=True)
            if self._account is not None:
                self._account.shutdown()
                self._account = None
                gc.collect()
            if self._endpoint is not None:
                self._endpoint.libDestroy()
        except Exception as exc:
            _LOGGER.debug("shutdown: %s", exc)
        finally:
            self._endpoint = None
            _LOGGER.info("sip endpoint stopped")

    @property
    def registered(self) -> bool:
        try:
            return self._account is not None and self._account.getInfo().regIsActive
        except Exception:
            return False

    # -- calls --------------------------------------------------------------
    def place_call(self, number: str, timeout: float = 45.0) -> Optional[CallSession]:
        """Dial `number`; return the answered session, else None.

        One call at a time: a doorbell that dials while already talking would
        cross the two audio paths. The session owns the slot until hangup().
        """
        if self._account is None:
            raise SipError("not started")
        if not self._busy.acquire(blocking=False):
            _LOGGER.warning("already on a call, not dialling %s", number)
            return None

        self._register_thread()
        self._destroy_old_calls()
        session = CallSession(self, inbound=False, peer=number)
        session._on_close = self._release
        try:
            call = _Call(self._account, session)
            param = pj.CallOpParam(True)
            _LOGGER.info("calling %s", number)
            call.makeCall(self.target_uri(number), param)
        except Exception:
            self._release()
            raise

        if session.wait_answered(timeout):
            return session
        _LOGGER.info("%s did not answer within %.0fs", number, timeout)
        session.hangup()        # sends CANCEL if still ringing, frees the slot
        return None

    def _handle_incoming(self, account: _Account, call_id: int) -> None:
        session = CallSession(self, inbound=True)
        call = _Call(account, session, call_id)
        try:
            info = call.getInfo()
            session.peer = info.remoteUri
        except pj.Error:
            pass

        if not self._busy.acquire(blocking=False):
            _LOGGER.warning("busy, rejecting call from %s", session.peer)
            param = pj.CallOpParam()
            param.statusCode = 486              # Busy Here
            call.hangup(param)
            return
        session._on_close = self._release

        if not self.auto_answer:
            _LOGGER.info("AUTO_ANSWER off, declining call from %s", session.peer)
            session.hangup()
            return

        ringing = pj.CallOpParam()
        ringing.statusCode = 180
        try:
            call.answer(ringing)
        except pj.Error as exc:
            _LOGGER.debug("180 Ringing: %s", exc.info())

        if self.on_call is None:
            session.answer()
            return
        # The handler owns the call for its duration, including when to pick
        # up. Off the PJSIP callback thread, so the stack stays responsive.
        thread = threading.Thread(
            target=self._run_handler, args=(session,),
            name=f"call-{call_id}", daemon=True)
        thread.start()

    def _run_handler(self, session: CallSession) -> None:
        self._register_thread()
        self._destroy_old_calls()
        try:
            if self.on_ringing is not None:
                # Whatever this costs is spent on time the caller expects to
                # wait anyway.
                try:
                    session.prepared = self.on_ringing()
                except Exception:
                    _LOGGER.exception("failed to prepare for %s", session.peer)
            session.answer()
            if not session.wait_answered(10.0):
                _LOGGER.warning("media never became active for %s", session.peer)
                return
            assert self.on_call is not None
            self.on_call(session)
        except Exception:
            _LOGGER.exception("error while handling call from %s", session.peer)
        finally:
            session.hangup()
            _LOGGER.info("call with %s finished after %.1fs",
                         session.peer, session.duration)

    def target_uri(self, number: str) -> str:
        """Where to send an INVITE for `number`.

        The port is not optional: a URI without one means 5060, and if the PBX
        runs chan_sip on 5160 the INVITE disappears with no error anywhere.
        """
        return f"sip:{number}@{self.cfg.server}:{self.cfg.port}"

    # -- internals ----------------------------------------------------------
    def _destroy_old_calls(self, everything: bool = False) -> None:
        """Destroy finished pj.Calls, from a call thread PJSIP knows.

        ~Call hangs up whatever call holds its id at that moment, and pjsua
        hands ids out again round-robin. Left to the garbage collector (a
        session and its call refer to each other), a finished call gets
        destroyed whenever and wherever the collector next runs: on a doorbell
        thread while a new call rings on the reused id, pjlib aborts the
        process ("Calling pjlib from unknown/external thread"); on a PJSIP
        thread it silently hangs up the new call.

        So they are kept, and destroyed here when the next call starts: on a
        registered thread, long after PJSIP finished with them, and only if
        their id is free. The session's media port goes with its call, for
        the reason in CallSession._teardown_media.
        """
        now = time.monotonic()
        for key in list(self._calls):
            call = self._calls[key]
            if not everything:
                if (call.disconnected_at is None
                        or now - call.disconnected_at < CALL_DESTROY_AFTER):
                    continue
                try:
                    if call.isActive():     # its id is some other call's now
                        continue
                except pj.Error:
                    continue
            del self._calls[key]
            session = call._session
            if session._call is call:
                session._call = None
            session._port = None    # ~AudioMediaPort runs now, on this thread
            del call, session       # the last references: ~Call runs now too

    def _release(self) -> None:
        if self._busy.locked():
            try:
                self._busy.release()
            except RuntimeError:
                pass

    def _register_thread(self) -> None:
        """PJSIP refuses calls from threads it does not know about."""
        endpoint = self._endpoint
        if endpoint is None:
            return
        try:
            if not endpoint.libIsThreadRegistered():
                endpoint.libRegisterThread(threading.current_thread().name)
        except Exception as exc:
            _LOGGER.debug("thread registration: %s", exc)

    def _account_config(self) -> pj.AccountConfig:
        cfg = pj.AccountConfig()
        cfg.idUri = f"sip:{self.cfg.username}@{self.cfg.server}"
        cfg.regConfig.registrarUri = f"sip:{self.cfg.server}:{self.cfg.port}"
        cfg.sipConfig.authCreds.append(
            pj.AuthCredInfo("digest", "*", self.cfg.username, 0, self.cfg.password)
        )
        # Loose-route via the PBX on its real port, or requests follow a
        # Contact header the PBX may have rewritten to its external address.
        cfg.sipConfig.proxies.append(f"sip:{self.cfg.server}:{self.cfg.port};lr")
        cfg.mediaConfig.transportConfig.port = self.cfg.rtp_port_low
        cfg.mediaConfig.transportConfig.portRange = max(
            0, self.cfg.rtp_port_high - self.cfg.rtp_port_low)
        return cfg

    def _restrict_codecs(self, endpoint: pj.Endpoint) -> None:
        for codec in endpoint.codecEnum2():
            wanted = any(codec.codecId.startswith(name) for name in WANTED_CODECS)
            endpoint.codecSetPriority(codec.codecId, 255 if wanted else 0)
        enabled = [c.codecId for c in endpoint.codecEnum2() if c.priority > 0]
        _LOGGER.info("codecs enabled: %s", ", ".join(enabled))
