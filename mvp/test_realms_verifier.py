#!/usr/bin/env python3
"""Automated verification tests for aeon-arena-v3-realms suite and verifiers."""

from __future__ import annotations

import json
import shutil
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

MVP_DIR = Path(__file__).resolve().parent
if str(MVP_DIR) not in sys.path:
    sys.path.insert(0, str(MVP_DIR))

from aeon.realms_suite import (
    TRACK_ID,
    build_task_prompt,
    get_realm_audio_config,
    list_realm_tasks,
    score_realm_bundle,
)
from aeon.realms_verifier import (
    GRID_SIZE,
    verify_audio,
    verify_static_bundle,
    verify_webgl2_browser,
)

# Real ACE Music V1 Flash output + audit log captured from the live realm-audio service test on gb10-01.
FIXTURES = MVP_DIR / "suites" / "fixtures" / "realms"
REAL_ACE_MP3 = FIXTURES / "sample_ace_loop.mp3"
REAL_AUDIT_LOG = FIXTURES / "audit.jsonl"
REAL_CALL1_JSON = FIXTURES / "call1.json"


def make_minimal_glb(path: Path) -> None:
    """Write a valid minimal glTF 2.0 binary (.glb) containing one triangle mesh."""
    verts = np.array([[0.0, 0.0, 0.0], [10.0, 0.0, 0.0], [0.0, 10.0, 0.0]], dtype="<f4").tobytes()
    bin_pad = (4 - (len(verts) % 4)) % 4
    bin_chunk = verts + (b"\x00" * bin_pad)

    gltf = {
        "asset": {"version": "2.0", "generator": "aeon-realms-test"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
        "buffers": [{"byteLength": len(verts)}],
        "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(verts), "target": 34962}],
        "accessors": [{
            "bufferView": 0,
            "componentType": 5126,
            "count": 3,
            "type": "VEC3",
            "min": [0.0, 0.0, 0.0],
            "max": [10.0, 10.0, 0.0],
        }],
    }
    json_bytes = json.dumps(gltf, separators=(",", ":")).encode("utf-8")
    json_pad = (4 - (len(json_bytes) % 4)) % 4
    json_chunk = json_bytes + (b" " * json_pad)

    total_len = 12 + 8 + len(json_chunk) + 8 + len(bin_chunk)
    header = struct.pack("<4sII", b"glTF", 2, total_len)
    c1 = struct.pack("<I4s", len(json_chunk), b"JSON") + json_chunk
    c2 = struct.pack("<I4s", len(bin_chunk), b"BIN\x00") + bin_chunk
    path.write_bytes(header + c1 + c2)


def make_island_heightfield(bad_edge: bool = False) -> np.ndarray:
    """513x513 heightfield: gentle plateau at y=2.0 m tapering smoothly in outer 64 m band to -74.0 m."""
    arr = np.full((GRID_SIZE, GRID_SIZE), 2.0, dtype="<f4")
    if bad_edge:
        return arr
    idx = np.arange(GRID_SIZE, dtype=np.float32)
    dist_cells = np.minimum(np.minimum(idx[None, :], (GRID_SIZE - 1 - idx)[None, :]), np.minimum(idx[:, None], (GRID_SIZE - 1 - idx)[:, None]))
    t = np.clip(dist_cells / 12.0, 0.0, 1.0)
    smooth = 0.5 - 0.5 * np.cos(np.pi * t)
    arr = (-74.0 + (2.0 - (-74.0)) * smooth).astype("<f4")
    return arr


def make_interior_heightfield(ground_level_m: float = 12.0) -> np.ndarray:
    return np.full((GRID_SIZE, GRID_SIZE), float(ground_level_m), dtype="<f4")


WEBGL2_INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Synthetic Realm Preview</title>
<style>html,body,canvas{margin:0;padding:0;width:100%;height:100%;overflow:hidden;background:#080810;}</style>
</head>
<body>
<canvas id="glcanvas" width="1280" height="720"></canvas>
<script>
(() => {
  const canvas = document.getElementById('glcanvas');
  const gl = canvas.getContext('webgl2');
  let mode = 'walk';
  const marbleState = { position: [0, 2.5, 0], velocity: [0, 0, 0], radius: 0.5, contacts: [], in_wall: false, below_floor: false };

  if (gl) {
    const vsSrc = [
      '#version 300 es',
      'in vec2 a_pos;',
      'out vec2 v_uv;',
      'void main() {',
      '  v_uv = a_pos * 0.5 + 0.5;',
      '  gl_Position = vec4(a_pos, 0.0, 1.0);',
      '}'
    ].join('\\n');
    const fsSrc = [
      '#version 300 es',
      'precision highp float;',
      'in vec2 v_uv;',
      'uniform float u_t;',
      'out vec4 outColor;',
      'void main() {',
      '  float wave = 0.5 + 0.5 * sin(v_uv.x * 12.0 + u_t) * cos(v_uv.y * 8.0 - u_t * 0.5);',
      '  vec3 col = mix(vec3(0.08, 0.14, 0.32), vec3(0.95, 0.58, 0.22), v_uv.y * 0.7 + wave * 0.3);',
      '  outColor = vec4(col, 1.0);',
      '}'
    ].join('\\n');
    const compile = (type, src) => {
      const sh = gl.createShader(type);
      gl.shaderSource(sh, src);
      gl.compileShader(sh);
      return sh;
    };
    const prog = gl.createProgram();
    gl.attachShader(prog, compile(gl.VERTEX_SHADER, vsSrc));
    gl.attachShader(prog, compile(gl.FRAGMENT_SHADER, fsSrc));
    gl.linkProgram(prog);
    gl.useProgram(prog);
    const buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1,-1, 1,-1, -1,1, 1,1]), gl.STATIC_DRAW);
    const loc = gl.getAttribLocation(prog, 'a_pos');
    gl.enableVertexAttribArray(loc);
    gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
    const uT = gl.getUniformLocation(prog, 'u_t');
    const draw = (now) => {
      gl.viewport(0, 0, canvas.width, canvas.height);
      gl.uniform1f(uT, now * 0.001);
      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
      requestAnimationFrame(draw);
    };
    draw(0);
  }

  window.__AEON__ = {
    ready: Boolean(gl),
    webgl2: Boolean(gl),
    api: {
      setCamera() {},
      moveTo() { return Promise.resolve(true); },
      listViewpoints() { return []; },
      heightAt() { return 2.0; },
      stats() { return { triangles: 1200, draw_calls: 4, textures: 2, fps_estimate: 60, loaded_mb: 1.2 }; },
      setMode(m) { mode = m; },
      getMode() { return mode; },
      marble: { reset() {}, push() {}, state() { return marbleState; } },
      audio: { zones() { return []; }, zoneAt() { return null; }, playTourAudio() {} },
      rollTo() { return Promise.resolve({ reached: true, time_s: 3.0, min_clearance_m: 2.0 }); },
    }
  };
})();
</script>
</body>
</html>
"""


def build_synthetic_bundle(
    root: Path,
    *,
    realm_type: str = "island",
    bad_edge: bool = False,
    block_poi: bool = False,
    inject_cdn_and_three: bool = False,
    include_real_audio: bool = False,
    clipping_audio: bool = False,
    forge_tool_call_id: bool = False,
) -> Path:
    arena = root / "arena"
    realm_dir = arena / "realm"
    terrain_dir = realm_dir / "terrain"
    terrain_dir.mkdir(parents=True, exist_ok=True)

    html = WEBGL2_INDEX_HTML
    if inject_cdn_and_three:
        html = html.replace(
            "</head>",
            '<script src="https://cdn.example.invalid/three.min.js"></script><script>var s = typeof THREE !== "undefined" ? new THREE.Scene() : null;</script></head>',
        )
    (arena / "index.html").write_text(html, encoding="utf-8")

    y0 = 2.0 if realm_type == "island" else 12.0
    heights = make_island_heightfield(bad_edge=bad_edge) if realm_type == "island" else make_interior_heightfield(y0)
    (terrain_dir / "height.f32").write_bytes(heights.tobytes())
    (terrain_dir / "material_mask.rgba").write_bytes(b"\x80\x40\x20\xff" * (GRID_SIZE * GRID_SIZE))
    make_minimal_glb(realm_dir / "scene.glb")

    hero_vps = [
        {"name": f"vp_{i}", "position": [float(i * 10), y0 + 5.0, 20.0], "look_at": [0.0, y0 + 2.0, 0.0]}
        for i in range(6)
    ]
    realm_json = {
        "schema": "aeon-realm/1",
        "track": TRACK_ID,
        "task_id": "arena3-b01-halls-of-amenti",
        "title": f"Synthetic {realm_type.title()} Realm",
        "seed": 42,
        "realm_type": realm_type,
        "units": "m",
        "up": "Y",
        "handedness": "right",
        "footprint_m": 4096,
        "marble": {"radius_m": 0.5, "spawn": [0.0, y0 + 0.5, 0.0]},
        "spawn": {"position": [0.0, y0, 0.0], "yaw_deg": 0, "pitch_deg": 0},
        "hero_viewpoints": hero_vps,
        "seeds_used": [],
        "palette": ["#142452", "#f29438", "#f7e3b5"],
        "budgets": {"triangles": 1200, "draw_calls_estimate": 4, "texture_mb": 1.0, "bundle_mb": 2.5},
        "files": {"scene": "scene.glb", "height": "terrain/height.f32", "mask": "terrain/material_mask.rgba"},
    }
    if realm_type == "island":
        realm_json["boundary"] = {"edge_height_m": -74, "band_m": 64}
    else:
        realm_json["ground_level_m"] = y0
    (realm_dir / "realm.json").write_text(json.dumps(realm_json, indent=2), encoding="utf-8")

    proxies = [
        {"name": "north_pillar", "type": "cylinder", "solid": True, "center": [0.0, y0 + 4.0, -30.0], "radius": 2.0, "height": 8.0}
    ]
    if block_poi:
        proxies.append({"name": "blocking_wall", "type": "box", "solid": True, "center": [0.0, y0 + 2.0, 15.0], "size": [10.0, 6.0, 2.0]})
    (realm_dir / "collision.json").write_text(json.dumps({"proxies": proxies}, indent=2), encoding="utf-8")

    nav = {
        "nodes": [
            [0.0, y0, 0.0],
            [20.0, y0, 0.0],
            [-20.0, y0, 0.0],
            [0.0, y0, 30.0],
        ],
        "edges": [[0, 1], [0, 2], [0, 3]],
        "spawn": 0,
        "points_of_interest": [
            {"name": "east_arch", "node": 1},
            {"name": "west_basin", "node": 2},
            {"name": "south_sanctum", "node": 3},
        ],
    }
    (realm_dir / "nav.json").write_text(json.dumps(nav, indent=2), encoding="utf-8")
    (realm_dir / "lighting.json").write_text(json.dumps({"sun_dir": [0.4, 0.8, 0.3], "sun_kelvin": 3800}), encoding="utf-8")
    (root / "REPORT.md").write_text("# Synthetic Realm Report\n\nGenerated for verifier testing.\n", encoding="utf-8")

    if include_real_audio or clipping_audio:
        audio_dir = realm_dir / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        if clipping_audio:
            bed_name = "clipped.wav"
            bed_path = audio_dir / bed_name
            sr = 48000
            t = np.linspace(0.0, 4.0, sr * 4, endpoint=False)
            sig = np.where(np.sin(2 * np.pi * 220 * t) >= 0, 32767, -32767).astype("<i2")
            stereo = np.stack([sig, sig], axis=1)
            with wave.open(str(bed_path), "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(stereo.tobytes())
            tool_id = "ra_fake_clipped"
            pre_sha = "0" * 64
        else:
            bed_name = "amenti_bed.mp3"
            shutil.copy2(REAL_ACE_MP3, audio_dir / bed_name)
            call1 = json.loads(REAL_CALL1_JSON.read_text(encoding="utf-8"))
            tool_id = "ra_forged_not_in_log" if forge_tool_call_id else call1["request_id"]
            pre_sha = call1["pre_process_sha256"]

        audio_json = {
            "schema": "aeon-realm-audio/1",
            "zones": [
                {
                    "name": "central_hall",
                    "shape": {"type": "sphere", "center": [0.0, y0, 0.0], "radius": 45.0},
                    "bed": f"audio/{bed_name}",
                    "loop": True,
                    "gain_db": -6,
                    "crossfade_s": 2,
                }
            ],
            "oneshots": [],
        }
        (audio_dir / "audio.json").write_text(json.dumps(audio_json, indent=2), encoding="utf-8")
        gen_log = [
            {
                "file": f"audio/{bed_name}",
                "source": "tool",
                "tool_call_id": tool_id,
                "engine": "ace-music-v1-flash",
                "prompt": "Sacred ethereal ambient instrumental",
                "lyrics": "",
                "seed": 1001,
                "kind": "ambience",
                "duration_s": 18.024,
                "pre_process_sha256": pre_sha,
            }
        ]
        (audio_dir / "generation_log.json").write_text(json.dumps(gen_log, indent=2), encoding="utf-8")

    return root


class RealmsVerifierTests(unittest.TestCase):
    def test_01_suite_and_config(self):
        tasks = list_realm_tasks()
        self.assertEqual(len(tasks), 5)
        ids = [t["id"] for t in tasks]
        self.assertEqual(ids, [
            "arena3-b01-halls-of-amenti",
            "arena3-b02-hall-of-manifestation",
            "arena3-b03-mountainside-halls",
            "arena3-b04-hall-of-the-looping-filament",
            "arena3-b05-open-realm",
        ])
        budgets = {t["id"]: (t["budget_tier"], t["timeout_s"], t["max_turns"]) for t in tasks}
        self.assertEqual(budgets["arena3-b02-hall-of-manifestation"], ("L", 5400, 50))
        self.assertEqual(budgets["arena3-b01-halls-of-amenti"], ("XL", 7200, 50))
        cfg = get_realm_audio_config()
        self.assertEqual(cfg["engine"], "ace-music-v1-flash")
        self.assertEqual(cfg["env_var"], "REALM_AUDIO_URL")
        prompt = build_task_prompt("arena3-b01-halls-of-amenti")
        self.assertIn("ACE Music V1 Flash", prompt)
        self.assertIn("ARENA3 HALLS OF AMENTI COMPLETE", prompt)

    def test_02_valid_island_with_real_ace_mp3(self):
        self.assertTrue(REAL_ACE_MP3.exists(), "Real ACE MP3 from live gb10-01 test missing")
        with tempfile.TemporaryDirectory(prefix="realm_island_") as td:
            bundle = build_synthetic_bundle(Path(td), realm_type="island", include_real_audio=True)
            res = score_realm_bundle(
                bundle,
                task_id="arena3-b01-halls-of-amenti",
                service_log_path=REAL_AUDIT_LOG,
                run_browser=True,
            )
            print("\n[CASE A: valid island + real ACE MP3]", json.dumps({
                "passed": res["passed"],
                "realm_type": res["realm_type"],
                "machine_score": res["machine_score"],
                "tier_a": res["tier_a"]["score"],
                "tier_b": res["tier_b"]["score"],
                "tier_c": res["tier_c"]["score"],
                "pois": f"{res['tier_c']['pois_reached']}/{res['tier_c']['pois_total']}",
                "audio_status": res["audio"]["status"],
                "audio_lufs": res["audio"]["clips"][0]["integrated_lufs"],
                "audio_peak": res["audio"]["clips"][0]["true_peak_dbfs"],
                "audio_loop_ok": res["audio"]["clips"][0]["loop_check"]["ok"],
                "frame_stddev": res["tier_b"]["metrics"]["frame_stats"]["stddev"],
            }))
            self.assertTrue(res["passed"], f"Errors: A={res['tier_a']['errors']} B={res['tier_b']['errors']} C={res['tier_c']['errors']} Audio={res['audio']['errors']}")
            self.assertEqual(res["realm_type"], "island")
            self.assertEqual(res["machine_score"], 1.0)
            self.assertEqual(res["audio"]["status"], "passed")
            self.assertTrue(res["audio"]["log_match_ok"])

    def test_03_valid_interior_no_audio(self):
        with tempfile.TemporaryDirectory(prefix="realm_interior_") as td:
            bundle = build_synthetic_bundle(Path(td), realm_type="interior", include_real_audio=False)
            res = score_realm_bundle(
                bundle,
                task_id="arena3-b02-hall-of-manifestation",
                run_browser=True,
            )
            print("\n[CASE B: valid interior, no audio]", json.dumps({
                "passed": res["passed"],
                "realm_type": res["realm_type"],
                "machine_score": res["machine_score"],
                "edge_band_skipped": res["tier_a"]["metrics"].get("interior_edge_band_skipped"),
                "audio_status": res["audio"]["status"],
            }))
            self.assertTrue(res["passed"], f"Errors: A={res['tier_a']['errors']} B={res['tier_b']['errors']} C={res['tier_c']['errors']}")
            self.assertEqual(res["realm_type"], "interior")
            self.assertTrue(res["tier_a"]["metrics"].get("interior_edge_band_skipped"))
            self.assertEqual(res["audio"]["status"], "skipped")
            self.assertEqual(res["machine_score"], 1.0)

    def test_04_broken_bad_island_edge_slope(self):
        with tempfile.TemporaryDirectory(prefix="realm_bad_edge_") as td:
            bundle = build_synthetic_bundle(Path(td), realm_type="island", bad_edge=True)
            tier_a = verify_static_bundle(bundle)
            print("\n[CASE C1: bad island edge slope]", json.dumps({
                "passed": tier_a["passed"],
                "score": tier_a["score"],
                "errors": tier_a["errors"],
            }))
            self.assertFalse(tier_a["passed"])
            self.assertFalse(tier_a["checks"]["boundary_or_ground_ok"])

    def test_05_broken_unreachable_marble_poi_scales_score(self):
        with tempfile.TemporaryDirectory(prefix="realm_blocked_poi_") as td:
            bundle = build_synthetic_bundle(Path(td), realm_type="island", block_poi=True)
            res = score_realm_bundle(bundle, run_browser=False)
            tc = res["tier_c"]
            print("\n[CASE C2: unreachable marble POI]", json.dumps({
                "tier_c_passed": tc["passed"],
                "pois_reached": tc["pois_reached"],
                "pois_total": tc["pois_total"],
                "reach_fraction": tc["reach_fraction"],
                "tier_c_score": tc["score"],
                "machine_score": res["machine_score"],
            }))
            self.assertTrue(tc["passed"])
            self.assertEqual(tc["pois_reached"], 2)
            self.assertEqual(tc["pois_total"], 3)
            self.assertAlmostEqual(tc["reach_fraction"], 2 / 3, places=3)
            self.assertAlmostEqual(tc["score"], 2 / 3, places=3)
            self.assertLess(res["machine_score"], 1.0)

    def test_06_broken_external_cdn_and_threejs(self):
        with tempfile.TemporaryDirectory(prefix="realm_cdn_") as td:
            bundle = build_synthetic_bundle(Path(td), realm_type="island", inject_cdn_and_three=True)
            tier_a = verify_static_bundle(bundle)
            tier_b = verify_webgl2_browser(bundle)
            print("\n[CASE C3: external CDN + three.js]", json.dumps({
                "tier_a_passed": tier_a["passed"],
                "zero_external_urls": tier_a["checks"]["zero_external_urls"],
                "no_threejs": tier_a["checks"]["no_threejs"],
                "tier_b_passed": tier_b["passed"],
                "zero_external_requests": tier_b["checks"]["zero_external_requests"],
                "external_requests": tier_b["metrics"].get("external_requests"),
            }))
            self.assertFalse(tier_a["passed"])
            self.assertFalse(tier_a["checks"]["zero_external_urls"])
            self.assertFalse(tier_a["checks"]["no_threejs"])
            self.assertFalse(tier_b["passed"])
            self.assertFalse(tier_b["checks"]["zero_external_requests"])

    def test_07_broken_clipping_audio(self):
        with tempfile.TemporaryDirectory(prefix="realm_clip_audio_") as td:
            bundle = build_synthetic_bundle(Path(td), realm_type="island", clipping_audio=True)
            aud = verify_audio(bundle)
            print("\n[CASE C4: clipping audio]", json.dumps({
                "passed": aud["passed"],
                "lufs": aud["clips"][0]["integrated_lufs"],
                "peak": aud["clips"][0]["true_peak_dbfs"],
                "errors": aud["errors"],
            }))
            self.assertFalse(aud["passed"])
            self.assertTrue(any("outside [-30, -14]" in e for e in aud["errors"]))
            self.assertTrue(any("exceeds -1.0 dBFS" in e for e in aud["errors"]))

    def test_08_broken_forged_audio_log_id(self):
        with tempfile.TemporaryDirectory(prefix="realm_forged_log_") as td:
            bundle = build_synthetic_bundle(Path(td), realm_type="island", include_real_audio=True, forge_tool_call_id=True)
            aud = verify_audio(bundle, service_log_path=REAL_AUDIT_LOG)
            print("\n[CASE C5: forged tool_call_id]", json.dumps({
                "passed": aud["passed"],
                "log_match_ok": aud["log_match_ok"],
                "errors": aud["errors"],
            }))
            self.assertFalse(aud["passed"])
            self.assertFalse(aud["log_match_ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
