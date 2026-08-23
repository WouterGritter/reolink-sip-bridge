# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""Work out which RTSP setup actually delivers doorbell microphone audio.

The camera advertises an audio track on both streams, but advertising it and
sending real samples are different things. This tries the plausible
combinations and reports what each one actually decodes, second by second, so a
dead configuration is obvious next to a working one.

    python tools/mic_diag.py --seconds 12

Make noise at the doorbell while it runs.
"""
from __future__ import annotations

import argparse
import struct
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rsb import config, log  # noqa: E402
from rsb.audio import pcm  # noqa: E402


def variants(cfg) -> list[tuple[str, list[str]]]:
    """(label, ffmpeg input args) for each setup worth trying."""
    out = []
    for stream in ("sub", "main"):
        url = cfg.doorbell.rtsp_url(stream)
        for transport in ("tcp", "udp"):
            for audio_only in (True, False):
                label = (f"{stream:<4} {transport:<3} "
                         f"{'audio-only' if audio_only else 'audio+video'}")
                args = ["-rtsp_transport", transport]
                if audio_only:
                    args += ["-allowed_media_types", "audio"]
                args += ["-i", url]
                out.append((label, args))
    return out


def capture(ffmpeg: str, input_args: list[str], seconds: float) -> bytes:
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", *input_args,
               "-t", str(seconds), "-vn", "-map", "0:a:0",
               "-acodec", "pcm_s16le", "-ar", str(pcm.SAMPLE_RATE),
               "-ac", "1", "-f", "s16le", "-"]
    try:
        result = subprocess.run(command, capture_output=True,
                                timeout=seconds + 25)
    except subprocess.TimeoutExpired:
        return b""
    return result.stdout


def describe(data: bytes) -> str:
    if not data:
        return "no audio at all"
    samples = struct.unpack(f"<{len(data) // 2}h", data)
    peak = max(abs(s) for s in samples)
    seconds = len(data) / 2 / pcm.SAMPLE_RATE
    # Per-second levels: a live mic wanders, a muted one is flat.
    levels = []
    step = pcm.SAMPLE_RATE * 2
    for i in range(0, len(data), step):
        levels.append(pcm.rms(data[i:i + step]))
    shape = " ".join(f"{lvl * 1000:4.1f}" for lvl in levels[:12])
    return (f"{seconds:4.1f}s peak={peak:<6} rms(x1000 per sec): {shape}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seconds", type=float, default=12.0)
    args = parser.parse_args()

    log.setup()
    cfg = config.load(require_doorbell=True)
    ffmpeg = cfg.bridge.ffmpeg_path

    print(f"\nMake noise at the doorbell now -- {args.seconds:.0f}s per variant.\n")
    results = []
    for label, input_args in variants(cfg):
        print(f"  trying {label} ...", end="", flush=True)
        started = time.monotonic()
        data = capture(ffmpeg, input_args, args.seconds)
        print(f" {time.monotonic() - started:4.1f}s")
        results.append((label, data))

    print(f"\n{'variant':<26} result")
    print("-" * 78)
    best = (0, "")
    for label, data in results:
        print(f"{label:<26} {describe(data)}")
        if data:
            samples = struct.unpack(f"<{len(data) // 2}h", data)
            peak = max(abs(s) for s in samples)
            if peak > best[0]:
                best = (peak, label)

    print()
    if best[0] > 1000:
        print(f"=> '{best[1]}' carries real audio (peak {best[0]}). Use that one.")
    elif best[0] > 0:
        print(f"=> everything is near-silent; loudest was '{best[1]}' at peak "
              f"{best[0]} of 32767. The microphone is not reaching RTSP.")
    else:
        print("=> no variant produced any audio at all.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
