# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""Phase 4 test: the doorbell's speaker, via the ONVIF backchannel.

    python tools/speaker_test.py tone --seconds 5
        Play a tone out of the doorbell. No SIP involved.

    python tools/speaker_test.py wav taps.wav
        Play a WAV file out of the doorbell.

    python tools/speaker_test.py call
        Ring an extension and send whatever the answerer says to the doorbell
        speaker -- the caller-to-door half of the bridge, on its own.
"""
from __future__ import annotations

import argparse
import sys
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rsb import config, log  # noqa: E402
from rsb.audio import pcm  # noqa: E402
from rsb.doorbell.speaker import DoorbellSpeaker  # noqa: E402
from rsb.sip.phone import SipPhone  # noqa: E402

FRAME_SECONDS = pcm.FRAME_MS / 1000.0


def stream_pcm(speaker: DoorbellSpeaker, data: bytes, label: str) -> None:
    """Feed `data` to the speaker in real time."""
    print(f"  playing {len(data) / 2 / pcm.SAMPLE_RATE:.1f}s of {label}")
    offset = 0
    next_tick = time.monotonic()
    while offset < len(data):
        speaker.write(data[offset:offset + pcm.FRAME_BYTES])
        offset += pcm.FRAME_BYTES
        next_tick += FRAME_SECONDS
        time.sleep(max(0.0, next_tick - time.monotonic()))
    # Let the send loop drain what is still queued.
    while speaker.buffer.buffered_ms > 20:
        time.sleep(0.05)


def cmd_tone(cfg: config.Config, args) -> int:
    with DoorbellSpeaker(cfg.doorbell) as speaker:
        print(f"backchannel up ({speaker.codec}) -- listen at the doorbell")
        tone = pcm.tone(args.frequency, int(args.seconds * 1000), amplitude=0.5)
        stream_pcm(speaker, tone, f"a {args.frequency} Hz tone")
        print(f"  sent {speaker.frames_sent} packets")
    return 0


def cmd_wav(cfg: config.Config, args) -> int:
    with wave.open(args.path, "rb") as handle:
        if handle.getframerate() != pcm.SAMPLE_RATE or handle.getnchannels() != 1:
            print(f"!! {args.path} is {handle.getframerate()} Hz "
                  f"{handle.getnchannels()}ch; needs 8000 Hz mono")
            return 2
        data = handle.readframes(handle.getnframes())
    with DoorbellSpeaker(cfg.doorbell) as speaker:
        print(f"backchannel up ({speaker.codec})")
        stream_pcm(speaker, data, args.path)
        print(f"  sent {speaker.frames_sent} packets")
    return 0


def cmd_call(cfg: config.Config, args) -> int:
    number = args.number or cfg.bridge.ring_target
    if not number:
        print("no number given and RING_TARGET is empty in .env")
        return 2

    speaker = DoorbellSpeaker(cfg.doorbell)
    speaker.start()
    print(f"backchannel up ({speaker.codec})")

    phone = SipPhone(cfg.sip, auto_answer=False)
    phone.start(log_level=args.log_level)
    try:
        print(f"\ndialling {number}...")
        session = phone.place_call(number, timeout=args.ring)
        if session is None:
            print("not answered")
            return 1
        print(f"*** {number} answered -- talk, and listen at the doorbell ***\n")
        speaker.clear()

        frames = 0
        recent = bytearray()
        deadline = time.monotonic() + args.seconds
        next_tick = time.monotonic()
        try:
            while session.active and time.monotonic() < deadline:
                chunk = session.read(frames=1)
                speaker.write(chunk)
                recent += chunk
                frames += 1
                if frames % 50 == 0:
                    level = pcm.rms(bytes(recent))
                    print(f"  {frames * FRAME_SECONDS:5.0f}s  caller {level:6.4f} "
                          f"|{'#' * int(level * 60):<30}| "
                          f"{speaker.frames_sent} packets sent", flush=True)
                    recent.clear()
                next_tick += FRAME_SECONDS
                time.sleep(max(0.0, next_tick - time.monotonic()))
        finally:
            print(f"\n  call lasted {session.duration:.1f}s")
            print(f"  {session.from_caller.stats()}")
            print(f"  {speaker.buffer.stats()}")
            session.hangup()
    except KeyboardInterrupt:
        pass
    finally:
        phone.stop()
        speaker.stop()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--log-level", type=int, default=1)
    sub = parser.add_subparsers(dest="command", required=True)

    tone = sub.add_parser("tone", help="play a test tone")
    tone.add_argument("--seconds", type=float, default=5.0)
    tone.add_argument("--frequency", type=int, default=440)

    wav_cmd = sub.add_parser("wav", help="play a WAV file (8 kHz mono)")
    wav_cmd.add_argument("path")

    call = sub.add_parser("call", help="send a caller's voice to the doorbell")
    call.add_argument("number", nargs="?", help="defaults to RING_TARGET")
    call.add_argument("--ring", type=float, default=30.0)
    call.add_argument("--seconds", type=float, default=30.0)

    args = parser.parse_args()
    log.setup()
    cfg = config.load(require_doorbell=True,
                      require_sip=(args.command == "call"))

    handlers = {"tone": cmd_tone, "wav": cmd_wav, "call": cmd_call}
    try:
        return handlers[args.command](cfg, args)
    except KeyboardInterrupt:
        print("\nstopped")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
