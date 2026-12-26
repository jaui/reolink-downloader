#!/usr/bin/env python3
"""
Liest Bild- und Nachteinstellungen einer Kamera aus (nur lesend) und gibt sie als JSON aus:
GetIsp, GetIrLights, GetImage, GetWhiteLed, GetEnc, GetDevInfo.

    python camsettings.py --camera garage2
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

import keyring
from reolink_aio.api import Host

from clip_common import error_text, read_config

CONFIG_FILE = Path(__file__).resolve().parent / "config.json"
KEYRING_SERVICE = "reolink-downloader"
COMMANDS = ["GetIsp", "GetIrLights", "GetImage", "GetWhiteLed", "GetEnc", "GetDevInfo"]


async def dump(cam: dict, username: str, config_https: bool | None = None) -> None:
    password = keyring.get_password(KEYRING_SERVICE, username)
    if not password:
        sys.exit("Fehler: Kein Passwort gespeichert. Zuerst: python reolink-downloader.py --setup-password")
    host = Host(cam["host"], username, password, use_https=cam.get("use_https", config_https) is True)
    try:
        await host.login()
        for cmd in COMMANDS:
            try:
                res = await host.send([{"cmd": cmd, "action": 1, "param": {"channel": cam.get("channel", 0)}}],
                                      expected_response_type="json")
                print(f"===== {cmd}\n{json.dumps(res, indent=1, ensure_ascii=False)}")
            except Exception as e:
                print(f"===== {cmd}: {error_text(e)}")
    except Exception as e:
        sys.exit(f"Fehler: {error_text(e)}")
    finally:
        try:
            await host.logout()
        except Exception:
            pass


def main():
    p = argparse.ArgumentParser(description="Kameraeinstellungen auslesen (nur lesend)")
    p.add_argument("--camera", required=True, help="Kameraname aus config.json")
    args = p.parse_args()
    config = read_config(CONFIG_FILE)
    cam = next((c for c in config.get("cameras", []) if c["name"] == args.camera), None)
    if cam is None:
        sys.exit(f"Fehler: Kamera '{args.camera}' nicht in config.json")
    asyncio.run(dump(cam, config["username"], config.get("use_https")))


if __name__ == "__main__":
    main()
