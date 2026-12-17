# realm-audio (ACE Music V1 Flash)

Persistent local audio generation service for the aeon-arena-v3-realms track.
Engine: ACE-Music/ACE-Music-V1-Flash, rev 24af681c, code v0.3.1, BF16 (ACE Music Community License).
The model loads once at startup and stays warm, so each call skips the cold reload.

Files:
- realm_audio_server.py: FastAPI server (GET /health, GET /info, GET /status, GET /log,
  POST /generate, GET /files/{request_id}/{filename}); appends a JSONL audit log.
- realm_audio_cli.py: the "realm-audio" command used inside the pod (reads REALM_AUDIO_URL).
- launch_realm_audio.sh: guarded container launch (MemAvailable >= 9 GiB, disk < 93%).
- Dockerfile: image build (base vllm/vllm-openai:v0.35.0; weights and ACE code mounted at /w).

POST /generate body: caption (required), lyrics, duration_s (omit for a natural ending),
seed, loop_crossfade_s, format (mp3|wav|ogg), kind (music|instrumental|ambience), return_audio.
Response: request_id, duration_s, sample_rate_hz, channels, integrated_lufs, true_peak_dbfs,
wall_s, seed, sha256, pre_process_sha256, output_path, download_url.

Run on a non-production node only. Host dir layout: models/ace, ace-src, pyace.
