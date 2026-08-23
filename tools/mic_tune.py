# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""Find a filter chain for a doorbell microphone that needs help.

The camera has no microphone gain setting of its own -- `GetAudioCfg` exposes
only speaker volume -- so if visitors arrive too quiet, everything has to be
done on our side. Plain gain is the blunt option and amplifies hiss just as
much as the voice, hence the denoise-first chains below.

Rather than make you talk to the door once per candidate, this captures your
voice *once*, unprocessed, and then runs that same recording through every
chain offline. You listen to the results side by side and pick one.

    python tools/mic_tune.py --seconds 20

Then listen to them all side by side; they land in ./tune/.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rsb import config, log  # noqa: E402
from rsb.audio import pcm  # noqa: E402

OUT = Path("tune")

# Denoise first, then lift: boosting before cleaning just makes louder hiss.
CLEAN = "highpass=f=150,afftdn=nr=20:nf=-35:tn=1"
LIMIT = "alimiter=limit=0.95:level=disabled"

CHAINS: dict[str, str] = {
    "1-raw": "",
    "2-gain30-now": "volume=30dB",
    "3-gain45": f"volume=45dB,{LIMIT}",
    "4-clean45": f"{CLEAN},volume=45dB,{LIMIT}",
    "5-speechnorm": f"{CLEAN},volume=20dB,speechnorm=e=50:r=0.0005:l=1,{LIMIT}",
    "6-dynaudnorm": f"{CLEAN},volume=20dB,dynaudnorm=f=200:g=15:m=40:p=0.9,{LIMIT}",
    "7-compress": (f"{CLEAN},volume=20dB,"
                   f"acompressor=threshold=0.02:ratio=6:attack=10:release=250,"
                   f"volume=12dB,{LIMIT}"),
}


def measure(ffmpeg: str, path: Path) -> str:
    """Mean and peak level, straight from ffmpeg's own meter."""
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path), "-af", "volumedetect",
         "-f", "null", "-"],
        capture_output=True, text=True)
    mean = peak = "?"
    for line in result.stderr.splitlines():
        if "mean_volume:" in line:
            mean = line.split("mean_volume:")[1].strip()
        elif "max_volume:" in line:
            peak = line.split("max_volume:")[1].strip()
    return f"mean {mean:>10}   peak {peak:>10}"


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seconds", type=float, default=20.0)
    parser.add_argument("--stream", choices=("sub", "main"),
                        help="which RTSP stream to pull audio from "
                             "(default: REOLINK_STREAM); worth trying both")
    args = parser.parse_args()

    log.setup()
    cfg = config.load(require_doorbell=True)
    ffmpeg = cfg.bridge.ffmpeg_path
    stream = args.stream or cfg.doorbell.stream
    OUT.mkdir(exist_ok=True)
    source = OUT / "0-source-16k.wav"

    # Capture at the camera's native 16 kHz and unprocessed, so every chain
    # below gets the same untouched material to work from.
    print(f"\nRecording {args.seconds:.0f}s from the doorbell "
          f"({stream} stream), no processing.")
    print("Talk at a normal volume, from where a visitor would actually stand.")
    print("Say something at arm's length, then a step back, then further.\n")
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
         "-rtsp_transport", "tcp", "-allowed_media_types", "audio",
         "-i", cfg.doorbell.rtsp_url(stream), "-t", str(args.seconds),
         "-vn", "-map", "0:a:0", "-ac", "1", str(source)],
        check=True)
    print(f"  captured -> {source}")
    print(f"  {measure(ffmpeg, source)}\n")

    print("Processing that one recording through each candidate:\n")
    for name, chain in CHAINS.items():
        target = OUT / f"{name}.wav"
        command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                   "-i", str(source)]
        if chain:
            command += ["-af", chain]
        # 8 kHz mono is what actually reaches the caller, so judge it there.
        command += ["-ar", str(pcm.SAMPLE_RATE), "-ac", "1", str(target)]
        subprocess.run(command, check=True)
        print(f"  {name:14s} {measure(ffmpeg, target)}")
        print(f"  {'':14s} {chain or '(untouched)'}\n")

    print("Listen to them side by side:\n")
    print(f"    {OUT}/\n")
    print("Judge them on: can you hear the far voice, and is the hiss "
          "bearable?\nThe winner goes into MIC_GAIN_DB / MIC_AGC.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
