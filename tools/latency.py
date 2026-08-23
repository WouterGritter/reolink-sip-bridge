# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""Where the delay in the audio path is.

    python tools/latency.py sdp
        Audio codecs the camera offers, both directions, both streams.

    python tools/latency.py pipe
        How evenly ffmpeg delivers the microphone. Bursts are buffering.

    python tools/latency.py mic
        How much delay the microphone buffer holds during a call.

    python tools/latency.py speaker
        The camera's own cushion, before and after draining. Needs your ears.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rsb import config, log  # noqa: E402
from rsb.audio import pcm  # noqa: E402
from rsb.doorbell.rtsp import RtspClient  # noqa: E402

BYTES_PER_SECOND = pcm.SAMPLE_RATE * 2

# Steps only have to be told apart from each other; a wider stride ends up
# shrill for something played at a front door.
TONE_BASE_HZ = 400
TONE_STEP_HZ = 50
TONE_AMPLITUDE = 0.35


def step_hz(step: int) -> int:
    return TONE_BASE_HZ + step * TONE_STEP_HZ


def describe(cfg, stream: str, backchannel: bool) -> None:
    url = cfg.doorbell.rtsp_url(stream, credentials=False)
    label = "backchannel" if backchannel else "playback"
    print(f"\n  {stream} / {label}: {url}")
    client = RtspClient(url, cfg.doorbell.username, cfg.doorbell.password)
    try:
        client.connect()
        response, medias = client.describe(backchannel=backchannel)
        if response.status != 200:
            print(f"    DESCRIBE {response.status} {response.reason}")
            return
        for media in medias:
            if media.media != "audio":
                continue
            codecs = ", ".join(f"{pt}={media.codec(pt)}"
                               for pt in media.payload_types) or "none"
            print(f"    audio {media.direction or 'sendrecv':9s} {codecs}")
    except Exception as exc:
        print(f"    failed: {exc}")
    finally:
        try:
            client.close()
        except Exception:
            pass


def cmd_sdp(cfg, args) -> int:
    print("what the camera offers:")
    for stream in ("main", "sub"):
        describe(cfg, stream, backchannel=False)
        describe(cfg, stream, backchannel=True)
    return 0


def run_pipe(cfg, extra: list[str], seconds: float, label: str) -> None:
    command = [
        cfg.bridge.ffmpeg_path, "-hide_banner", "-loglevel", "error",
        "-rtsp_transport", "tcp", "-allowed_media_types", "audio",
        "-fflags", "nobuffer", "-flags", "low_delay",
        *extra,
        "-i", cfg.doorbell.rtsp_url(),
        "-vn", "-map", "0:a:0",
        "-acodec", "pcm_s16le", "-ar", str(pcm.SAMPLE_RATE), "-ac", "1",
        "-f", "s16le", "-",
    ]
    print(f"\n{label}")
    print(f"  {' '.join(extra) or '(no extra flags)'}")
    started = time.monotonic()
    process = subprocess.Popen(command, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, bufsize=0)
    arrivals: list[tuple[float, int]] = []
    total = 0
    try:
        while time.monotonic() - started < seconds:
            chunk = process.stdout.read(4096)
            if not chunk:
                break
            now = time.monotonic() - started
            total += len(chunk)
            arrivals.append((now, len(chunk)))
    finally:
        process.kill()
        process.wait()

    if not arrivals:
        print("  no audio at all")
        return

    first = arrivals[0][0]
    print(f"  first bytes after {first:.2f}s, {total / BYTES_PER_SECOND:.1f}s "
          f"of audio in {seconds:.0f}s wall clock")

    # A pipe read returns as soon as anything is there, so consecutive reads
    # cluster into one burst. Split on gaps.
    bursts: list[tuple[float, int]] = []
    burst_start, burst_bytes, last = first, 0, first
    for when, size in arrivals:
        if when - last > 0.05 and burst_bytes:
            bursts.append((burst_start, burst_bytes))
            burst_start, burst_bytes = when, 0
        burst_bytes += size
        last = when
    bursts.append((burst_start, burst_bytes))

    print(f"  arrived in {len(bursts)} burst(s):")
    for when, size in bursts[:12]:
        print(f"    t={when:6.2f}s  {size:7d} bytes "
              f"= {size / BYTES_PER_SECOND * 1000:7.0f} ms of audio")
    if len(bursts) > 12:
        print(f"    ... {len(bursts) - 12} more")

    gaps = [b[0] - a[0] for a, b in zip(bursts, bursts[1:])]
    if gaps:
        print(f"  gap between bursts: min {min(gaps) * 1000:.0f} ms, "
              f"max {max(gaps) * 1000:.0f} ms")
    biggest = max(size for _, size in bursts)
    print(f"  biggest burst holds {biggest / BYTES_PER_SECOND * 1000:.0f} ms "
          f"of audio, which is that much delay")


def cmd_pipe(cfg, args) -> int:
    """Compare how ffmpeg delivers with and without its low-latency flags."""
    run_pipe(cfg, [], args.seconds, "as the bridge runs it")
    run_pipe(cfg, ["-flush_packets", "1"], args.seconds,
             "with -flush_packets 1")
    run_pipe(cfg, ["-flush_packets", "1", "-avioflags", "direct",
                   "-probesize", "32", "-analyzeduration", "0",
                   "-max_delay", "0", "-reorder_queue_size", "0"],
             args.seconds, "with everything turned down")
    return 0


def cmd_mic(cfg, args) -> int:
    """Drain the microphone exactly as a call does, and watch the backlog.

    Whatever is left in the buffer is what a visitor waits before being heard,
    so the bar is the delay.
    """
    from rsb.doorbell.mic import DoorbellMic

    mic = DoorbellMic(cfg.doorbell, cfg.bridge.ffmpeg_path)
    mic.start()
    if not mic.wait_for_audio(20.0):
        print("no audio from the doorbell")
        return 1
    mic.buffer.clear()
    print("reading one 20 ms frame every 20 ms, as a call does:\n")
    print("   time   backlog")

    peak = 0.0
    next_tick = time.monotonic()
    started = next_tick
    frames = 0
    try:
        while time.monotonic() - started < args.seconds:
            mic.read(frames=1)
            frames += 1
            depth = mic.buffer.buffered_ms
            peak = max(peak, depth)
            if frames % 25 == 0:                # twice a second
                bar = "#" * int(depth / 10)
                print(f"  {time.monotonic() - started:5.1f}s  "
                      f"{depth:5.0f} ms  {bar}")
            next_tick += pcm.FRAME_MS / 1000.0
            time.sleep(max(0.0, next_tick - time.monotonic()))
    finally:
        mic.stop()
    print(f"\n  peak backlog {peak:.0f} ms   ({mic.buffer.stats()})")
    return 0


def cmd_speaker(cfg, args) -> int:
    """Measure the camera's cushion, drain it, and measure again.

    The doorbell cannot be heard from here -- it mutes its microphone while its
    speaker plays -- so this needs your ears, and nothing has to be timed: the
    tone steps up in pitch once a second and prints the step it is sending, so
    the gap between the number printed and the number you hear is the delay in
    seconds.

    Part 1 measures it, part 2 drains, parts 3 and 5 measure again either side
    of an idle spell.
    """
    from rsb.doorbell.speaker import DoorbellSpeaker

    speaker = DoorbellSpeaker(cfg.doorbell, drain_ms=args.drain)
    speaker.start()
    print(f"backchannel up ({speaker.codec}), draining {args.drain}ms\n")
    next_tick = time.monotonic()

    def play(seconds: float, step: int = 0) -> None:
        nonlocal next_tick
        frames = int(seconds * 1000 / pcm.FRAME_MS)
        chunk = (pcm.tone(step_hz(step), pcm.FRAME_MS, amplitude=TONE_AMPLITUDE)
                 if step else pcm.SILENCE_FRAME)
        for _ in range(frames):
            speaker.write(chunk)
            next_tick += pcm.FRAME_MS / 1000.0
            time.sleep(max(0.0, next_tick - time.monotonic()))

    def steps(first: int, count: int) -> None:
        for step in range(first, first + count):
            print(f"  sending step {step:2d}  ({step_hz(step)} Hz)", flush=True)
            play(1.0, step)

    try:
        print("PART 1 -- how far behind is it to start with?")
        print("  (the camera needs a moment to start playing at all)\n")
        play(4.0)
        steps(1, 6)

        print(f"\nPART 2 -- {args.quiet:.0f}s of silence, draining as we go.")
        print("  The stream never stops; it just runs slightly under real time.\n")
        play(args.quiet)
        print(f"  reclaimed {speaker.drained_ms:.0f}ms of {args.drain}ms\n")

        print("PART 3 -- and now? (should be better than part 1)\n")
        steps(1, 6)

        print(f"\nPART 4 -- {args.idle:.0f}s of silence at full real time.")
        print("  Draining is finished; we are just holding the stream open,")
        print("  exactly as we do while a phone rings unanswered.\n")
        play(args.idle)

        print("PART 5 -- did the delay come back while we waited?\n")
        steps(1, 6)
        play(3.0)
    finally:
        print(f"\n  {speaker.frames_sent} sent, {speaker.frames_skipped} skipped")
        speaker.stop()

    print("\n  For parts 1, 3 and 5: when the console printed a step number,")
    print("  which number did you hear? (Same 6 steps each time.)")
    print("    part 3 better than part 1 -> draining is working")
    print("    part 5 worse than part 3  -> the cushion refills while idle")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("sdp", help="list the camera's audio codecs")
    mic = sub.add_parser("mic", help="how much delay the mic buffer holds")
    mic.add_argument("--seconds", type=float, default=40.0)
    speaker = sub.add_parser("speaker", help="measure the camera's own buffer")
    speaker.add_argument("--drain", type=int, default=1600,
                         help="ms of the camera's cushion to reclaim")
    speaker.add_argument("--quiet", type=float, default=8.0,
                         help="seconds of silence to drain during")
    speaker.add_argument("--idle", type=float, default=15.0,
                         help="seconds of real-time silence before part 5")
    pipe = sub.add_parser("pipe", help="time how ffmpeg delivers audio")
    pipe.add_argument("--seconds", type=float, default=15.0)

    args = parser.parse_args()
    log.setup()
    cfg = config.load(require_doorbell=True)
    return {"sdp": cmd_sdp, "pipe": cmd_pipe, "mic": cmd_mic,
            "speaker": cmd_speaker}[args.command](cfg, args)


if __name__ == "__main__":
    raise SystemExit(main())
