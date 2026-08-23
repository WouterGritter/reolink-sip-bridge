# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""A minimal RTSP client.

Only what this bridge needs: DESCRIBE (to discover what the camera offers) and,
later, SETUP/PLAY of the ONVIF backchannel so we can push audio to the doorbell
speaker. Requests are sent over TCP and media is interleaved on the same socket,
which keeps us free of extra UDP ports and NAT concerns.
"""
from __future__ import annotations

import hashlib
import logging
import re
import socket
import threading
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlparse

_LOGGER = logging.getLogger(__name__)

BACKCHANNEL_REQUIRE = "www.onvif.org/ver20/backchannel"


class RtspError(RuntimeError):
    pass


@dataclass
class Response:
    status: int
    reason: str
    headers: dict[str, str]
    body: str

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name.lower(), default)


@dataclass
class MediaDescription:
    """One `m=` section of an SDP body."""

    media: str                      # "audio" / "video"
    payload_types: list[str]
    control: str = ""
    direction: str = ""             # sendonly / recvonly / sendrecv
    rtpmap: dict[str, str] = field(default_factory=dict)   # pt -> "PCMA/8000"
    fmtp: dict[str, str] = field(default_factory=dict)     # pt -> params

    def codec(self, payload_type: str | None = None) -> str:
        pt = payload_type or (self.payload_types[0] if self.payload_types else "")
        return self.rtpmap.get(pt, _STATIC_PAYLOADS.get(pt, "unknown"))


# The handful of static RTP payload types a camera might use without an rtpmap.
_STATIC_PAYLOADS = {"0": "PCMU/8000", "8": "PCMA/8000"}


def parse_sdp(body: str) -> list[MediaDescription]:
    medias: list[MediaDescription] = []
    current: MediaDescription | None = None
    for raw in body.splitlines():
        line = raw.strip()
        if line.startswith("m="):
            # m=<media> <port> <proto> <fmt list>
            parts = line[2:].split()
            current = MediaDescription(media=parts[0], payload_types=parts[3:])
            medias.append(current)
        elif line.startswith("a=") and current is not None:
            attr = line[2:]
            if attr.startswith("control:"):
                current.control = attr[len("control:"):]
            elif attr in ("sendonly", "recvonly", "sendrecv", "inactive"):
                current.direction = attr
            elif attr.startswith("rtpmap:"):
                pt, _, value = attr[len("rtpmap:"):].partition(" ")
                current.rtpmap[pt] = value
            elif attr.startswith("fmtp:"):
                pt, _, value = attr[len("fmtp:"):].partition(" ")
                current.fmtp[pt] = value
    return medias


class RtspClient:
    def __init__(self, url: str, username: str = "", password: str = "", timeout: float = 10.0):
        parsed = urlparse(url)
        if parsed.scheme != "rtsp":
            raise ValueError(f"not an rtsp:// url: {url}")
        # Credentials may be embedded in the URL; strip them back out so the
        # request line we send matches what we digest-sign.
        self.username = username or (parsed.username or "")
        self.password = password or (parsed.password or "")
        host = parsed.hostname or ""
        port = parsed.port or 554
        self.host, self.port = host, port
        self.url = f"rtsp://{host}:{port}{parsed.path}"
        if parsed.query:
            self.url += f"?{parsed.query}"
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._buffer = b""
        self._cseq = 0
        self._auth: dict[str, str] | None = None   # parsed WWW-Authenticate
        self._session = ""
        self._send_lock = threading.Lock()
        self.content_base = ""
        self.user_agent = "reolink-sip-bridge"

    # -- connection ---------------------------------------------------------
    def connect(self) -> None:
        self._sock = socket.create_connection((self.host, self.port), self.timeout)
        self._sock.settimeout(self.timeout)
        # RTP packets are ~176 bytes; Nagle would sit on each one waiting for
        # the previous ACK.
        self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def close(self) -> None:
        if self._sock is not None:
            try:
                if self._session:
                    self.request("TEARDOWN", self.url)
            except Exception:
                pass
            self._sock.close()
            self._sock = None

    def __enter__(self) -> "RtspClient":
        self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- requests -----------------------------------------------------------
    def request(self, method: str, url: str, headers: dict[str, str] | None = None,
                body: str = "") -> Response:
        response = self._request_once(method, url, headers, body)
        if response.status == 401 and self.username:
            # Remember the challenge, then replay the request signed.
            self._auth = _parse_challenge(response.header("www-authenticate"))
            response = self._request_once(method, url, headers, body)
        return response

    def _build_request(self, method: str, url: str,
                       headers: dict[str, str] | None = None,
                       body: str = "") -> bytes:
        self._cseq += 1
        out = {
            "CSeq": str(self._cseq),
            "User-Agent": self.user_agent,
            **(headers or {}),
        }
        if self._session:
            out.setdefault("Session", self._session)
        if self._auth:
            out["Authorization"] = self._authorization(method, url)
        if body:
            out["Content-Length"] = str(len(body))
        lines = [f"{method} {url} RTSP/1.0"]
        lines += [f"{k}: {v}" for k, v in out.items()]
        return ("\r\n".join(lines) + "\r\n\r\n" + body).encode()

    def send_request_only(self, method: str, url: str,
                          headers: dict[str, str] | None = None) -> None:
        """Send a request without reading the reply.

        Once media is streaming a separate thread owns the read side, so this
        must not block waiting for its own answer.
        """
        if self._sock is None:
            raise RtspError("not connected")
        with self._send_lock:
            self._sock.sendall(self._build_request(method, url, headers))

    def _request_once(self, method: str, url: str, headers: dict[str, str] | None,
                      body: str) -> Response:
        if self._sock is None:
            raise RtspError("not connected")
        raw = self._build_request(method, url, headers, body)
        _LOGGER.debug("--> %s %s", method, url)
        with self._send_lock:
            self._sock.sendall(raw)
        response = self._read_response()
        _LOGGER.debug("<-- %s %s", response.status, response.reason)
        if session := response.header("session"):
            self._session = session.split(";")[0].strip()
        if base := response.header("content-base"):
            self.content_base = base
        return response

    def _authorization(self, method: str, url: str) -> str:
        auth = self._auth or {}
        if auth.get("scheme") == "basic":
            import base64

            token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
            return f"Basic {token}"

        def md5(value: str) -> str:
            return hashlib.md5(value.encode()).hexdigest()

        realm, nonce = auth.get("realm", ""), auth.get("nonce", "")
        ha1 = md5(f"{self.username}:{realm}:{self.password}")
        ha2 = md5(f"{method}:{url}")
        response = md5(f"{ha1}:{nonce}:{ha2}")
        parts = [
            f'username="{self.username}"',
            f'realm="{realm}"',
            f'nonce="{nonce}"',
            f'uri="{url}"',
            f'response="{response}"',
        ]
        if opaque := auth.get("opaque"):
            parts.append(f'opaque="{opaque}"')
        return "Digest " + ", ".join(parts)

    def _read_response(self) -> Response:
        # Interleaved media ($) can arrive between request and response once
        # PLAY is running; skip over any such frames.
        while True:
            head, _, rest = self._read_until(b"\r\n\r\n")
            if head.startswith(b"$"):
                self._buffer = head + rest
                self._skip_interleaved()
                continue
            self._buffer = rest
            break

        text = head.decode(errors="replace")
        status_line, *header_lines = text.split("\r\n")
        match = re.match(r"RTSP/1\.0 (\d+) ?(.*)", status_line)
        if not match:
            raise RtspError(f"bad status line: {status_line!r}")
        headers = {}
        for line in header_lines:
            if ":" in line:
                key, _, value = line.partition(":")
                headers[key.strip().lower()] = value.strip()
        length = int(headers.get("content-length", "0") or 0)
        body = b""
        while len(self._buffer) < length:
            self._recv_more()
        if length:
            body, self._buffer = self._buffer[:length], self._buffer[length:]
        return Response(int(match.group(1)), match.group(2), headers, body.decode(errors="replace"))

    def _read_until(self, marker: bytes) -> tuple[bytes, bytes, bytes]:
        while marker not in self._buffer:
            self._recv_more()
        head, sep, rest = self._buffer.partition(marker)
        return head + sep, sep, rest

    def _skip_interleaved(self) -> None:
        while len(self._buffer) < 4:
            self._recv_more()
        length = int.from_bytes(self._buffer[2:4], "big")
        while len(self._buffer) < 4 + length:
            self._recv_more()
        self._buffer = self._buffer[4 + length:]

    def _recv_more(self) -> None:
        assert self._sock is not None
        chunk = self._sock.recv(65536)
        if not chunk:
            raise RtspError("connection closed by camera")
        self._buffer += chunk

    # -- high level ---------------------------------------------------------
    def describe(self, backchannel: bool = False) -> tuple[Response, list[MediaDescription]]:
        headers = {"Accept": "application/sdp"}
        if backchannel:
            headers["Require"] = BACKCHANNEL_REQUIRE
        response = self.request("DESCRIBE", self.url, headers)
        if response.status != 200:
            return response, []
        return response, parse_sdp(response.body)

    def setup_backchannel(self, control: str, channel: int = 0) -> Response:
        """SETUP a backchannel track, interleaved on this same TCP connection.

        Interleaving keeps everything on one socket, so there are no extra UDP
        ports to open and nothing for a firewall to drop.
        """
        headers = {
            "Transport": f"RTP/AVP/TCP;unicast;interleaved={channel}-{channel + 1}",
            "Require": BACKCHANNEL_REQUIRE,
        }
        return self.request("SETUP", control, headers)

    def play(self, backchannel: bool = True) -> Response:
        headers = {"Range": "npt=0.000-"}
        if backchannel:
            headers["Require"] = BACKCHANNEL_REQUIRE
        return self.request("PLAY", self.url, headers)

    def keepalive(self) -> None:
        """Stop the camera timing the session out during a quiet moment."""
        self.send_request_only("GET_PARAMETER", self.url)

    def raw_socket(self) -> socket.socket:
        if self._sock is None:
            raise RtspError("not connected")
        return self._sock

    def send_interleaved(self, channel: int, payload: bytes) -> None:
        """Write one RTP packet into the interleaved stream."""
        if self._sock is None:
            raise RtspError("not connected")
        header = b"$" + bytes([channel]) + len(payload).to_bytes(2, "big")
        with self._send_lock:
            self._sock.sendall(header + payload)

    def resolve(self, control: str) -> str:
        """Turn a media-level control attribute into an absolute URL."""
        if control.startswith("rtsp://"):
            return control
        base = self.content_base or self.url
        if not control or control == "*":
            return base
        return base.rstrip("/") + "/" + control.lstrip("/")
    def options(self) -> Response:
        return self.request("OPTIONS", self.url)


def _parse_challenge(header: str) -> dict[str, str]:
    scheme = header.split(" ", 1)[0].lower() if header else ""
    values = dict(re.findall(r'(\w+)="([^"]*)"', header))
    values["scheme"] = scheme
    return values


def new_session_id() -> str:
    return uuid.uuid4().hex[:16]
