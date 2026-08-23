# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""Phase 3 test: the doorbell's microphone.

    python tools/mic_test.py record --seconds 15
        Pull audio straight from the doorbell to doorbell.wav. No SIP involved,
        so this isolates the camera + ffmpeg half.

    python tools/mic_test.py call 200
        Ring an extension and, once answered, stream the doorbell microphone to
        whoever picked up. You should hear your own front door.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rsb import config, log  # noqa: E402
from rsb.audio import pcm  # noqa: E402
from rsb.audio.wav import write_wav  # noqa: E402
from rsb.doorbell.mic import DoorbellMic  # noqa: E402
from rsb.sip.phone import SipPhone  # noqa: E402

FRAME_SECONDS = pcm.FRAME_MS / 1000.0


def meter(seconds: float, level: float, extra: str = "") -> None:
    bar = "#" * int(level * 60)
    print(f"  {seconds:5.0f}s  level {level:6.4f} |{bar:<30}| {extra}", flush=True)


def cmd_record(cfg: config.Config, args) -> int:
    mic = DoorbellMic(cfg.doorbell, cfg.bridge.ffmpeg_path, stream=args.stream)
    mic.start()
    print(f"connecting to the doorbell's {mic.stream} stream...")
    if not mic.wait_for_audio(20.0):
        print("!! no audio within 20s -- check credentials and REOLINK_STREAM")
        mic.stop()
        return 1

    captured = bytearray()
    peak = 0.0
    print(f"recording {args.seconds:.0f}s -- go and talk at the doorbell\n")
    deadline = time.monotonic() + args.seconds
    next_tick = time.monotonic()
    frames = 0
    while time.monotonic() < deadline:
        chunk = mic.read_available()
        if chunk:
            captured += chunk
            peak = max(peak, pcm.rms(chunk))
        frames += 1
        if frames % 50 == 0:
            recent = bytes(captured[-16000:])
            meter(frames * FRAME_SECONDS, pcm.rms(recent) if recent else 0.0)
        next_tick += FRAME_SECONDS
        time.sleep(max(0.0, next_tick - time.monotonic()))
    mic.stop()

    duration = len(captured) / 2 / pcm.SAMPLE_RATE
    print(f"\ncaptured {duration:.1f}s of audio (peak level {peak:.4f})")
    print(f"  {mic.buffer.stats()}")
    if duration < args.seconds * 0.8:
        print(f"  !! expected ~{args.seconds:.0f}s -- the stream is not keeping up")
    if peak < 0.001:
        print("  !! audio is silent -- is the doorbell microphone enabled?")
    if captured:
        path = write_wav(args.output, bytes(captured))
        print(f"  wrote {path}")
    return 0


def cmd_call(cfg: config.Config, args) -> int:
    number = args.number or cfg.bridge.ring_target
    if not number:
        print("no number given and RING_TARGET is empty in .env")
        return 2

    mic = DoorbellMic(cfg.doorbell, cfg.bridge.ffmpeg_path, stream=args.stream)
    mic.start()
    print(f"connecting to the doorbell's {mic.stream} stream...")
    if not mic.wait_for_audio(20.0):
        print("!! no doorbell audio; calling anyway so we can see the SIP side")

    phone = SipPhone(cfg.sip, auto_answer=False)
    phone.start(log_level=args.log_level)
    try:
        print(f"\ndialling {number}...")
        session = phone.place_call(number, timeout=args.ring)
        if session is None:
            print("not answered")
            return 1
        print(f"*** {number} answered -- streaming the doorbell microphone ***\n")

        # Drop anything buffered while the phone was ringing, so the callee
        # hears the doorbell live rather than replaying the last few seconds.
        mic.buffer.clear()

        frames = 0
        recent = bytearray()
        deadline = time.monotonic() + args.seconds
        next_tick = time.monotonic()
        try:
            while session.active and time.monotonic() < deadline:
                chunk = mic.read(frames=1)
                session.write(chunk)
                recent += chunk
                frames += 1
                if frames % 50 == 0:
                    # Level of what we actually sent over the last second.
                    meter(frames * FRAME_SECONDS, pcm.rms(bytes(recent)),
                          f"mic {mic.buffer.buffered_ms:.0f}ms buffered")
                    recent.clear()
                next_tick += FRAME_SECONDS
                time.sleep(max(0.0, next_tick - time.monotonic()))
        finally:
            print(f"\n  call lasted {session.duration:.1f}s")
            print(f"  {mic.buffer.stats()}")
            print(f"  {session.to_caller.stats()}")
            session.hangup()
    except KeyboardInterrupt:
        pass
    finally:
        phone.stop()
        mic.stop()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--log-level", type=int, default=1)
    parser.add_argument("--stream", choices=("main", "sub"), default=None,
                        help="override REOLINK_STREAM")
    sub = parser.add_subparsers(dest="command", required=True)

    record = sub.add_parser("record", help="record the doorbell mic to a WAV")
    record.add_argument("--seconds", type=float, default=15.0)
    record.add_argument("--output", default="doorbell.wav")

    call = sub.add_parser("call", help="stream the doorbell mic to an extension")
    call.add_argument("number", nargs="?", help="defaults to RING_TARGET")
    call.add_argument("--ring", type=float, default=30.0)
    call.add_argument("--seconds", type=float, default=30.0)

    args = parser.parse_args()
    log.setup()
    cfg = config.load(require_doorbell=True,
                      require_sip=(args.command == "call"))

    handlers = {"record": cmd_record, "call": cmd_call}
    try:
        return handlers[args.command](cfg, args)
    except KeyboardInterrupt:
        print("\nstopped")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
