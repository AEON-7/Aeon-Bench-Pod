"""Verifiers for the aeon-arena-v3-realms benchmark track.

Implements:
1. Schema & static-bundle verifier (aeon-realm/1, island edge band, interior ground_level_m,
   zero external URLs, no three.js, glTF 2.0 header check, 513x513 height/mask checks).
2. Marble POI reachability & explorability verifier (0.5 m radius sphere, nav graph & solid
   proxy clearance; unreachable POIs scale Tier C score by reach_fraction instead of failing).
3. Audio verifier (ffprobe/ffmpeg ebur128 LUFS -30 to -14, true peak <= -1 dBFS, loop seam
   check, zone coverage, realm-audio audit log match; missing audio skips cleanly).
4. Headless Chromium WebGL2 smoke verifier (pure-stdlib CDP client, offline request check,
   zero console/page errors, non-blank WebGL2 canvas frame check, __AEON__.api probes).
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import http.server
import io
import json
import math
import os
import re
import shutil
import socket
import socketserver
import struct
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import numpy as np

GRID_SIZE = 513
GRID_STEP_M = 8.0
HEIGHT_BYTES = GRID_SIZE * GRID_SIZE * 4
MASK_BYTES = GRID_SIZE * GRID_SIZE * 4
MAX_BUNDLE_BYTES = 48 * 1024 * 1024

EXTERNAL_URL_RE = re.compile(r"""(?:https?://|wss?://|(?<![:\w])//(?:cdn|unpkg|cdnjs|jsdelivr|esm\.sh|fonts\.googleapis))""", re.IGNORECASE)
THREEJS_RE = re.compile(r"""(?:\bthree(?:\.min|\.module)?\.js\b|\bfrom\s+['"]three['"]|\bTHREE\.\w+)""")

TEXT_SCAN_EXTS = {".html", ".htm", ".js", ".mjs", ".css", ".json", ".svg", ".glsl", ".vert", ".frag", ".wgsl"}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def load_heightfield(path: Path) -> np.ndarray:
    raw = path.read_bytes()
    if len(raw) != HEIGHT_BYTES:
        raise ValueError(f"height.f32 size {len(raw)} != expected {HEIGHT_BYTES}")
    arr = np.frombuffer(raw, dtype="<f4").reshape((GRID_SIZE, GRID_SIZE))
    return arr


def height_at(heights: np.ndarray, x: float, z: float, footprint_m: float = 4096.0) -> float:
    """Bilinear height lookup on the 513x513 grid over the 4096 m square centred at origin."""
    half = 2048.0
    gx = (x + half) / GRID_STEP_M
    gz = (z + half) / GRID_STEP_M
    gx = max(0.0, min(float(GRID_SIZE - 1), gx))
    gz = max(0.0, min(float(GRID_SIZE - 1), gz))
    x0 = int(math.floor(gx))
    z0 = int(math.floor(gz))
    x1 = min(GRID_SIZE - 1, x0 + 1)
    z1 = min(GRID_SIZE - 1, z0 + 1)
    tx = gx - x0
    tz = gz - z0
    h00 = float(heights[z0, x0])
    h10 = float(heights[z0, x1])
    h01 = float(heights[z1, x0])
    h11 = float(heights[z1, x1])
    h0 = h00 * (1.0 - tx) + h10 * tx
    h1 = h01 * (1.0 - tx) + h11 * tx
    return h0 * (1.0 - tz) + h1 * tz


def surface_height_at(heights: np.ndarray, proxies: list[dict[str, Any]], x: float, z: float, ref_y: float | None = None) -> float:
    """Supporting surface height at (x, z), accounting for heightfield and floor_patch proxies."""
    h = height_at(heights, x, z)
    candidates = [h]
    for p in proxies:
        if p.get("type") != "floor_patch":
            continue
        center = p.get("center") or [0.0, 0.0, 0.0]
        size = p.get("size") or p.get("extents") or [0.0, 0.0, 0.0]
        hx = abs(float(size[0])) * 0.5
        hz = abs(float(size[2])) * 0.5
        if abs(x - float(center[0])) <= hx and abs(z - float(center[2])) <= hz:
            top_y = float(p.get("y", float(center[1]) + abs(float(size[1])) * 0.5))
            candidates.append(top_y)
    if ref_y is not None:
        return min(candidates, key=lambda v: abs(v - ref_y))
    return max(candidates)


def validate_glb_basic(path: Path) -> tuple[bool, dict[str, Any], list[str]]:
    errors: list[str] = []
    meta: dict[str, Any] = {}
    data = path.read_bytes()
    if len(data) < 20:
        return False, meta, ["scene.glb too small (< 20 bytes)"]
    magic, version, length = struct.unpack_from("<4sII", data, 0)
    if magic != b"glTF":
        errors.append(f"scene.glb invalid magic: {magic!r}")
    if version != 2:
        errors.append(f"scene.glb unsupported glTF version: {version}")
    if length != len(data):
        errors.append(f"scene.glb header length {length} != file size {len(data)}")
    if errors:
        return False, meta, errors

    chunk_len, chunk_type = struct.unpack_from("<I4s", data, 12)
    if chunk_type != b"JSON":
        return False, meta, [f"scene.glb first chunk is not JSON: {chunk_type!r}"]
    try:
        gltf = json.loads(data[20:20 + chunk_len].decode("utf-8"))
    except Exception as exc:
        return False, meta, [f"scene.glb JSON parse error: {exc}"]

    meshes = gltf.get("meshes") or []
    accessors = gltf.get("accessors") or []
    primitives = sum(len(m.get("primitives") or []) for m in meshes)
    if not meshes or primitives == 0:
        errors.append("scene.glb contains no meshes or primitives")

    meta["meshes"] = len(meshes)
    meta["primitives"] = primitives
    meta["accessors"] = len(accessors)
    meta["bytes"] = len(data)
    return len(errors) == 0, meta, errors


def verify_static_bundle(bundle_dir: Path | str, task_checks: dict[str, Any] | None = None) -> dict[str, Any]:
    """Tier A: Schema, terrain, glTF, offline/no-three.js, and static bundle verifier."""
    root = Path(bundle_dir).resolve()
    arena = root / "arena"
    realm_dir = arena / "realm"
    errors: list[str] = []
    warnings: list[str] = []
    checks: dict[str, bool] = {}
    metrics: dict[str, Any] = {}

    required_files = [
        arena / "index.html",
        realm_dir / "realm.json",
        realm_dir / "scene.glb",
        realm_dir / "terrain" / "height.f32",
        realm_dir / "terrain" / "material_mask.rgba",
        realm_dir / "collision.json",
        realm_dir / "nav.json",
        realm_dir / "lighting.json",
        root / "REPORT.md",
    ]
    missing = [str(p.relative_to(root)) for p in required_files if not p.exists()]
    checks["required_files_present"] = len(missing) == 0
    if missing:
        errors.append(f"Missing required files: {', '.join(missing)}")

    # Bundle size check
    total_bytes = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    metrics["bundle_bytes"] = total_bytes
    checks["bundle_size_ok"] = total_bytes <= MAX_BUNDLE_BYTES
    if not checks["bundle_size_ok"]:
        errors.append(f"Bundle size {total_bytes} exceeds 48 MB limit")

    # realm.json validation
    realm: dict[str, Any] = {}
    realm_path = realm_dir / "realm.json"
    if realm_path.exists():
        try:
            realm = json.loads(realm_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"realm.json parse error: {exc}")

    realm_type = realm.get("realm_type")
    metrics["realm_type"] = realm_type
    footprint = realm.get("footprint_m")

    schema_ok = True
    if realm.get("schema") != "aeon-realm/1":
        schema_ok = False
        errors.append(f"realm.json schema must be 'aeon-realm/1', got {realm.get('schema')!r}")
    if realm.get("track") != "aeon-arena-v3-realms":
        schema_ok = False
        errors.append(f"realm.json track must be 'aeon-arena-v3-realms', got {realm.get('track')!r}")
    if realm_type not in ("island", "interior"):
        schema_ok = False
        errors.append(f"realm.json realm_type must be 'island' or 'interior', got {realm_type!r}")
    if realm.get("units") != "m" or realm.get("up") != "Y" or realm.get("handedness") != "right":
        schema_ok = False
        errors.append("realm.json coordinate contract must be units='m', up='Y', handedness='right'")
    if not isinstance(footprint, (int, float)) or not (512 <= float(footprint) <= 4096):
        schema_ok = False
        errors.append(f"realm.json footprint_m must be in [512, 4096], got {footprint!r}")
        footprint_val = 4096.0
    else:
        footprint_val = float(footprint)

    hero_vps = realm.get("hero_viewpoints")
    if not isinstance(hero_vps, list) or len(hero_vps) < 6:
        schema_ok = False
        errors.append(f"realm.json requires >= 6 hero_viewpoints, got {len(hero_vps) if isinstance(hero_vps, list) else 0}")

    spawn = (realm.get("spawn") or {}).get("position")
    if not (isinstance(spawn, list) and len(spawn) == 3 and all(isinstance(v, (int, float)) and math.isfinite(v) for v in spawn)):
        schema_ok = False
        errors.append("realm.json spawn.position must be 3 finite numbers")
    else:
        half_fp = footprint_val * 0.5
        if abs(float(spawn[0])) > half_fp or abs(float(spawn[2])) > half_fp:
            schema_ok = False
            errors.append(f"spawn.position {spawn} lies outside footprint_m={footprint_val}")

    marble_cfg = realm.get("marble") or {}
    marble_r = marble_cfg.get("radius_m", 0.5)
    if not isinstance(marble_r, (int, float)) or abs(float(marble_r) - 0.5) > 0.01:
        schema_ok = False
        errors.append(f"realm.json marble.radius_m must be 0.5 +/- 0.01, got {marble_r!r}")

    if realm_type == "island":
        b = realm.get("boundary") or {}
        if b.get("edge_height_m") != -74 or b.get("band_m") != 64:
            schema_ok = False
            errors.append(f"island boundary must declare edge_height_m=-74 and band_m=64, got {b!r}")
    elif realm_type == "interior":
        gl = realm.get("ground_level_m")
        if not isinstance(gl, (int, float)) or not math.isfinite(float(gl)):
            schema_ok = False
            errors.append(f"interior must declare finite ground_level_m, got {gl!r}")

    checks["realm_schema_ok"] = schema_ok

    # Collision & nav JSON parse
    collision_data: dict[str, Any] = {}
    col_path = realm_dir / "collision.json"
    col_ok = False
    if col_path.exists():
        try:
            collision_data = json.loads(col_path.read_text(encoding="utf-8"))
            col_ok = isinstance(collision_data.get("proxies"), list)
        except Exception as exc:
            errors.append(f"collision.json parse error: {exc}")
    checks["collision_json_ok"] = col_ok
    if not col_ok and col_path.exists():
        errors.append("collision.json must contain a 'proxies' list")

    nav_path = realm_dir / "nav.json"
    nav_ok = False
    if nav_path.exists():
        try:
            nav_data = json.loads(nav_path.read_text(encoding="utf-8"))
            nav_ok = (
                isinstance(nav_data.get("nodes"), list)
                and isinstance(nav_data.get("edges"), list)
                and isinstance(nav_data.get("spawn"), int)
                and isinstance(nav_data.get("points_of_interest"), list)
            )
        except Exception as exc:
            errors.append(f"nav.json parse error: {exc}")
    checks["nav_json_ok"] = nav_ok
    if not nav_ok and nav_path.exists():
        errors.append("nav.json missing required keys (nodes, edges, spawn, points_of_interest)")

    # Heightfield & material mask checks
    hf_path = realm_dir / "terrain" / "height.f32"
    mask_path = realm_dir / "terrain" / "material_mask.rgba"
    hf_ok = False
    edge_ok = True
    if hf_path.exists():
        try:
            heights = load_heightfield(hf_path)
            finite = bool(np.all(np.isfinite(heights)))
            if not finite:
                errors.append("height.f32 contains non-finite values")
            else:
                hf_ok = True
                h_min = float(np.min(heights))
                h_max = float(np.max(heights))
                metrics["height_min_m"] = round(h_min, 3)
                metrics["height_max_m"] = round(h_max, 3)
                metrics["height_relief_m"] = round(h_max - h_min, 3)

                if realm_type == "island":
                    edges = np.concatenate([heights[0, :], heights[-1, :], heights[:, 0], heights[:, -1]])
                    max_edge_dev = float(np.max(np.abs(edges - (-74.0))))
                    edge_steps = [
                        float(np.max(np.abs(np.diff(heights[0, :])))),
                        float(np.max(np.abs(np.diff(heights[-1, :])))),
                        float(np.max(np.abs(np.diff(heights[:, 0])))),
                        float(np.max(np.abs(np.diff(heights[:, -1])))),
                    ]
                    max_edge_step = max(edge_steps)
                    # Check smooth transition across outer 64 m band (8 grid cells at 8 m)
                    band_cells = 8
                    band_diffs = [
                        float(np.max(np.abs(np.diff(heights[:band_cells + 1, :], axis=0)))),
                        float(np.max(np.abs(np.diff(heights[-band_cells - 1:, :], axis=0)))),
                        float(np.max(np.abs(np.diff(heights[:, :band_cells + 1], axis=1)))),
                        float(np.max(np.abs(np.diff(heights[:, -band_cells - 1:], axis=1)))),
                    ]
                    max_band_step = max(band_diffs)
                    metrics["island_edge_max_dev_m"] = round(max_edge_dev, 3)
                    metrics["island_edge_max_step_m"] = round(max_edge_step, 3)
                    metrics["island_band_max_step_m"] = round(max_band_step, 3)
                    if max_edge_dev > 2.0:
                        edge_ok = False
                        errors.append(f"island outer edge deviates {max_edge_dev:.2f} m from -74 m (limit 2.0 m)")
                    if max_edge_step > 3.0:
                        edge_ok = False
                        errors.append(f"island outer edge adjacent step {max_edge_step:.2f} m > 3.0 m cliff limit")
                    if max_band_step > 20.0:
                        edge_ok = False
                        errors.append(f"island outer 64 m band has steep cliff step {max_band_step:.2f} m per 8 m cell")
                elif realm_type == "interior" and isinstance(spawn, list) and len(spawn) == 3:
                    gl = float(realm.get("ground_level_m", 0.0))
                    proxies = collision_data.get("proxies") or []
                    sup_h = surface_height_at(heights, proxies, float(spawn[0]), float(spawn[2]), ref_y=gl)
                    metrics["interior_spawn_surface_m"] = round(sup_h, 3)
                    metrics["interior_edge_band_skipped"] = True
                    if abs(sup_h - gl) > 1.0:
                        edge_ok = False
                        errors.append(f"interior spawn surface {sup_h:.2f} m disagrees with ground_level_m={gl:.2f} m")

                if task_checks and "min_relief_m" in task_checks:
                    req_relief = float(task_checks["min_relief_m"])
                    if (h_max - h_min) < req_relief:
                        errors.append(f"heightfield relief {h_max - h_min:.1f} m < required {req_relief:.1f} m")
                        checks["task_relief_ok"] = False
                    else:
                        checks["task_relief_ok"] = True
        except Exception as exc:
            errors.append(f"height.f32 error: {exc}")
    checks["heightfield_ok"] = hf_ok
    checks["boundary_or_ground_ok"] = edge_ok

    mask_ok = mask_path.exists() and mask_path.stat().st_size == MASK_BYTES
    checks["material_mask_ok"] = mask_ok
    if mask_path.exists() and not mask_ok:
        errors.append(f"material_mask.rgba size {mask_path.stat().st_size} != expected {MASK_BYTES}")

    # glTF 2.0 check
    glb_path = realm_dir / "scene.glb"
    glb_ok = False
    if glb_path.exists():
        glb_ok, glb_meta, glb_errs = validate_glb_basic(glb_path)
        metrics["glb"] = glb_meta
        errors.extend(glb_errs)
    checks["scene_glb_ok"] = glb_ok

    # Offline & plain-WebGL2 (no external URLs, no three.js) scan across arena/**
    external_hits: list[str] = []
    three_hits: list[str] = []
    if arena.exists():
        for p in arena.rglob("*"):
            if not p.is_file() or p.suffix.lower() not in TEXT_SCAN_EXTS:
                continue
            try:
                txt = p.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            rel = str(p.relative_to(root))
            for m in EXTERNAL_URL_RE.finditer(txt):
                external_hits.append(f"{rel}: {m.group(0)}")
                break
            for m in THREEJS_RE.finditer(txt):
                three_hits.append(f"{rel}: {m.group(0)}")
                break

    checks["zero_external_urls"] = len(external_hits) == 0
    checks["no_threejs"] = len(three_hits) == 0
    if external_hits:
        errors.append(f"External URLs found in arena/**: {'; '.join(external_hits)}")
    if three_hits:
        errors.append(f"three.js usage forbidden (plain WebGL2 only): {'; '.join(three_hits)}")

    passed_count = sum(1 for v in checks.values() if v)
    score = round(passed_count / max(1, len(checks)), 4)
    return {
        "tier": "A",
        "passed": len(errors) == 0,
        "score": score if len(errors) == 0 else round(score * 0.5, 4),
        "checks": checks,
        "metrics": metrics,
        "errors": errors,
        "warnings": warnings,
    }


def _point_clearance_proxy(pt: np.ndarray, proxy: dict[str, Any]) -> float:
    """Signed distance from point pt (x,y,z) to surface of a solid proxy (>0 outside, <0 inside)."""
    ptype = proxy.get("type")
    center = np.array(proxy.get("center") or [0.0, 0.0, 0.0], dtype=np.float64)
    if ptype == "box":
        size = np.array(proxy.get("size") or [1.0, 1.0, 1.0], dtype=np.float64)
        half = np.abs(size) * 0.5
        d = np.abs(pt - center) - half
        outside = float(np.linalg.norm(np.maximum(d, 0.0)))
        inside = float(min(max(d[0], d[1], d[2]), 0.0))
        return outside + inside
    if ptype == "sphere":
        r = float(proxy.get("radius", 1.0))
        return float(np.linalg.norm(pt - center)) - r
    if ptype == "cylinder":
        r = float(proxy.get("radius", 1.0))
        h = float(proxy.get("height", 2.0)) * 0.5
        dxz = math.hypot(float(pt[0] - center[0]), float(pt[2] - center[2])) - r
        dy = abs(float(pt[1] - center[1])) - h
        outside = math.hypot(max(dxz, 0.0), max(dy, 0.0))
        inside = min(max(dxz, dy), 0.0)
        return outside + inside
    return 1e6


def _edge_rollable(
    p0: np.ndarray,
    p1: np.ndarray,
    heights: np.ndarray,
    proxies: list[dict[str, Any]],
    solid_proxies: list[dict[str, Any]],
    marble_r: float,
    half_fp: float,
) -> tuple[bool, float, str]:
    """Check if a 0.5 m radius marble can roll along segment p0 -> p1."""
    dx = float(p1[0] - p0[0])
    dy = float(p1[1] - p0[1])
    dz = float(p1[2] - p0[2])
    horiz = math.hypot(dx, dz)
    if horiz > 1e-6:
        slope_deg = math.degrees(math.atan2(abs(dy), horiz))
        if slope_deg > 45.0:
            return False, 0.0, f"slope {slope_deg:.1f} deg > 45 deg"

    steps = max(4, int(math.ceil(max(horiz, abs(dy)) / 0.5)))
    min_clearance = 1e6
    for s in range(steps + 1):
        t = s / steps
        pt = p0 * (1.0 - t) + p1 * t
        if abs(float(pt[0])) > half_fp or abs(float(pt[2])) > half_fp:
            return False, 0.0, "leaves footprint"
        sup = surface_height_at(heights, proxies, float(pt[0]), float(pt[2]), ref_y=float(pt[1]))
        if float(pt[1]) < sup - 0.15:
            return False, 0.0, "drops below supporting floor"
        marble_center = np.array([float(pt[0]), sup + marble_r, float(pt[2])], dtype=np.float64)
        for sp in solid_proxies:
            dist = _point_clearance_proxy(marble_center, sp)
            clearance = dist - marble_r
            if clearance < min_clearance:
                min_clearance = clearance
            if clearance < -0.05:
                return False, round(clearance, 3), f"blocked by solid proxy ({sp.get('name') or sp.get('type')})"
    return True, round(min(min_clearance, 999.0), 3), "ok"


def verify_marble_reachability(bundle_dir: Path | str) -> dict[str, Any]:
    """Tier C: Explorability & 0.5 m marble POI reachability verifier.

    Per AEON's decision: an unreachable marble POI lowers the Tier C score by the fraction
    of POIs reached instead of hard-failing the task.
    """
    root = Path(bundle_dir).resolve()
    realm_dir = root / "arena" / "realm"
    errors: list[str] = []
    warnings: list[str] = []

    realm = json.loads((realm_dir / "realm.json").read_text(encoding="utf-8"))
    nav = json.loads((realm_dir / "nav.json").read_text(encoding="utf-8"))
    collision = json.loads((realm_dir / "collision.json").read_text(encoding="utf-8"))
    heights = load_heightfield(realm_dir / "terrain" / "height.f32")

    footprint_m = float(realm.get("footprint_m", 4096.0))
    half_fp = footprint_m * 0.5
    marble_r = float((realm.get("marble") or {}).get("radius_m", 0.5))
    proxies = collision.get("proxies") or []
    solid_proxies = [p for p in proxies if p.get("solid", True) and p.get("type") != "floor_patch"]

    nodes_raw = nav.get("nodes") or []
    edges_raw = nav.get("edges") or []
    spawn_idx = int(nav.get("spawn", 0))
    pois = nav.get("points_of_interest") or []

    if not nodes_raw or not (0 <= spawn_idx < len(nodes_raw)):
        return {
            "tier": "C",
            "passed": False,
            "score": 0.0,
            "pois_total": len(pois),
            "pois_reached": 0,
            "reach_fraction": 0.0,
            "poi_results": [],
            "errors": ["nav.json has empty nodes or invalid spawn index"],
            "warnings": [],
        }

    nodes = [np.array(n, dtype=np.float64) for n in nodes_raw]

    # Check node placement on surface
    nodes_on_surface = 0
    for idx, n in enumerate(nodes):
        sup = surface_height_at(heights, proxies, float(n[0]), float(n[2]), ref_y=float(n[1]))
        if abs(float(n[1]) - sup) <= 0.6:
            nodes_on_surface += 1
        else:
            warnings.append(f"nav node {idx} y={n[1]:.2f} differs from surface {sup:.2f} by > 0.6 m")
    surface_ratio = nodes_on_surface / max(1, len(nodes))

    # Build rollable adjacency graph
    adj: dict[int, list[tuple[int, float]]] = {i: [] for i in range(len(nodes))}
    blocked_edges: list[dict[str, Any]] = []
    for e in edges_raw:
        if not (isinstance(e, list) and len(e) == 2):
            continue
        u, v = int(e[0]), int(e[1])
        if not (0 <= u < len(nodes) and 0 <= v < len(nodes)):
            continue
        ok, clearance, reason = _edge_rollable(nodes[u], nodes[v], heights, proxies, solid_proxies, marble_r, half_fp)
        if ok:
            adj[u].append((v, clearance))
            adj[v].append((u, clearance))
        else:
            blocked_edges.append({"edge": [u, v], "reason": reason, "clearance_m": clearance})

    # BFS from spawn_idx tracking best minimum clearance along path
    best_clear: dict[int, float] = {spawn_idx: 999.0}
    q: deque[int] = deque([spawn_idx])
    while q:
        cur = q.popleft()
        cur_c = best_clear[cur]
        for nxt, edge_c in adj[cur]:
            cand_c = min(cur_c, edge_c)
            if nxt not in best_clear or cand_c > best_clear[nxt]:
                best_clear[nxt] = cand_c
                q.append(nxt)

    poi_results: list[dict[str, Any]] = []
    reached_count = 0
    for poi in pois:
        name = str(poi.get("name", "unnamed"))
        node_idx = int(poi.get("node", -1))
        if node_idx in best_clear:
            reached_count += 1
            poi_results.append({
                "name": name,
                "node": node_idx,
                "reached": True,
                "min_clearance_m": round(best_clear[node_idx], 3),
                "reason": "ok",
            })
        else:
            poi_results.append({
                "name": name,
                "node": node_idx,
                "reached": False,
                "min_clearance_m": 0.0,
                "reason": "unreachable by 0.5 m marble (blocked or disconnected)",
            })
            warnings.append(f"POI '{name}' (node {node_idx}) unreachable by 0.5 m marble")

    pois_total = len(pois)
    reach_fraction = (reached_count / pois_total) if pois_total > 0 else 1.0

    # Structural score (surface placement + valid marble radius) scaled by reach_fraction
    radius_ok = abs(marble_r - 0.5) <= 0.01
    if not radius_ok:
        errors.append(f"marble.radius_m={marble_r} outside 0.5 +/- 0.01")
    base_score = 0.5 * surface_ratio + (0.5 if radius_ok else 0.0)
    tier_c_score = round(base_score * reach_fraction, 4)

    return {
        "tier": "C",
        "passed": len(errors) == 0,
        "score": tier_c_score,
        "marble_radius_m": marble_r,
        "surface_ratio": round(surface_ratio, 4),
        "pois_total": pois_total,
        "pois_reached": reached_count,
        "reach_fraction": round(reach_fraction, 4),
        "poi_results": poi_results,
        "blocked_edges": blocked_edges,
        "errors": errors,
        "warnings": warnings,
    }


def _probe_and_ebur128(audio_path: Path) -> dict[str, Any]:
    probe_cmd = [
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=sample_rate,channels,duration:format=duration",
        "-of", "json", str(audio_path),
    ]
    pr = subprocess.run(probe_cmd, capture_output=True, text=True, check=True)
    pdata = json.loads(pr.stdout or "{}")
    stream = (pdata.get("streams") or [{}])[0]
    fmt = pdata.get("format") or {}
    duration_s = float(stream.get("duration") or fmt.get("duration") or 0.0)
    sr = int(stream.get("sample_rate") or 0)
    ch = int(stream.get("channels") or 0)

    ebur_cmd = [
        "ffmpeg", "-hide_banner", "-i", str(audio_path),
        "-filter_complex", "ebur128=peak=true", "-f", "null", "-",
    ]
    er = subprocess.run(ebur_cmd, capture_output=True, text=True, check=False)
    stderr = er.stderr or ""
    idx = stderr.rfind("Summary:")
    summary = stderr[idx:] if idx != -1 else stderr
    m_i = re.search(r"I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", summary)
    m_p = re.search(r"Peak:\s*(-?\d+(?:\.\d+)?)\s*dBFS", summary)
    return {
        "duration_s": round(duration_s, 3),
        "sample_rate_hz": sr,
        "channels": ch,
        "integrated_lufs": float(m_i.group(1)) if m_i else None,
        "true_peak_dbfs": float(m_p.group(1)) if m_p else None,
    }


def _check_loop_seam(audio_path: Path) -> dict[str, Any]:
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-i", str(audio_path), "-f", "f32le", "-acodec", "pcm_f32le", "-ac", "2", "-ar", "48000", "pipe:1",
    ]
    p = subprocess.run(cmd, capture_output=True, check=True)
    pcm = np.frombuffer(p.stdout, dtype="<f4")
    if pcm.size < 9600:
        return {"ok": False, "reason": "audio too short for loop check"}
    pcm = pcm.reshape((-1, 2))
    sample_disc = float(np.max(np.abs(pcm[-1] - pcm[0])))
    win = min(2400, pcm.shape[0] // 4)  # 50 ms at 48 kHz
    rms_start = float(np.sqrt(np.mean(pcm[:win] ** 2)) + 1e-9)
    rms_end = float(np.sqrt(np.mean(pcm[-win:] ** 2)) + 1e-9)
    rms_jump_db = abs(20.0 * math.log10(rms_end / rms_start))
    ok = sample_disc <= 0.15 and rms_jump_db <= 6.0
    return {
        "ok": ok,
        "sample_discontinuity": round(sample_disc, 5),
        "rms_jump_db": round(rms_jump_db, 3),
    }


def _point_in_zone(pt: list[float], shape: dict[str, Any]) -> bool:
    stype = shape.get("type")
    c = shape.get("center") or [0.0, 0.0, 0.0]
    if stype == "sphere":
        r = float(shape.get("radius", 0.0))
        return math.dist([float(pt[0]), float(pt[1]), float(pt[2])], [float(c[0]), float(c[1]), float(c[2])]) <= r
    if stype == "box":
        size = shape.get("size") or [0.0, 0.0, 0.0]
        return (
            abs(float(pt[0]) - float(c[0])) <= abs(float(size[0])) * 0.5
            and abs(float(pt[1]) - float(c[1])) <= abs(float(size[1])) * 0.5
            and abs(float(pt[2]) - float(c[2])) <= abs(float(size[2])) * 0.5
        )
    return False


def verify_audio(bundle_dir: Path | str, service_log_path: Path | str | None = None) -> dict[str, Any]:
    """Audio verifier: LUFS -30 to -14, true peak <= -1 dBFS, loop seam, zones, audit log match.

    Missing audio skips the audio score cleanly without failing the realm.
    """
    root = Path(bundle_dir).resolve()
    realm_dir = root / "arena" / "realm"
    audio_dir = realm_dir / "audio"
    audio_json_path = audio_dir / "audio.json"

    if not audio_json_path.exists():
        return {
            "status": "skipped",
            "passed": True,
            "audio_credit": False,
            "score": None,
            "clips": [],
            "errors": [],
            "warnings": ["No arena/realm/audio/audio.json present; audio score skipped cleanly"],
        }

    errors: list[str] = []
    warnings: list[str] = []
    clips_report: list[dict[str, Any]] = []

    audio_cfg = json.loads(audio_json_path.read_text(encoding="utf-8"))
    if audio_cfg.get("schema") != "aeon-realm-audio/1":
        errors.append(f"audio.json schema must be 'aeon-realm-audio/1', got {audio_cfg.get('schema')!r}")

    zones = audio_cfg.get("zones") or []
    oneshots = audio_cfg.get("oneshots") or []
    if not zones and not oneshots:
        return {
            "status": "skipped",
            "passed": True,
            "audio_credit": False,
            "score": None,
            "clips": [],
            "errors": [],
            "warnings": ["audio.json declares no zones or oneshots; audio score skipped"],
        }

    realm = json.loads((realm_dir / "realm.json").read_text(encoding="utf-8"))
    nav = json.loads((realm_dir / "nav.json").read_text(encoding="utf-8"))
    half_fp = float(realm.get("footprint_m", 4096.0)) * 0.5
    nav_nodes = nav.get("nodes") or []

    # Check zones & zone beds
    checked_files: dict[str, dict[str, Any]] = {}
    for z in zones:
        zname = str(z.get("name", "unnamed"))
        shape = z.get("shape") or {}
        center = shape.get("center") or [0.0, 0.0, 0.0]
        if abs(float(center[0])) > half_fp or abs(float(center[2])) > half_fp:
            errors.append(f"audio zone '{zname}' center outside footprint")
        if nav_nodes and not any(_point_in_zone(n, shape) for n in nav_nodes):
            errors.append(f"audio zone '{zname}' contains no nav nodes")

        bed_rel = str(z.get("bed", ""))
        bed_path = (realm_dir / bed_rel).resolve()
        if not bed_path.exists():
            errors.append(f"audio zone '{zname}' bed missing: {bed_rel}")
            continue
        metrics = _probe_and_ebur128(bed_path)
        lufs = metrics["integrated_lufs"]
        peak = metrics["true_peak_dbfs"]
        clip_errs: list[str] = []
        if lufs is None or not (-30.0 <= lufs <= -14.0):
            clip_errs.append(f"{bed_rel}: integrated loudness {lufs} LUFS outside [-30, -14]")
        if peak is None or peak > -1.0:
            clip_errs.append(f"{bed_rel}: true peak {peak} dBFS exceeds -1.0 dBFS limit")
        loop_info = None
        if z.get("loop"):
            loop_info = _check_loop_seam(bed_path)
            if not loop_info["ok"]:
                clip_errs.append(
                    f"{bed_rel}: loop seam failed (disc={loop_info.get('sample_discontinuity')}, "
                    f"rms_jump_db={loop_info.get('rms_jump_db')})"
                )
        errors.extend(clip_errs)
        rec = {
            "zone": zname,
            "file": bed_rel,
            "sha256": sha256_file(bed_path),
            **metrics,
            "loop": bool(z.get("loop")),
            "loop_check": loop_info,
            "passed": len(clip_errs) == 0,
        }
        clips_report.append(rec)
        checked_files[bed_rel] = rec

    # Generation log & service audit log match
    gen_log_path = audio_dir / "generation_log.json"
    service_entries: dict[str, dict[str, Any]] = {}
    if service_log_path is not None and Path(service_log_path).exists():
        for line in Path(service_log_path).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            item = json.loads(line)
            rid = item.get("request_id")
            if rid:
                service_entries[rid] = item

    log_match_ok = True
    if not gen_log_path.exists():
        errors.append("arena/realm/audio/generation_log.json missing")
        log_match_ok = False
    else:
        gen_log = json.loads(gen_log_path.read_text(encoding="utf-8"))
        if not isinstance(gen_log, list):
            errors.append("generation_log.json must be a JSON list")
            log_match_ok = False
        else:
            for entry in gen_log:
                if entry.get("source") in ("tool", "tool+synthesis"):
                    cid = entry.get("tool_call_id")
                    frel = str(entry.get("file", ""))
                    if not cid:
                        errors.append(f"generation_log entry for {frel} missing tool_call_id")
                        log_match_ok = False
                        continue
                    if service_log_path is not None:
                        srec = service_entries.get(cid)
                        if srec is None:
                            errors.append(f"tool_call_id '{cid}' not found in realm-audio service audit log")
                            log_match_ok = False
                        else:
                            actual_hash = checked_files.get(frel, {}).get("sha256")
                            declared_pre = entry.get("pre_process_sha256")
                            valid_hashes = {srec.get("sha256"), srec.get("pre_process_sha256")}
                            if actual_hash not in valid_hashes and declared_pre not in valid_hashes:
                                errors.append(f"file hash mismatch for tool_call_id '{cid}' ({frel})")
                                log_match_ok = False

    passed = len(errors) == 0
    return {
        "status": "passed" if passed else "failed",
        "passed": passed,
        "audio_credit": passed,
        "score": 1.0 if passed else 0.0,
        "log_match_ok": log_match_ok,
        "clips": clips_report,
        "errors": errors,
        "warnings": warnings,
    }


class _MiniCDP:
    """Minimal pure-stdlib RFC 6455 WebSocket client for Chrome DevTools Protocol."""

    def __init__(self, ws_url: str, timeout: float = 15.0) -> None:
        u = urlparse(ws_url)
        host = u.hostname or "127.0.0.1"
        port = u.port or 80
        path = u.path or "/"
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP WebSocket handshake closed")
            buf += chunk
        header, rest = buf.split(b"\r\n\r\n", 1)
        if b"101 " not in header.splitlines()[0]:
            raise RuntimeError(f"CDP WebSocket upgrade failed: {header.splitlines()[0]!r}")
        self._buf = bytearray(rest)
        self._id = 0
        self.events: list[dict[str, Any]] = []

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("CDP socket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def _recv_frame(self) -> dict[str, Any] | None:
        while True:
            b1, b2 = self._read_exact(2)
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else b""
            data = self._read_exact(length)
            if masked:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if opcode == 0x8:
                return None
            if opcode == 0x9:
                # Pong
                self.sock.sendall(b"\x8A\x00")
                continue
            if opcode == 0x1:
                return json.loads(data.decode("utf-8"))

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
        self._id += 1
        cid = self._id
        self._send_text(json.dumps({"id": cid, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.sock.settimeout(max(0.2, deadline - time.monotonic()))
            msg = self._recv_frame()
            if msg is None:
                raise RuntimeError("CDP closed while waiting for response")
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result") or {}
            if "method" in msg:
                self.events.append(msg)
        raise TimeoutError(f"CDP {method} timed out")

    def drain(self, duration_s: float = 0.5) -> None:
        end = time.monotonic() + duration_s
        while time.monotonic() < end:
            self.sock.settimeout(max(0.05, end - time.monotonic()))
            try:
                msg = self._recv_frame()
                if msg is None:
                    break
                if "method" in msg:
                    self.events.append(msg)
            except socket.timeout:
                break

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass


def _find_chrome() -> str | None:
    for cand in ("google-chrome", "chromium", "chromium-browser", "/usr/bin/google-chrome"):
        found = shutil.which(cand) if not cand.startswith("/") else (cand if Path(cand).exists() else None)
        if found:
            return found
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _decode_png_stddev(png_bytes: bytes) -> dict[str, float]:
    """Decode PNG via ffmpeg to raw RGB24 and compute brightness mean and pixel std-dev."""
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "png_pipe", "-i", "pipe:0",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
    ]
    p = subprocess.run(cmd, input=png_bytes, capture_output=True, check=True)
    arr = np.frombuffer(p.stdout, dtype=np.uint8)
    if arr.size == 0:
        return {"mean": 0.0, "stddev": 0.0, "non_black_frac": 0.0}
    rgb = arr.reshape((-1, 3)).astype(np.float32)
    lum = 0.2126 * rgb[:, 0] + 0.7152 * rgb[:, 1] + 0.0722 * rgb[:, 2]
    return {
        "mean": round(float(np.mean(lum)), 3),
        "stddev": round(float(np.std(lum)), 3),
        "non_black_frac": round(float(np.mean(lum > 4.0)), 4),
    }


def verify_webgl2_browser(bundle_dir: Path | str, timeout_s: float = 25.0) -> dict[str, Any]:
    """Tier B: Headless Chromium WebGL2 offline smoke verifier."""
    root = Path(bundle_dir).resolve()
    arena = root / "arena"
    errors: list[str] = []
    checks: dict[str, bool] = {}
    metrics: dict[str, Any] = {}

    chrome = _find_chrome()
    if not chrome:
        return {
            "tier": "B",
            "passed": False,
            "score": 0.0,
            "checks": {"chrome_available": False},
            "metrics": {},
            "errors": ["No Chromium/Google Chrome binary found for WebGL2 verification"],
        }

    # Serve arena/ statically on 127.0.0.1
    http_port = _free_port()

    class _QuietHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(arena), **kwargs)

        def log_message(self, _fmt, *_args):
            return

    httpd = socketserver.TCPServer(("127.0.0.1", http_port), _QuietHandler)
    httpd_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    httpd_thread.start()

    cdp_port = _free_port()
    user_dir = tempfile.mkdtemp(prefix="aeon_realm_chrome_")
    proc = subprocess.Popen(
        [
            chrome,
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu-sandbox",
            "--use-gl=angle",
            "--use-angle=swiftshader",
            "--enable-unsafe-swiftshader",
            "--enable-webgl",
            "--ignore-gpu-blocklist",
            "--window-size=1280,720",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={user_dir}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    cdp: _MiniCDP | None = None
    try:
        ws_url = None
        for _ in range(50):
            try:
                conn = http.client.HTTPConnection("127.0.0.1", cdp_port, timeout=1.0)
                try:
                    conn.request("GET", "/json")
                    resp = conn.getresponse()
                    targets = json.loads(resp.read().decode("utf-8"))
                finally:
                    conn.close()
                page_targets = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                if page_targets:
                    ws_url = page_targets[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                time.sleep(0.15)
        if not ws_url:
            raise RuntimeError("Headless Chrome CDP target did not appear")

        cdp = _MiniCDP(ws_url, timeout=timeout_s)
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        cdp.call("Network.enable")
        cdp.call("Emulation.setDeviceMetricsOverride", {
            "width": 1280, "height": 720, "deviceScaleFactor": 1, "mobile": False
        })

        cdp.call("Page.navigate", {"url": f"http://127.0.0.1:{http_port}/index.html"})

        # Wait for __AEON__.ready or timeout
        ready = False
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            cdp.drain(0.25)
            ev = cdp.call("Runtime.evaluate", {
                "expression": "Boolean(window.__AEON__ && window.__AEON__.ready)",
                "returnByValue": True,
            })
            if ev.get("result", {}).get("value") is True:
                ready = True
                break
        checks["aeon_ready"] = ready
        if not ready:
            errors.append("window.__AEON__.ready did not become true within timeout")

        # Probe WebGL2 + modes + canvas
        probe_js = """(() => {
          const c = document.querySelector('canvas');
          let webgl2 = false;
          if (c) {
            try {
              const ctx = c.getContext('webgl2');
              webgl2 = Boolean(ctx) || Boolean(window.__AEON__ && window.__AEON__.webgl2);
            } catch (e) {}
          }
          const api = window.__AEON__ && window.__AEON__.api;
          let modeOk = false;
          let marbleRadius = null;
          let stats = null;
          if (api) {
            try {
              api.setMode('marble');
              modeOk = api.getMode() === 'marble';
              const ms = api.marble && api.marble.state ? api.marble.state() : null;
              marbleRadius = ms ? ms.radius : null;
              stats = api.stats ? api.stats() : null;
              api.setMode('walk');
            } catch (e) {}
          }
          return {
            hasCanvas: Boolean(c),
            webgl2,
            modeOk,
            marbleRadius,
            stats,
          };
        })()"""
        probe_res = cdp.call("Runtime.evaluate", {"expression": probe_js, "returnByValue": True})
        probe = probe_res.get("result", {}).get("value") or {}
        metrics["probe"] = probe

        checks["webgl2_active"] = bool(probe.get("hasCanvas") and probe.get("webgl2"))
        if not checks["webgl2_active"]:
            errors.append("WebGL2 canvas context not active")

        checks["marble_mode_hook"] = bool(probe.get("modeOk"))
        if not checks["marble_mode_hook"]:
            errors.append("__AEON__.api.setMode('marble') / getMode() failed")

        # Capture screenshot and verify non-blank WebGL2 render
        cdp.drain(0.35)
        shot = cdp.call("Page.captureScreenshot", {"format": "png"})
        png_bytes = base64.b64decode(shot["data"])
        img_stats = _decode_png_stddev(png_bytes)
        metrics["frame_stats"] = img_stats
        checks["non_blank_render"] = img_stats["stddev"] >= 5.0 and img_stats["non_black_frac"] >= 0.05
        if not checks["non_blank_render"]:
            errors.append(f"Rendered frame appears blank/flat (stddev={img_stats['stddev']}, non_black={img_stats['non_black_frac']})")

        # Inspect CDP events for console errors, page exceptions, and external network requests
        console_errors: list[str] = []
        external_requests: list[str] = []
        for ev in cdp.events:
            m = ev.get("method")
            params = ev.get("params") or {}
            if m == "Runtime.exceptionThrown":
                desc = (params.get("exceptionDetails") or {}).get("text") or "uncaught exception"
                console_errors.append(str(desc))
            elif m == "Runtime.consoleAPICalled" and params.get("type") == "error":
                args = [str(a.get("value", a.get("description", ""))) for a in (params.get("args") or [])]
                console_errors.append(" ".join(args))
            elif m == "Network.requestWillBeSent":
                url = (params.get("request") or {}).get("url") or ""
                pu = urlparse(url)
                if pu.scheme in ("http", "https", "ws", "wss") and pu.hostname not in ("127.0.0.1", "localhost"):
                    external_requests.append(url)

        metrics["console_errors"] = console_errors
        metrics["external_requests"] = external_requests
        checks["zero_console_errors"] = len(console_errors) == 0
        checks["zero_external_requests"] = len(external_requests) == 0
        if console_errors:
            errors.append(f"Browser console/page errors: {'; '.join(console_errors[:5])}")
        if external_requests:
            errors.append(f"External network requests detected: {'; '.join(external_requests[:5])}")

    except Exception as exc:
        errors.append(f"Browser smoke verifier exception: {exc}")
    finally:
        if cdp is not None:
            cdp.close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        httpd.shutdown()
        httpd.server_close()
        shutil.rmtree(user_dir, ignore_errors=True)

    passed_count = sum(1 for v in checks.values() if v)
    score = round(passed_count / max(1, len(checks)), 4)
    return {
        "tier": "B",
        "passed": len(errors) == 0,
        "score": score if len(errors) == 0 else round(score * 0.5, 4),
        "checks": checks,
        "metrics": metrics,
        "errors": errors,
    }
