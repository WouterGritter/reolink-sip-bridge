# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""Configuration, loaded from .env."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from .audio.buffer import OVER_FLOOR, QUIET_PEAK

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


class ConfigError(RuntimeError):
    pass


def _get(name: str, default: str | None = None, required: bool = False) -> str:
    value = os.getenv(name, default if default is not None else "")
    if required and not value:
        raise ConfigError(f"{name} is not set in .env")
    return value


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "")
    return int(raw) if raw else default


def _float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    return float(raw) if raw else default


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class DoorbellConfig:
    host: str
    port: int
    username: str
    password: str
    onvif_port: int
    rtsp_port: int
    stream: str
    mic_gain_db: float
    mic_agc: bool

    def rtsp_url(self, stream: str | None = None, credentials: bool = True) -> str:
        stream = stream or self.stream
        path = f"h264Preview_01_{'main' if stream == 'main' else 'sub'}"
        auth = ""
        if credentials:
            from urllib.parse import quote

            auth = f"{quote(self.username, safe='')}:{quote(self.password, safe='')}@"
        return f"rtsp://{auth}{self.host}:{self.rtsp_port}/{path}"


@dataclass(frozen=True)
class SipConfig:
    server: str
    port: int
    username: str
    password: str
    display_name: str
    bind_ip: str
    bind_port: int
    rtp_port_low: int
    rtp_port_high: int
    vad: bool


@dataclass(frozen=True)
class BridgeConfig:
    ring_target: str
    ring_timeout: int
    ring_debounce: int
    auto_answer: bool
    max_call_seconds: int
    audio_target_ms: int
    mic_quiet_peak: int
    mic_quiet_over_floor: float
    speaker_quiet_peak: int
    speaker_quiet_over_floor: float
    speaker_drain_ms: int
    chime_ms: int
    ffmpeg_path: str
    log_level: str


@dataclass(frozen=True)
class Config:
    doorbell: DoorbellConfig
    sip: SipConfig
    bridge: BridgeConfig


def load(require_doorbell: bool = False, require_sip: bool = False) -> Config:
    """Read config from the environment.

    Credentials are validated only for the subsystems a command needs, so
    `probe --sip` works before the doorbell password is filled in.
    """
    doorbell = DoorbellConfig(
        host=_get("REOLINK_HOST"),
        port=_int("REOLINK_PORT", 80),
        username=_get("REOLINK_USERNAME", required=require_doorbell),
        password=_get("REOLINK_PASSWORD", required=require_doorbell),
        onvif_port=_int("REOLINK_ONVIF_PORT", 8000),
        rtsp_port=_int("REOLINK_RTSP_PORT", 554),
        stream=_get("REOLINK_STREAM", "sub"),
        mic_gain_db=float(_get("MIC_GAIN_DB", "0") or 0),
        mic_agc=_bool("MIC_AGC", False),
    )
    sip = SipConfig(
        server=_get("SIP_SERVER"),
        port=_int("SIP_PORT", 5060),
        username=_get("SIP_USERNAME", required=require_sip),
        password=_get("SIP_PASSWORD", required=require_sip),
        display_name=_get("SIP_DISPLAY_NAME", "Doorbell"),
        bind_ip=_get("SIP_BIND_IP", "0.0.0.0"),
        bind_port=_int("SIP_BIND_PORT", 5060),
        rtp_port_low=_int("SIP_RTP_PORT_LOW", 10000),
        rtp_port_high=_int("SIP_RTP_PORT_HIGH", 10020),
        vad=_bool("SIP_VAD", False),
    )
    # AUDIO_QUIET_* sets both directions; the per-direction keys override it.
    # They are worth splitting: the two paths fail differently. The microphone
    # is fed by ffmpeg in bursts and needs trimming to stay at target, while
    # the speaker is fed one frame per 20ms by PJSIP and rarely builds any
    # backlog at all -- so the door->caller side is usually the one paying for
    # this, and the one where a soft visitor gets clipped.
    quiet_peak = _int("AUDIO_QUIET_PEAK", QUIET_PEAK)
    over_floor = _float("AUDIO_QUIET_OVER_FLOOR", OVER_FLOOR)
    bridge = BridgeConfig(
        ring_target=_get("RING_TARGET"),
        ring_timeout=_int("RING_TIMEOUT", 45),
        ring_debounce=_int("RING_DEBOUNCE", 10),
        auto_answer=_bool("AUTO_ANSWER", True),
        max_call_seconds=_int("MAX_CALL_SECONDS", 300),
        audio_target_ms=_int("AUDIO_TARGET_MS", 60),
        mic_quiet_peak=_int("MIC_QUIET_PEAK", quiet_peak),
        mic_quiet_over_floor=_float("MIC_QUIET_OVER_FLOOR", over_floor),
        speaker_quiet_peak=_int("SPEAKER_QUIET_PEAK", quiet_peak),
        speaker_quiet_over_floor=_float("SPEAKER_QUIET_OVER_FLOOR", over_floor),
        speaker_drain_ms=_int("SPEAKER_DRAIN_MS", 1600),
        chime_ms=_int("BUTTON_CHIME_MS", 3000),
        ffmpeg_path=_get("FFMPEG_PATH", "ffmpeg"),
        log_level=_get("LOG_LEVEL", "INFO"),
    )
    return Config(doorbell=doorbell, sip=sip, bridge=bridge)
