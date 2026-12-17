#!/usr/bin/env python3
"""CLI wrapper for the local realm-audio HTTP service (ACE Music V1 Flash).

Reads REALM_AUDIO_URL (default http://127.0.0.1:18610).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

BASE_URL = os.environ.get("REALM_AUDIO_URL", "http://127.0.0.1:18610").rstrip("/")


def http_json(method: str, path: str, payload: dict | None = None, timeout: float = 600.0):
    url = f"{BASE_URL}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise SystemExit(f"realm-audio HTTP {exc.code}: {body}")
    except urllib.error.URLError as exc:
        raise SystemExit(f"realm-audio connection error ({url}): {exc}")


def download_file(path: str, dest: Path, timeout: float = 120.0) -> None:
    url = f"{BASE_URL}{path}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=timeout) as resp, dest.open("wb") as f:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="realm-audio", description="Local realm-audio service CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health")
    sub.add_parser("info")
    sub.add_parser("status")
    sub.add_parser("log")

    gen = sub.add_parser("generate")
    gen.add_argument("--kind", choices=["music", "instrumental", "ambience"], default="instrumental")
    gen.add_argument("--prompt", required=True, help="Caption describing style, instruments, mood, tempo")
    gen.add_argument("--lyrics-file", type=Path, default=None)
    gen.add_argument("--lyrics", default="")
    gen.add_argument("--duration", type=float, default=None, help="Optional seconds; omit for natural ending")
    gen.add_argument("--seed", type=int, default=None)
    gen.add_argument("--loop-crossfade", type=float, default=None, help="Optional equal-power loop crossfade seconds")
    gen.add_argument("--format", choices=["wav", "mp3", "ogg"], default=None)
    gen.add_argument("-o", "--output", type=Path, required=True)

    args = parser.parse_args(argv)

    if args.cmd in ("health", "info", "status", "log"):
        res = http_json("GET", f"/{args.cmd}", timeout=30.0)
        print(json.dumps(res, indent=2, ensure_ascii=True))
        return 0

    if args.cmd == "generate":
        lyrics = args.lyrics
        if args.lyrics_file is not None:
            lyrics = args.lyrics_file.read_text(encoding="utf-8")
        fmt = args.format
        if fmt is None:
            ext = args.output.suffix.lower().lstrip(".")
            fmt = ext if ext in ("wav", "mp3", "ogg") else "wav"

        payload: dict = {
            "caption": args.prompt,
            "lyrics": lyrics,
            "kind": args.kind,
            "format": fmt,
        }
        if args.duration is not None:
            payload["duration_s"] = args.duration
        if args.seed is not None:
            payload["seed"] = args.seed
        if args.loop_crossfade is not None:
            payload["loop_crossfade_s"] = args.loop_crossfade

        meta = http_json("POST", "/generate", payload=payload, timeout=900.0)
        download_file(meta["download_url"], args.output)
        out = {
            "id": meta["request_id"],
            "file": str(args.output),
            "seconds": meta["duration_s"],
            "seed": meta["seed"],
            "engine": meta["engine"],
            "wall_s": meta["wall_s"],
            "integrated_lufs": meta["integrated_lufs"],
            "true_peak_dbfs": meta["true_peak_dbfs"],
            "sha256": meta["sha256"],
        }
        print(json.dumps(out, indent=2, ensure_ascii=True))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
