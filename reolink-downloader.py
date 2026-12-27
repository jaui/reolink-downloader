#!/usr/bin/env python3
"""Reolink Kamera Video-Downloader.

Lädt Aufnahmen von Reolink-Kameras über die lokale API herunter.
Passwörter werden sicher im Windows Credential Manager gespeichert.
"""

import argparse
import asyncio
import signal
import sys
import time
import secrets
from datetime import datetime, timedelta
from pathlib import Path

import aiohttp
import keyring
from reolink_aio.api import Host
from reolink_aio.exceptions import ReolinkError

from clip_common import (LIST_RETRIES, ClipIncomplete, clip_files, disk_full, download_clip, error_text, late_clips_last,
                         list_vods, read_config, remove_old_parts, still_recording, unique_vods)

KEYRING_SERVICE = "reolink-downloader"
SCRIPT_DIR = Path(__file__).parent
CONFIG_PATH = SCRIPT_DIR / "config.json"
RETRIES = 3                 # Versuche je Clip

# Fehler, die nur die betroffene Datei, den Tag oder die Kamera ausfallen lassen
CAMERA_ERRORS = (ReolinkError, aiohttp.ClientError, asyncio.TimeoutError, OSError)

# Globales Flag für sauberes Beenden bei Ctrl+C
_shutdown = False


def load_config() -> dict:
    """Konfiguration aus config.json laden."""
    return read_config(CONFIG_PATH)


def get_credentials(username: str) -> tuple[str, str]:
    """Benutzername und Passwort aus dem Credential Manager laden."""
    password = keyring.get_password(KEYRING_SERVICE, username)
    if password is None:
        print("Kein Passwort gespeichert. Bitte zuerst einrichten mit: --setup-password")
        sys.exit(1)
    return username, password


def setup_password(username: str) -> None:
    """Passwort im Windows Credential Manager speichern."""
    import getpass

    print(f"Passwort für Benutzer '{username}' einrichten.")
    password = getpass.getpass("Passwort eingeben: ")
    password_confirm = getpass.getpass("Passwort bestätigen: ")
    if password != password_confirm:
        print("Fehler: Passwörter stimmen nicht überein.")
        sys.exit(1)
    keyring.set_password(KEYRING_SERVICE, username, password)
    print("Passwort erfolgreich im Windows Credential Manager gespeichert.")


async def connect_camera(
    cam_config: dict,
    username: str,
    password: str,
    stream: str,
) -> tuple[Host, str, str, int]:
    """Verbindung zur Kamera herstellen. Gibt (host, cam_name, host_ip, channel) zurück."""
    host_ip = cam_config["host"]
    cam_name = cam_config["name"]
    channel = cam_config.get("channel", 0)

    host = Host(host_ip, username, password, use_https=cam_config.get("use_https") is True, stream=stream)
    try:
        await host.login()
        await host.get_host_data()
    except BaseException:
        await logout(host)      # der Aufrufer kennt den Host noch nicht
        raise
    return host, cam_name, host_ip, channel


def camera_dir(output_dir: Path, cam_name: str, host_ip: str, stream: str) -> Path:
    """Kameraordner: Main-Stream <name>_<host>, Sub-Stream <name>_sub_<host> (wie fetch_clips.py)."""
    return output_dir / f"{cam_name}{'_sub' if stream == 'sub' else ''}_{host_ip}"


def _day_ranges(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Zeitraum in Tagesblöcke aufteilen (API-Limit: ~200 Ergebnisse pro Abfrage)."""
    ranges = []
    current = start.replace(hour=0, minute=0, second=0, microsecond=0)
    while current <= end:
        day_start = max(current, start)
        day_end = min(current.replace(hour=23, minute=59, second=59), end)
        ranges.append((day_start, day_end))
        current += timedelta(days=1)
    return ranges


async def logout(host: Host) -> None:
    """Abmelden; ein Fehler dabei darf das Ergebnis nicht überdecken."""
    try:
        await host.logout()
    except Exception as e:
        print(f"  Hinweis: Abmelden fehlgeschlagen ({error_text(e)})")


async def query_days(
    host: Host,
    channel: int,
    day_ranges: list[tuple[datetime, datetime]],
    stream: str | None,
    problems: list[str],
    cam_name: str,
    progress: bool,
    uncertain: set | None = None,
) -> list:
    """Aufnahmen tagesweise abfragen (API-Limit: ~200 Ergebnisse pro Abfrage).

    Nicht abfragbare Tage werden gemeldet und in problems vermerkt."""
    vods = []
    ok = True
    for i, (d_start, d_end) in enumerate(day_ranges):
        if _shutdown:
            break
        try:
            # Ist die Kamera schon am Vortag ausgefallen, nicht jeden weiteren Tag mehrfach versuchen
            found, problem = await list_vods(host, channel, d_start, d_end, stream, LIST_RETRIES if ok else 1)
            vods.extend(found)
            ok = True
            if problem:
                if uncertain is not None:
                    uncertain.update(v.start_time.date() for v in found)
                print(f"  WARNUNG: {d_start:%Y-%m-%d}: {problem}")
                problems.append(f"{cam_name}: {d_start:%Y-%m-%d} {problem}")
        except CAMERA_ERRORS as e:
            ok = False
            print(f"  FEHLER: {d_start:%Y-%m-%d} konnte nicht abgefragt werden: {error_text(e)}")
            problems.append(f"{cam_name}: {d_start:%Y-%m-%d} nicht abgefragt")
        # Fortschritt anzeigen
        if progress and ((i + 1) % 30 == 0 or i == len(day_ranges) - 1):
            print(f"  Suche... {i + 1}/{len(day_ranges)} Tage, {len(vods)} Aufnahme(n) bisher")
    return unique_vods(vods)


async def list_camera(
    cam_config: dict,
    username: str,
    password: str,
    start: datetime,
    end: datetime,
    stream: str,
    problems: list[str] | None = None,
) -> None:
    """Aufnahmen einer Kamera auflisten. Nicht abfragbare Tage landen in problems."""
    from collections import defaultdict

    problems = problems if problems is not None else []
    host = None
    try:
        host, cam_name, host_ip, channel = await connect_camera(cam_config, username, password, stream)

        print(f"\n{'='*60}")
        print(f"Kamera: {cam_name} ({host_ip})")
        print(f"Zeitraum: {start.strftime('%Y-%m-%d %H:%M')} bis {end.strftime('%Y-%m-%d %H:%M')}")
        print(f"{'='*60}")

        # Beide Stream-Typen prüfen falls im gewählten nichts gefunden wird
        day_ranges = _day_ranges(start, end)
        failed_before = len(problems)
        all_vod_files = await query_days(host, channel, day_ranges, None, problems, cam_name, progress=True)

        # Falls nichts gefunden, anderen Stream-Typ versuchen
        if not all_vod_files and not _shutdown and len(problems) - failed_before < len(day_ranges):
            alt_stream = "sub" if stream == "main" else "main"
            print(f"  Keine Aufnahmen im '{stream}'-Stream. Versuche '{alt_stream}'...")
            all_vod_files = await query_days(
                host, channel, day_ranges, alt_stream, problems, cam_name, progress=False,
            )

        if _shutdown:
            print("  Abbruch durch Benutzer, Liste unvollständig.")
        if not all_vod_files:
            print("  Keine Aufnahmen gefunden.")
            return

        total_size = 0
        total_duration = timedelta()

        if len(all_vod_files) > 100:
            # Bei vielen Aufnahmen: Statistik pro Tag
            days: dict[str, dict] = defaultdict(lambda: {"count": 0, "size": 0, "duration": timedelta()})

            for vod_file in all_vod_files:
                day = vod_file.start_time.strftime("%Y-%m-%d")
                days[day]["count"] += 1
                days[day]["size"] += vod_file.size
                days[day]["duration"] += vod_file.duration
                total_size += vod_file.size
                total_duration += vod_file.duration

            print(f"\n  {'Datum':<12} {'Anzahl':>7} {'Dauer':>10} {'Größe':>10}")
            print(f"  {'-'*12} {'-'*7} {'-'*10} {'-'*10}")
            for day in sorted(days):
                d = days[day]
                print(
                    f"  {day:<12} {d['count']:>7} "
                    f"{d['duration'].total_seconds() / 60:>8.1f} m "
                    f"{d['size'] / (1024 * 1024):>8.1f} MB"
                )
        else:
            # Bei wenigen Aufnahmen: Einzelauflistung
            for vod_file in all_vod_files:
                size_mb = vod_file.size / (1024 * 1024)
                duration = vod_file.duration
                total_size += vod_file.size
                total_duration += duration
                print(
                    f"  {vod_file.start_time.strftime('%Y-%m-%d %H:%M:%S')} - "
                    f"{vod_file.end_time.strftime('%H:%M:%S')}  "
                    f"{duration.total_seconds() / 60:5.1f} Min  "
                    f"{size_mb:7.1f} MB  "
                    f"{vod_file.file_name}"
                )

        print(f"\n  Gesamt: {len(all_vod_files)} Aufnahme(n), "
              f"{total_duration.total_seconds() / 60:.1f} Min, "
              f"{total_size / (1024 * 1024):.1f} MB")

    except CAMERA_ERRORS as e:
        print(f"  Fehler bei Kamera {cam_config['name']}: {error_text(e)}")
        problems.append(f"{cam_config['name']}: {error_text(e)}")
    finally:
        if host:
            await logout(host)


async def download_camera(
    cam_config: dict,
    username: str,
    password: str,
    start: datetime,
    end: datetime,
    output_dir: Path,
    stream: str,
    force: bool = False,
    problems: list[str] | None = None,
) -> int:
    """Aufnahmen einer Kamera herunterladen. Gibt Anzahl heruntergeladener Dateien zurück.

    Nicht abfragbare Tage und fehlgeschlagene Dateien landen in problems."""
    problems = problems if problems is not None else []
    host = None
    downloaded = 0

    try:
        host, cam_name, host_ip, channel = await connect_camera(cam_config, username, password, stream)

        print(f"\n{'='*60}")
        print(f"Kamera: {cam_name} ({host_ip})")
        print(f"Zeitraum: {start.strftime('%Y-%m-%d %H:%M')} bis {end.strftime('%Y-%m-%d %H:%M')}")
        print(f"{'='*60}")

        day_ranges = _day_ranges(start, end)
        uncertain = set()
        all_vod_files = await query_days(
            host, channel, day_ranges, None, problems, cam_name, progress=len(day_ranges) > 1, uncertain=uncertain,
        )

        if not all_vod_files:
            print("  Keine Aufnahmen im angegebenen Zeitraum gefunden.")
            return 0

        total_size = sum(v.size for v in all_vod_files if v.size)
        total_size_mb = total_size / (1024 * 1024)
        print(f"  {len(all_vod_files)} Aufnahme(n) gefunden ({total_size_mb:.1f} MB gesamt).")

        skipped = 0
        recording = 0
        skipped_bytes = 0
        actual_dl_bytes = 0
        dl_start_time = None

        target = camera_dir(output_dir, cam_name, host_ip, stream)
        remove_old_parts(target)

        async def list_again(day):
            start = datetime(day.year, day.month, day.day)
            return await list_vods(host, channel, start, start.replace(hour=23, minute=59, second=59))

        idx = 0
        files = clip_files(all_vod_files, target, f"{stream}:{channel}", uncertain=uncertain)
        async for vod_file, filepath in late_clips_last(files, list_again, lambda: _shutdown):
            if filepath is None:
                problems.append(f"{cam_name}: Nachabfrage für {vod_file.start_time} fehlgeschlagen")
                continue
            idx += 1
            if _shutdown:
                print("\n  Abbruch durch Benutzer.")
                break

            cam_dir, filename = filepath.parent, filepath.name
            cam_dir.mkdir(parents=True, exist_ok=True)

            if still_recording(vod_file.end_time):
                recording += 1
                problems.append(f"{cam_name}: {filename} wird noch aufgenommen, nicht geladen")
                continue

            # Kleiner als auf der Kamera = Teilclip aus einem früheren Lauf -> neu laden
            local_size = filepath.stat().st_size if filepath.exists() else None
            if local_size and local_size >= (vod_file.size or 0) and not force:
                skipped += 1
                skipped_bytes += vod_file.size if vod_file.size else 0
                continue

            size_mb = vod_file.size / (1024 * 1024) if vod_file.size else 0
            done_bytes = skipped_bytes + actual_dl_bytes
            progress_pct = done_bytes / total_size * 100 if total_size else 0

            # ETA nur auf tatsächlich heruntergeladene Bytes basieren
            if dl_start_time is None:
                dl_start_time = time.monotonic()
            elapsed = time.monotonic() - dl_start_time
            if downloaded > 0 and elapsed > 1:
                speed_bps = actual_dl_bytes / elapsed
                remaining_bytes = total_size - done_bytes
                eta_sec = remaining_bytes / speed_bps if speed_bps > 0 else 0
                if eta_sec >= 3600:
                    eta_str = f"{eta_sec / 3600:.1f}h"
                elif eta_sec >= 60:
                    eta_str = f"{eta_sec / 60:.0f}m"
                else:
                    eta_str = f"{eta_sec:.0f}s"
                speed_mb = speed_bps / (1024 * 1024)
                eta_info = f" [{speed_mb:.1f} MB/s, ETA {eta_str}]"
            else:
                eta_info = ""

            print(
                f"  [{idx}/{len(all_vod_files)} {progress_pct:.0f}%]{eta_info} "
                f"{filename} ({size_mb:.1f} MB)...",
                end="",
                flush=True,
            )

            # Zufälliger Name: zwei Läufe dürfen sich nicht in dieselbe Zwischendatei schreiben
            temp_path = filepath.with_name(f"{filename}.{secrets.token_hex(4)}.part")
            try:
                await download_clip(host, vod_file, filepath, temp_path, RETRIES, lambda: _shutdown,
                                    on_retry=lambda e: print(f" Wiederholung ({error_text(e)})...", end="", flush=True))
                downloaded += 1
                actual_dl_bytes += vod_file.size if vod_file.size else 0
                print(" OK")
            except CAMERA_ERRORS as e:
                print(f" FEHLER: {error_text(e)}")
                problems.append(f"{cam_name}: {filename} "
                                + ("unvollständig geladen" if isinstance(e, ClipIncomplete) else "nicht geladen"))
                if disk_full(e):
                    print("  Datenträger voll, weitere Downloads dieser Kamera werden ausgelassen.")
                    problems.append(f"{cam_name}: abgebrochen, Datenträger voll")
                    break

        if skipped > 0:
            print(f"  {skipped} Datei(en) übersprungen (existieren bereits).")
        if recording > 0:
            print(f"  {recording} Aufnahme(n) ausgelassen (werden noch aufgenommen), bitte später erneut starten.")

    except CAMERA_ERRORS as e:
        print(f"  Fehler bei Kamera {cam_config['name']}: {error_text(e)}")
        problems.append(f"{cam_config['name']}: {error_text(e)}")
    finally:
        if host:
            await logout(host)

    return downloaded


def report_problems(problems: list[str]) -> int:
    """Fehler am Ende gesammelt nennen. Rückgabecode: 1, wenn etwas fehlt."""
    if not problems:
        return 0
    print(f"ACHTUNG: unvollständig, {len(problems)} Problem(e):")
    for p in problems:
        print(f"  - {p}")
    return 1


async def main_async(args: argparse.Namespace) -> int:
    """Hauptlogik (async). Gibt den Rückgabecode zurück."""
    config = load_config()
    username = config.get("username", "admin")

    if args.setup_password:
        setup_password(username)
        return 0

    username, password = get_credentials(username)

    # Zeitraum bestimmen
    if args.date:
        start_date = datetime.strptime(args.date, "%Y-%m-%d")
        start = start_date.replace(hour=0, minute=0, second=0)
        end = start_date.replace(hour=23, minute=59, second=59)
    elif args.start and args.end:
        start = datetime.strptime(args.start, "%Y-%m-%d").replace(hour=0, minute=0, second=0)
        end = datetime.strptime(args.end, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
    elif args.list:
        # --list ohne Datum: letzte 90 Tage
        end = datetime.now().replace(hour=23, minute=59, second=59, microsecond=0)
        start = (end - timedelta(days=90)).replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        # Standard: gestern
        yesterday = datetime.now() - timedelta(days=1)
        start = yesterday.replace(hour=0, minute=0, second=0, microsecond=0)
        end = yesterday.replace(hour=23, minute=59, second=59, microsecond=0)

    output_dir = Path(args.output) if args.output else SCRIPT_DIR / config.get("output_dir", "downloads")
    output_dir.mkdir(parents=True, exist_ok=True)

    stream = config.get("stream", "main")

    # Kameras filtern
    cameras = [{"use_https": config.get("use_https"), **c} for c in config["cameras"]]
    if args.camera:
        cameras = [c for c in cameras if c["name"] == args.camera or c["host"] == args.camera]
        if not cameras:
            print(f"Fehler: Kamera '{args.camera}' nicht in config.json gefunden.")
            sys.exit(1)

    problems: list[str] = []
    if args.list:
        for cam in cameras:
            if _shutdown:
                break
            try:
                await list_camera(cam, username, password, start, end, stream, problems)
            except Exception as e:
                problems.append(f"{cam['name']}: abgebrochen, {error_text(e)}")
        return max(report_problems(problems), int(_shutdown))

    # Geräte parallel; Kanäle desselben Geräts (NVR) nacheinander, es erlaubt evtl. nur einen Download gleichzeitig
    devices: dict[str, list[dict]] = {}
    for cam in cameras:
        devices.setdefault(cam["host"].lower(), []).append(cam)

    async def dl_device(cams: list[dict]) -> int:
        count = 0
        for cam in cams:
            if _shutdown:
                break
            try:
                count += await download_camera(cam, username, password, start, end, output_dir, stream, args.force, problems)
            except Exception as e:      # darf die anderen Kameras nicht abbrechen
                problems.append(f"{cam['name']}: abgebrochen, {error_text(e)}")
        return count

    total_downloaded = sum(await asyncio.gather(*map(dl_device, devices.values())))

    if _shutdown:
        print(f"\nAbgebrochen. {total_downloaded} Datei(en) heruntergeladen nach: {output_dir}")
    else:
        print(f"\n{'Beendet:' if problems else 'Fertig!'} {total_downloaded} Datei(en) heruntergeladen nach: {output_dir}")
    return max(report_problems(problems), int(_shutdown))


def handle_sigint(_sig, _frame) -> None:
    """Erstes Ctrl+C: geordnet beenden. Zweites: sofort."""
    global _shutdown
    if _shutdown:
        sys.exit(1)
    _shutdown = True
    print("\n\nCtrl+C erkannt - beende nach aktuellem Download (nochmal Ctrl+C = sofort)...", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Reolink Kamera Video-Downloader",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Beispiele:
  %(prog)s --setup-password          Passwort einrichten
  %(prog)s                           Aufnahmen von gestern herunterladen
  %(prog)s -d 2026-03-07             Aufnahmen eines bestimmten Tages
  %(prog)s --from 2026-03-01 --to 2026-03-07   Zeitraum
  %(prog)s -l -d 2026-03-08            Aufnahmen auflisten
  %(prog)s --camera cam1             Nur eine Kamera
        """,
    )
    parser.add_argument(
        "-l", "--list",
        action="store_true",
        help="Aufnahmen nur auflisten, nicht herunterladen",
    )
    parser.add_argument(
        "--setup-password",
        action="store_true",
        help="Passwort im Windows Credential Manager speichern",
    )
    parser.add_argument(
        "-d", "--date",
        help="Datum der Aufnahmen (Format: YYYY-MM-DD)",
    )
    parser.add_argument(
        "--from", dest="start",
        help="Startdatum (Format: YYYY-MM-DD)",
    )
    parser.add_argument(
        "--to", dest="end",
        help="Enddatum (Format: YYYY-MM-DD)",
    )
    parser.add_argument(
        "--camera",
        help="Nur bestimmte Kamera (Name oder IP)",
    )
    parser.add_argument(
        "-o", "--output",
        help="Ausgabeverzeichnis (Standard: downloads/)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Existierende Dateien überschreiben",
    )

    args = parser.parse_args()

    if args.start and not args.end or args.end and not args.start:
        parser.error("--from und --to müssen zusammen angegeben werden.")

    signal.signal(signal.SIGINT, handle_sigint)
    sys.exit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
