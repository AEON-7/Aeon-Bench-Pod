#!/usr/bin/env python3
"""Persistent HTTP audio generation service backed by ACE Music V1 Flash.

Loads the ACE Music V1 Flash resident workers (vLLM LM + PyTorch DiT + PyTorch audio
decoder) once at startup and serves warm generation requests over HTTP.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import numpy as np
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from acemusic.audio_output import committed_pcm, write_wav
from acemusic.backend import add_model_arguments, worker_commands
from acemusic.host.logging_setup import configure, get_logger
from acemusic.options import validate_options
from acemusic.pipeline import Pipeline
from acemusic.session import Session
from acemusic.timeline import SAMPLE_RATE

log = get_logger("realm-audio-server")

ENGINE_NAME = "ace-music-v1-flash"
MODEL_ID = os.environ.get("ACE_MODEL_ID", "ACE-Music/ACE-Music-V1-Flash")
MODEL_REVISION = os.environ.get("ACE_MODEL_REV", "24af681c")
CODE_VERSION = os.environ.get("ACE_CODE_VERSION", "0.3.1")
MODELS_DIR = Path(os.environ.get("ACE_MODELS_DIR", "/w/models/ace"))
BACKEND = os.environ.get("ACE_BACKEND", "pytorch")
LM_BACKEND = os.environ.get("ACE_LM_BACKEND", "vllm")
WEIGHT_BITS = int(os.environ.get("ACE_BITS", "16"))
OUT_DIR = Path(os.environ.get("ACE_OUT_DIR", "/tmp/realm_audio_out")).resolve()
AUDIT_LOG_PATH = Path(os.environ.get("ACE_AUDIT_LOG", str(OUT_DIR / "audit.jsonl"))).resolve()
MAX_CALLS = int(os.environ.get("ACE_MAX_CALLS", "200"))
MAX_SECONDS = float(os.environ.get("ACE_MAX_SECONDS", "18000"))
SERVER_HOST = os.environ.get("ACE_HOST", "0.0.0.0")
SERVER_PORT = int(os.environ.get("ACE_PORT", "18610"))


class GenerateRequest(BaseModel):
    caption: str = Field(..., min_length=1, max_length=2000)
    lyrics: str = Field(default="", max_length=8000)
    duration_s: float | None = Field(default=None, ge=5.0, le=600.0)
    seed: int | None = Field(default=None, ge=0, le=2147483647)
    loop_crossfade_s: float | None = Field(default=None, ge=0.0, le=15.0)
    format: Literal["mp3", "wav", "ogg"] = Field(default="mp3")
    kind: Literal["music", "instrumental", "ambience"] = Field(default="instrumental")
    return_audio: bool = Field(default=False)


class ServiceState:
    def __init__(self) -> None:
        self.pipeline: Pipeline | None = None
        self.lock = threading.Lock()
        self.ready = False
        self.startup_error: str | None = None
        self.startup_wall_s: float | None = None
        self.calls_used: int = 0
        self.seconds_used: float = 0.0
        self.worker_info: dict[str, Any] = {}

    def start(self) -> None:
        t0 = time.monotonic()
        configure("realm-audio")
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        AUDIT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

        parser = argparse.ArgumentParser(add_help=False)
        add_model_arguments(parser)
        cli_args = [
            "--models", str(MODELS_DIR),
            "--backend", BACKEND,
            "--lm-backend", LM_BACKEND,
            "--bits", str(WEIGHT_BITS),
        ]
        args = parser.parse_args(cli_args)
        commands = worker_commands(args)
        logs_dir = OUT_DIR / "worker_logs"
        logs_dir.mkdir(parents=True, exist_ok=True)

        log.info("Starting persistent ACE Music V1 Flash pipeline (models={}, backend={}, lm={})", MODELS_DIR, BACKEND, LM_BACKEND)
        pipe = Pipeline(commands, logs_dir, staged=False, quiet=True)
        for name in ("lm", "dit", "decoder"):
            worker = pipe.workers.get(name)
            if worker is not None:
                worker.wait_ready()
                self.worker_info[name] = {
                    k: v for k, v in (worker.ready or {}).items()
                    if k in ("backend", "device", "weight_precision", "checkpoint", "max_batch")
                }
        self.pipeline = pipe
        self.startup_wall_s = round(time.monotonic() - t0, 3)
        self.ready = True
        log.success("ACE Music V1 Flash persistent service ready in {:.2f}s", self.startup_wall_s)

    def stop(self) -> None:
        self.ready = False
        if self.pipeline is not None:
            try:
                self.pipeline.close()
            except Exception as exc:
                log.warning("Error closing pipeline: {}", exc)
            self.pipeline = None


STATE = ServiceState()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def apply_loop_crossfade(pcm: np.ndarray, crossfade_s: float, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Apply an equal-power end-to-start crossfade so the loop seam is click-free."""
    n_fade = int(round(crossfade_s * sample_rate))
    if n_fade <= 0 or pcm.shape[0] <= 2 * n_fade:
        return pcm
    head = pcm[:n_fade].astype(np.float64)
    tail = pcm[-n_fade:].astype(np.float64)
    mid = pcm[n_fade:-n_fade].astype(np.float64)
    t = np.linspace(0.0, 0.5 * np.pi, n_fade, endpoint=False, dtype=np.float64)
    fade_in = np.sin(t)[:, None]
    fade_out = np.cos(t)[:, None]
    blended = head * fade_in + tail * fade_out
    out = np.concatenate([blended, mid], axis=0)
    peak = float(np.max(np.abs(out))) if out.size else 0.0
    if peak > 0.99:
        out = out * (0.98 / peak)
    return out.astype(np.float32)


def measure_audio(path: Path) -> dict[str, Any]:
    """Measure duration, sample rate, channels, integrated LUFS, and true peak dBFS via ffprobe/ffmpeg."""
    probe_cmd = [
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=sample_rate,channels,duration:format=duration",
        "-of", "json", str(path),
    ]
    pr = subprocess.run(probe_cmd, capture_output=True, text=True, check=True)
    pdata = json.loads(pr.stdout or "{}")
    stream = (pdata.get("streams") or [{}])[0]
    fmt = pdata.get("format") or {}
    duration_s = float(stream.get("duration") or fmt.get("duration") or 0.0)
    sample_rate_hz = int(stream.get("sample_rate") or SAMPLE_RATE)
    channels = int(stream.get("channels") or 2)

    ebur_cmd = [
        "ffmpeg", "-nostats", "-hide_banner", "-i", str(path),
        "-filter_complex", "ebur128=peak=true", "-f", "null", "-",
    ]
    er = subprocess.run(ebur_cmd, capture_output=True, text=True, check=False)
    stderr = er.stderr or ""
    integrated_lufs: float | None = None
    true_peak_dbfs: float | None = None

    summary_idx = stderr.rfind("Summary:")
    summary_text = stderr[summary_idx:] if summary_idx != -1 else stderr
    m_i = re.search(r"I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", summary_text)
    if m_i:
        integrated_lufs = float(m_i.group(1))
    m_p = re.search(r"Peak:\s*(-?\d+(?:\.\d+)?)\s*dBFS", summary_text)
    if m_p:
        true_peak_dbfs = float(m_p.group(1))

    return {
        "duration_s": round(duration_s, 3),
        "sample_rate_hz": sample_rate_hz,
        "channels": channels,
        "integrated_lufs": integrated_lufs,
        "true_peak_dbfs": true_peak_dbfs,
    }


def transcode_audio(wav_path: Path, target_path: Path, fmt: str) -> None:
    if fmt == "wav":
        if wav_path != target_path:
            shutil.copy2(wav_path, target_path)
        return
    if fmt == "mp3":
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(wav_path), "-ar", str(SAMPLE_RATE), "-ac", "2",
            "-codec:a", "libmp3lame", "-b:a", "192k", str(target_path),
        ]
    elif fmt == "ogg":
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(wav_path), "-ar", str(SAMPLE_RATE), "-ac", "2",
            "-codec:a", "libvorbis", "-q:a", "6", str(target_path),
        ]
    else:
        raise ValueError(f"Unsupported format: {fmt}")
    subprocess.run(cmd, check=True, capture_output=True, text=True)


def append_audit_log(entry: dict[str, Any]) -> None:
    AUDIT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with AUDIT_LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=True) + "\n")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        STATE.start()
    except Exception as exc:
        STATE.startup_error = str(exc)
        log.error("Startup failed: {}", exc)
        raise
    try:
        yield
    finally:
        STATE.stop()


app = FastAPI(title="Aeon-Bench realm-audio (ACE Music V1 Flash)", lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok" if STATE.ready else "loading",
        "ready": STATE.ready,
        "engine": ENGINE_NAME,
        "model_id": MODEL_ID,
        "revision": MODEL_REVISION,
        "code_version": CODE_VERSION,
        "backend": BACKEND,
        "lm_backend": LM_BACKEND,
        "bits": WEIGHT_BITS,
        "startup_wall_s": STATE.startup_wall_s,
        "calls_used": STATE.calls_used,
        "calls_left": max(0, MAX_CALLS - STATE.calls_used),
        "seconds_used": round(STATE.seconds_used, 2),
        "seconds_left": round(max(0.0, MAX_SECONDS - STATE.seconds_used), 2),
        "workers": STATE.worker_info,
        "audit_log": str(AUDIT_LOG_PATH),
    }


@app.get("/info")
@app.get("/status")
def info() -> dict[str, Any]:
    return {
        "engine": ENGINE_NAME,
        "model_id": MODEL_ID,
        "revision": MODEL_REVISION,
        "ready": STATE.ready,
        "supports": ["music", "instrumental", "ambience"],
        "max_duration_s": 600,
        "calls_used": STATE.calls_used,
        "calls_left": max(0, MAX_CALLS - STATE.calls_used),
        "seconds_used": round(STATE.seconds_used, 2),
        "seconds_left": round(max(0.0, MAX_SECONDS - STATE.seconds_used), 2),
    }


@app.get("/log")
def get_log() -> list[dict[str, Any]]:
    if not AUDIT_LOG_PATH.exists():
        return []
    entries: list[dict[str, Any]] = []
    with AUDIT_LOG_PATH.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                entries.append(json.loads(line))
    return entries


@app.get("/files/{request_id}/{filename}")
def get_file(request_id: str, filename: str):
    if "/" in request_id or ".." in request_id or "/" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Invalid file path")
    target = (OUT_DIR / request_id / filename).resolve()
    if not target.exists() or not str(target).startswith(str(OUT_DIR)):
        raise HTTPException(status_code=404, detail="File not found")
    media_type = {
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
        ".ogg": "audio/ogg",
    }.get(target.suffix.lower(), "application/octet-stream")
    return FileResponse(path=str(target), media_type=media_type, filename=filename)


@app.post("/generate")
def generate(req: GenerateRequest):
    if not STATE.ready or STATE.pipeline is None:
        raise HTTPException(status_code=503, detail="ACE Music V1 Flash service is not ready")
    if STATE.calls_used >= MAX_CALLS:
        raise HTTPException(status_code=429, detail="Audio call budget exhausted")
    if STATE.seconds_used >= MAX_SECONDS:
        raise HTTPException(status_code=429, detail="Audio seconds budget exhausted")

    request_id = f"ra_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"
    seed = req.seed if req.seed is not None else random.randint(1, 2147483647)
    req_dir = OUT_DIR / request_id
    req_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.monotonic()
    with STATE.lock:
        try:
            STATE.pipeline.restart_exited()
            options = validate_options(
                dict(
                    caption=req.caption,
                    lyrics=req.lyrics,
                    seed=seed,
                    duration=req.duration_s,
                    abc=False,
                    music=True,
                    score=None,
                    cfg_scale=1,
                    fixed_window=True,
                    streaming=True,
                )
            )
            session = Session(req_dir, options)
            STATE.pipeline.run(session)
            if session.status != "complete":
                err_msg = next(
                    (ev.get("message", "") for ev in reversed(session.events) if ev.get("event") == "error"),
                    session.status,
                )
                raise RuntimeError(f"generation {session.status}: {err_msg}")

            pcm = committed_pcm(session.pcm)
            if not len(pcm):
                raise RuntimeError("empty generated audio")

            raw_wav = req_dir / "raw.wav"
            write_wav(pcm, raw_wav)
            pre_process_sha256 = sha256_file(raw_wav)

            processed_pcm = pcm
            if req.loop_crossfade_s and req.loop_crossfade_s > 0:
                processed_pcm = apply_loop_crossfade(pcm, req.loop_crossfade_s, SAMPLE_RATE)

            final_wav = req_dir / "output.wav"
            if req.loop_crossfade_s and req.loop_crossfade_s > 0:
                write_wav(processed_pcm, final_wav)
            else:
                shutil.copy2(raw_wav, final_wav)

            out_name = f"output.{req.format}"
            out_path = req_dir / out_name
            transcode_audio(final_wav, out_path, req.format)

            metrics = measure_audio(out_path)
            wall_s = round(time.monotonic() - t0, 3)
            out_sha256 = sha256_file(out_path)

            STATE.calls_used += 1
            STATE.seconds_used += float(metrics["duration_s"])

            result = {
                "request_id": request_id,
                "status": "ok",
                "engine": ENGINE_NAME,
                "model_id": MODEL_ID,
                "revision": MODEL_REVISION,
                "kind": req.kind,
                "caption": req.caption,
                "lyrics": req.lyrics,
                "seed": seed,
                "requested_duration_s": req.duration_s,
                "loop_crossfade_s": req.loop_crossfade_s,
                "format": req.format,
                "duration_s": metrics["duration_s"],
                "sample_rate_hz": metrics["sample_rate_hz"],
                "channels": metrics["channels"],
                "integrated_lufs": metrics["integrated_lufs"],
                "true_peak_dbfs": metrics["true_peak_dbfs"],
                "wall_s": wall_s,
                "output_path": str(out_path),
                "download_url": f"/files/{request_id}/{out_name}",
                "sha256": out_sha256,
                "pre_process_sha256": pre_process_sha256,
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            }
            append_audit_log(result)
        except Exception as exc:
            wall_s = round(time.monotonic() - t0, 3)
            STATE.calls_used += 1
            fail_entry = {
                "request_id": request_id,
                "status": "error",
                "error": str(exc),
                "engine": ENGINE_NAME,
                "model_id": MODEL_ID,
                "revision": MODEL_REVISION,
                "kind": req.kind,
                "caption": req.caption,
                "lyrics": req.lyrics,
                "seed": seed,
                "requested_duration_s": req.duration_s,
                "wall_s": wall_s,
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            }
            append_audit_log(fail_entry)
            raise HTTPException(status_code=500, detail=str(exc))

    if req.return_audio:
        media_type = {
            "mp3": "audio/mpeg",
            "wav": "audio/wav",
            "ogg": "audio/ogg",
        }[req.format]
        return FileResponse(
            path=str(out_path),
            media_type=media_type,
            filename=out_name,
            headers={"X-Realm-Audio-Meta": json.dumps(result, ensure_ascii=True)},
        )
    return JSONResponse(content=result)


if __name__ == "__main__":
    uvicorn.run(app, host=SERVER_HOST, port=SERVER_PORT, log_level="info")
