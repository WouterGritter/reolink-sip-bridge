# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""Phase 2 test: SIP registration, auto-answer, and outbound calling.

No doorbell involved -- audio is a test tone, so this isolates the SIP leg.

    python tools/sip_test.py register     # register and idle
    python tools/sip_test.py answer       # wait for a call, answer it
    python tools/sip_test.py call 200     # ring an extension

For `answer` and `call`, once the call is up you should hear a beep once a
second, and whatever you say is recorded to received.wav, so we can confirm
audio flows both ways.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rsb import config, log  # noqa: E402
from rsb.audio import pcm  # noqa: E402
from rsb.audio.testsignal import beep_pattern  # noqa: E402
from rsb.audio.wav import write_wav  # noqa: E402
from rsb.sip.phone import CallSession, SipPhone  # noqa: E402

FRAME_SECONDS = pcm.FRAME_MS / 1000.0


def run_media(session: CallSession, seconds: float, record: Path | None) -> None:
    """Send a beep pattern and record what comes back, in real time."""
    pattern = beep_pattern()
    received = bytearray()
    offset = 0
    frames = 0
    peak = 0.0
    deadline = time.monotonic() + seconds
    next_frame = time.monotonic()

    print(f"  connected -- talking for up to {seconds:.0f}s. Say something; "
          f"you should hear a beep every second.")
    while session.active and time.monotonic() < deadline:
        if offset + pcm.FRAME_BYTES > len(pattern):
            offset = 0
        session.write(pattern[offset:offset + pcm.FRAME_BYTES])
        offset += pcm.FRAME_BYTES

        chunk = session.read_available()
        if chunk:
            received += chunk
            peak = max(peak, pcm.rms(chunk))

        frames += 1
        if frames % 50 == 0:                              # once a second
            level = pcm.rms(bytes(received[-16000:])) if received else 0.0
            bar = "#" * int(level * 60)
            print(f"  {frames * FRAME_SECONDS:5.0f}s  in {level:6.4f} "
                  f"|{bar:<30}|", flush=True)

        next_frame += FRAME_SECONDS
        time.sleep(max(0.0, next_frame - time.monotonic()))

    seconds_in = len(received) / 2 / pcm.SAMPLE_RATE
    print(f"\n  call lasted {session.duration:.1f}s, received {seconds_in:.1f}s "
          f"of audio (peak level {peak:.4f})")
    print(f"  {session.from_caller.stats()}")
    print(f"  {session.to_caller.stats()}")
    if not received:
        print("  !! nothing received -- RTP is not arriving")
    elif peak < 0.001:
        print("  !! audio arrived but it is silent")
    if record and received:
        print(f"  wrote {write_wav(record, bytes(received))}")


def cmd_register(cfg: config.Config, args) -> int:
    phone = SipPhone(cfg.sip, auto_answer=False, on_call=None)
    phone.start(log_level=args.log_level)
    print(f"\nregistered as {cfg.sip.username}. Check the PBX's peer list "
          f"(on FreePBX: Reports -> Asterisk Info -> Peers) -- it should show as "
          f"OK/reachable, which also proves we answer qualify OPTIONS. "
          f"Ctrl-C to stop.\n")
    try:
        while True:
            time.sleep(10)
            print(f"  still registered: {phone.registered}", flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        phone.stop()
    return 0


def cmd_answer(cfg: config.Config, args) -> int:
    record = Path(args.record) if args.record else None

    def handle(session: CallSession) -> None:
        print(f"\n*** incoming call from {session.peer} ***")
        run_media(session, args.seconds, record)

    phone = SipPhone(cfg.sip, on_call=handle, auto_answer=True)
    phone.start(log_level=args.log_level)
    print(f"\nregistered as {cfg.sip.username} -- now call this extension. "
          f"Ctrl-C to stop.\n")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        phone.stop()
    return 0


def cmd_call(cfg: config.Config, args) -> int:
    number = args.number or cfg.bridge.ring_target
    if not number:
        print("no number given and RING_TARGET is empty in .env")
        return 2
    record = Path(args.record) if args.record else None
    phone = SipPhone(cfg.sip, auto_answer=False)
    phone.start(log_level=args.log_level)
    try:
        print(f"\ndialling {number} (ringing for up to {args.ring:.0f}s)...")
        session = phone.place_call(number, timeout=args.ring)
        if session is None:
            print("not answered")
            return 1
        print(f"*** {number} answered ***")
        try:
            run_media(session, args.seconds, record)
        finally:
            session.hangup()
    except KeyboardInterrupt:
        pass
    finally:
        phone.stop()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--log-level", type=int, default=1,
                        help="pjsip log verbosity, 0-5 (default 1)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("register", help="register and stay registered")

    answer = sub.add_parser("answer", help="auto-answer an incoming call")
    answer.add_argument("--seconds", type=float, default=60.0)
    answer.add_argument("--record", default="received.wav")

    call = sub.add_parser("call", help="place an outbound call")
    call.add_argument("number", nargs="?", help="defaults to RING_TARGET")
    call.add_argument("--ring", type=float, default=30.0)
    call.add_argument("--seconds", type=float, default=30.0)
    call.add_argument("--record", default="received.wav")

    args = parser.parse_args()
    log.setup()
    cfg = config.load(require_sip=True)

    handlers = {"register": cmd_register, "answer": cmd_answer, "call": cmd_call}
    try:
        return handlers[args.command](cfg, args)
    except KeyboardInterrupt:
        print("\nstopped")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
