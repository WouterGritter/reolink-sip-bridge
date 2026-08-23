# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later
"""Phase 0 probe: verify what the doorbell and the PBX actually offer.

    python tools/probe.py            # everything
    python tools/probe.py --doorbell # only the Reolink side
    python tools/probe.py --sip      # only the PBX side

Nothing here changes any state; it just looks.
"""
from __future__ import annotations

import argparse
import json
import socket
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rsb import config, log  # noqa: E402
from rsb.doorbell.api import ReolinkApi  # noqa: E402
from rsb.doorbell.rtsp import RtspClient  # noqa: E402

OK, BAD, INFO = "[ ok ]", "[fail]", "[    ]"


def heading(text: str) -> None:
    print(f"\n=== {text} " + "=" * max(0, 60 - len(text)))


def check_tcp(host: str, port: int, label: str, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout):
            print(f"{OK} {host}:{port:<5} {label}")
            return True
    except OSError as exc:
        print(f"{BAD} {host}:{port:<5} {label} -- {exc}")
        return False


def probe_connectivity(cfg: config.Config) -> None:
    heading("Connectivity")
    db = cfg.doorbell
    check_tcp(db.host, db.port, "Reolink HTTP API")
    check_tcp(db.host, db.rtsp_port, "RTSP")
    check_tcp(db.host, db.onvif_port, "ONVIF")
    check_tcp(db.host, 9000, "Baichuan (TCP push events)")
    check_tcp(cfg.sip.server, cfg.sip.port, "SIP (TCP probe -- UDP is what matters)")


def probe_doorbell_api(cfg: config.Config) -> None:
    heading("Reolink API")
    db = cfg.doorbell
    if not db.username or not db.password:
        print(f"{BAD} REOLINK_USERNAME / REOLINK_PASSWORD not set in .env")
        return
    try:
        api = ReolinkApi(db.host, db.username, db.password, db.port)
        api.login()
        print(f"{OK} login as {db.username!r}")
    except Exception as exc:
        print(f"{BAD} login failed: {exc}")
        return

    try:
        info = api.command("GetDevInfo")[0]["value"]["DevInfo"]
        for key in ("model", "name", "firmVer", "hardVer", "type", "channelNum"):
            if key in info:
                print(f"{INFO}   {key:<12} {info[key]}")
    except Exception as exc:
        print(f"{BAD} GetDevInfo: {exc}")

    # Abilities tell us whether the speaker ("talk") and ONVIF are usable.
    try:
        ability = api.command("GetAbility", param={"User": {"userName": db.username}})
        value = ability[0]["value"]["Ability"]
        interesting = {}
        for key, val in value.items():
            if key in ("talk", "onvif", "rtsp", "rtmp", "push", "supportAudioAlarm"):
                interesting[key] = val
        channel = value.get("abilityChn", [{}])[0]
        for key, val in channel.items():
            if key in ("talk", "supportAudioFileList", "supportDoorbellLightSwitch",
                       "supportVisitorLoss", "supportAiPeople", "audioTrack"):
                interesting[f"chn.{key}"] = val
        for key, val in sorted(interesting.items()):
            ver = val.get("ver") if isinstance(val, dict) else val
            print(f"{INFO}   ability {key:<28} ver={ver}")
        if "talk" in value or "talk" in channel:
            print(f"{OK} camera reports two-way audio ('talk') capability")
        else:
            print(f"{BAD} no 'talk' ability reported -- speaker path may not work")
    except Exception as exc:
        print(f"{BAD} GetAbility: {exc}")

    api.logout()


def probe_rtsp(cfg: config.Config) -> None:
    heading("RTSP streams (doorbell microphone)")
    db = cfg.doorbell
    if not db.username:
        print(f"{BAD} credentials not set, skipping")
        return

    for stream in ("main", "sub"):
        url = db.rtsp_url(stream, credentials=False)
        try:
            with RtspClient(url, db.username, db.password) as client:
                response, medias = client.describe()
                if response.status != 200:
                    print(f"{BAD} {stream:<4} DESCRIBE -> {response.status} {response.reason}")
                    continue
                print(f"{OK} {stream:<4} {url}")
                for media in medias:
                    print(f"{INFO}      {media.media:<5} {media.codec():<20} "
                          f"pt={','.join(media.payload_types)} {media.direction}")
        except Exception as exc:
            print(f"{BAD} {stream:<4} {url} -- {exc}")

    heading("RTSP backchannel (doorbell speaker)")
    for stream in ("main", "sub"):
        url = db.rtsp_url(stream, credentials=False)
        try:
            with RtspClient(url, db.username, db.password) as client:
                response, medias = client.describe(backchannel=True)
                if response.status != 200:
                    print(f"{BAD} {stream:<4} -> {response.status} {response.reason}")
                    continue
                sendonly = [m for m in medias if m.direction == "sendonly"]
                if not sendonly:
                    print(f"{BAD} {stream:<4} no sendonly track offered "
                          f"(got: {[m.media + '/' + m.direction for m in medias]})")
                    continue
                for media in sendonly:
                    pt = media.payload_types[0] if media.payload_types else "?"
                    print(f"{OK} {stream:<4} backchannel {media.codec():<18} pt={pt} "
                          f"control={media.control}")
                    if fmtp := media.fmtp.get(pt):
                        print(f"{INFO}      fmtp {fmtp}")
        except Exception as exc:
            print(f"{BAD} {stream:<4} backchannel -- {exc}")


def sip_options(server_ip: str, port: int, bind_ip: str, timeout: float = 3.0) -> str:
    """Send one SIP OPTIONS ping; return the response status line, or "" ."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.bind((bind_ip if bind_ip != "0.0.0.0" else "", 0))
        local_ip, local_port = sock.getsockname()
        message = "\r\n".join([
            f"OPTIONS sip:{server_ip} SIP/2.0",
            f"Via: SIP/2.0/UDP {local_ip}:{local_port};"
            f"branch=z9hG4bK{uuid.uuid4().hex[:12]};rport",
            "Max-Forwards: 70",
            f"From: <sip:probe@{local_ip}>;tag={uuid.uuid4().hex[:8]}",
            f"To: <sip:{server_ip}>",
            f"Call-ID: {uuid.uuid4().hex}",
            "CSeq: 1 OPTIONS",
            f"Contact: <sip:probe@{local_ip}:{local_port}>",
            "User-Agent: reolink-sip-bridge-probe",
            "Accept: application/sdp",
            "Content-Length: 0",
            "", "",
        ])
        sock.sendto(message.encode(), (server_ip, port))
        data, _ = sock.recvfrom(65535)
        return data.decode(errors="replace").splitlines()[0]
    except OSError:
        # Timeout, or an ICMP port-unreachable surfacing as ConnectionReset.
        return ""
    finally:
        sock.close()


def probe_sip(cfg: config.Config) -> None:
    heading("SIP (PBX)")
    sip = cfg.sip
    try:
        server_ip = socket.gethostbyname(sip.server)
        print(f"{OK} {sip.server} resolves to {server_ip}")
    except OSError as exc:
        print(f"{BAD} cannot resolve {sip.server}: {exc}")
        return

    # An unauthenticated OPTIONS ping: any response proves a SIP stack is there
    # and that it can reach us back on the port we bound.
    # Try the configured port first, then the other common port: a stock
    # FreePBX/Asterisk install runs chan_pjsip on 5060 and chan_sip on 5160,
    # and only one of them may actually be enabled.
    candidates = [sip.port] + [p for p in (5160, 5060) if p != sip.port]
    answered = []
    for port in candidates:
        reply = sip_options(server_ip, port, sip.bind_ip)
        if reply:
            answered.append(port)
            print(f"{OK} udp/{port} -> {reply}")
        else:
            print(f"{BAD} udp/{port} -> no answer")
    if answered and sip.port not in answered:
        print(f"{BAD} SIP_PORT={sip.port} is silent, but udp/{answered[0]} answers "
              f"-- set SIP_PORT={answered[0]} in .env")
    elif not answered:
        print(f"{BAD} nothing answered; the PBX may drop OPTIONS from unknown "
              f"peers, which is not necessarily fatal for REGISTER")

    if not sip.username or not sip.password:
        print(f"{INFO} SIP_USERNAME / SIP_PASSWORD not set yet (needed from phase 2)")
    else:
        print(f"{INFO} will register as extension {sip.username!r}")
    if not cfg.bridge.ring_target:
        print(f"{INFO} RING_TARGET not set yet (needed from phase 2)")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--doorbell", action="store_true", help="only probe the doorbell")
    parser.add_argument("--sip", action="store_true", help="only probe the PBX")
    parser.add_argument("--json", action="store_true", help="dump raw GetAbility JSON")
    args = parser.parse_args()

    log.setup()
    cfg = config.load()
    both = not (args.doorbell or args.sip)

    probe_connectivity(cfg)
    if both or args.doorbell:
        probe_doorbell_api(cfg)
        probe_rtsp(cfg)
    if both or args.sip:
        probe_sip(cfg)

    if args.json and cfg.doorbell.username:
        heading("Raw GetAbility")
        with ReolinkApi(cfg.doorbell.host, cfg.doorbell.username,
                        cfg.doorbell.password, cfg.doorbell.port) as api:
            print(json.dumps(api.command("GetAbility",
                                         param={"User": {"userName": cfg.doorbell.username}}),
                             indent=2))
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
