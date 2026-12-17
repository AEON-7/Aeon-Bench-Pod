"""Aeon-Bench suite loader and runner integration for aeon-arena-v3-realms."""

from __future__ import annotations

import json
import os
import urllib.request
from pathlib import Path
from typing import Any

from .realms_verifier import (
    verify_audio,
    verify_marble_reachability,
    verify_static_bundle,
    verify_webgl2_browser,
)

TRACK_ID = "aeon-arena-v3-realms"
SUITE_PATH = Path(__file__).resolve().parent.parent / "suites" / "arena_v3_realms.json"


def load_realms_suite() -> dict[str, Any]:
    return json.loads(SUITE_PATH.read_text(encoding="utf-8"))


def list_realm_tasks() -> list[dict[str, Any]]:
    return list(load_realms_suite()["tasks"])


def get_realm_task(task_id: str) -> dict[str, Any]:
    for task in list_realm_tasks():
        if task["id"] == task_id:
            return task
    raise KeyError(f"Unknown realm task_id: {task_id}")


def build_task_prompt(task_id: str) -> str:
    suite = load_realms_suite()
    task = get_realm_task(task_id)
    parts = [
        suite["output_contract"],
        suite["environment_contract"],
        suite["shared_brief"],
        task["prompt"],
    ]
    return "\n\n".join(parts)


def get_realm_audio_config() -> dict[str, Any]:
    suite = load_realms_suite()
    default_cfg = suite["default_audio_engine"]
    url = os.environ.get(default_cfg["env_var"], default_cfg["default_url"]).rstrip("/")
    return {
        "url": url,
        "env_var": default_cfg["env_var"],
        "engine": default_cfg["engine"],
        "model_id": default_cfg["model_id"],
        "revision": default_cfg["revision"],
    }


def probe_realm_audio_service(url: str | None = None, timeout_s: float = 5.0) -> dict[str, Any]:
    target = (url or get_realm_audio_config()["url"]).rstrip("/")
    try:
        with urllib.request.urlopen(f"{target}/health", timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return {"reachable": True, "url": target, "health": data}
    except Exception as exc:
        return {"reachable": False, "url": target, "error": str(exc)}


def score_realm_bundle(
    bundle_dir: Path | str,
    task_id: str | None = None,
    service_log_path: Path | str | None = None,
    run_browser: bool = True,
) -> dict[str, Any]:
    """Run all aeon-arena-v3-realms verifiers and compute the machine score.

    Machine score = 0.25 * Tier A + 0.35 * Tier B + 0.40 * Tier C.
    Unreachable marble POIs scale Tier C by reach_fraction instead of hard-failing.
    Audio is verified separately; missing audio skips audio score cleanly.
    """
    task_checks = get_realm_task(task_id).get("task_checks") if task_id else None

    tier_a = verify_static_bundle(bundle_dir, task_checks=task_checks)
    tier_b = (
        verify_webgl2_browser(bundle_dir)
        if run_browser
        else {"tier": "B", "passed": True, "score": 1.0, "skipped": True, "checks": {}, "errors": []}
    )
    tier_c = verify_marble_reachability(bundle_dir)
    audio = verify_audio(bundle_dir, service_log_path=service_log_path)

    machine_score = round(0.25 * tier_a["score"] + 0.35 * tier_b["score"] + 0.40 * tier_c["score"], 4)
    overall_passed = bool(tier_a["passed"] and tier_b["passed"] and tier_c["passed"] and audio["passed"])

    return {
        "track": TRACK_ID,
        "task_id": task_id,
        "realm_type": tier_a.get("metrics", {}).get("realm_type"),
        "passed": overall_passed,
        "machine_score": machine_score,
        "tier_a": tier_a,
        "tier_b": tier_b,
        "tier_c": tier_c,
        "audio": audio,
    }
