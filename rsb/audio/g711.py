# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""G.711 (mu-law / A-law) conversion, byte-exact with the ITU reference.

Used only at the edges: the doorbell's ONVIF backchannel speaks mu-law, while
the bridge's internal bus is linear PCM (see rsb.audio.pcm). PJSIP handles
G.711 on the SIP leg itself, so nothing here touches the call path.

Pure python and table-driven -- `audioop` is gone in 3.13 -- so a conversion is
a single `bytes.translate()`.
"""
from __future__ import annotations

ULAW_SILENCE = 0xFF
ALAW_SILENCE = 0xD5


# Segment end-points from the ITU-T G.711 reference implementation
# (Sun Microsystems' g711.c). Encoding works on the sample shifted down to 14
# bits (mu-law) or 13 bits (A-law), which is what makes the rounding match
# every other G.711 implementation byte for byte.
_SEG_UEND = (0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF, 0x1FFF)
_SEG_AEND = (0x1F, 0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF)

_ULAW_BIAS = 0x84
_ULAW_CLIP = 8159          # in the 14-bit domain


def _segment(value: int, table: tuple[int, ...]) -> int:
    for i, end in enumerate(table):
        if value <= end:
            return i
    return len(table)


def _linear_to_ulaw(sample: int) -> int:
    sample >>= 2                                  # 16-bit -> 14-bit
    if sample < 0:
        sample, mask = -sample, 0x7F
    else:
        mask = 0xFF
    sample = min(sample, _ULAW_CLIP) + (_ULAW_BIAS >> 2)
    segment = _segment(sample, _SEG_UEND)
    if segment >= 8:
        return 0x7F ^ mask
    return ((segment << 4) | ((sample >> (segment + 1)) & 0x0F)) ^ mask


def _ulaw_to_linear(value: int) -> int:
    value = ~value & 0xFF
    sign, exponent, mantissa = value & 0x80, (value >> 4) & 0x07, value & 0x0F
    sample = (((mantissa << 3) + _ULAW_BIAS) << exponent) - _ULAW_BIAS
    return -sample if sign else sample


def _linear_to_alaw(sample: int) -> int:
    sample >>= 3                                  # 16-bit -> 13-bit
    if sample >= 0:
        mask = 0xD5
    else:
        mask = 0x55
        sample = -sample - 1
    segment = _segment(sample, _SEG_AEND)
    if segment >= 8:
        return 0x7F ^ mask
    encoded = segment << 4
    encoded |= (sample >> (1 if segment < 2 else segment)) & 0x0F
    return encoded ^ mask


def _alaw_to_linear(value: int) -> int:
    value ^= 0x55
    sign, exponent, mantissa = value & 0x80, (value & 0x70) >> 4, value & 0x0F
    magnitude = mantissa << 4
    if exponent == 0:
        magnitude += 8
    elif exponent == 1:
        magnitude += 0x108
    else:
        magnitude = (magnitude + 0x108) << (exponent - 1)
    return magnitude if sign else -magnitude


# -- lookup tables ----------------------------------------------------------
_ULAW_DECODE = [_ulaw_to_linear(i) for i in range(256)]
_ALAW_DECODE = [_alaw_to_linear(i) for i in range(256)]
_ALAW_TO_ULAW = bytes(_linear_to_ulaw(_ALAW_DECODE[i]) for i in range(256))
_ULAW_TO_ALAW = bytes(_linear_to_alaw(_ULAW_DECODE[i]) for i in range(256))


def alaw_to_ulaw(data: bytes) -> bytes:
    return data.translate(_ALAW_TO_ULAW)


def ulaw_to_alaw(data: bytes) -> bytes:
    return data.translate(_ULAW_TO_ALAW)


def ulaw_to_pcm16(data: bytes) -> bytes:
    """mu-law -> little-endian signed 16-bit, e.g. for writing a WAV file."""
    out = bytearray(len(data) * 2)
    for i, byte in enumerate(data):
        out[2 * i:2 * i + 2] = _ULAW_DECODE[byte].to_bytes(2, "little", signed=True)
    return bytes(out)


def pcm16_to_ulaw(data: bytes) -> bytes:
    out = bytearray(len(data) // 2)
    for i in range(len(out)):
        sample = int.from_bytes(data[2 * i:2 * i + 2], "little", signed=True)
        out[i] = _linear_to_ulaw(sample)
    return bytes(out)
