# Parallel 20-Worker MIDI-to-MP4 Renderer (`rdxradirtor/gytf65dy5ngfkhg`)

Combines **20-parallel GitHub Actions matrix workers** with checkpointed streaming, idle shard work-stealing, non-blocking Hugging Face uploads, and supreme alphabetical progress logging — configured to render **all 1,517 MIDIs strictly alphabetically** from `RdxradiTor/pianocore-subset-a-unique` (read via `HF_TOKEN`) into lossless-quality silent `1920x1200 @ 60fps` MP4s (`-crf 10 -preset slow`) inside **`rdxradirtor/gytf65dy5ngfkhg`** (write via `HF_TOKEN1`).

## Quality Preservation Guarantee

- The visualizer engine (`src/`) and video encoder settings (`1920x1200`, `60fps`, `libx264`, `-crf 10`, `-preset slow`, `-tune animation`, `-bf 0`, `-fps_mode cfr`, `-video_track_timescale 60000`, `-pix_fmt yuv420p`, `-movflags +faststart`) remain **100% untouched** at maximum quality.
- Pipeline throughput and reliability improvements affect only scheduling, retry fast-fails, background HF transfers, deadline protection, work-stealing, and logging.

## Output Layout Inside `rdxradirtor/gytf65dy5ngfkhg`

- Final MP4s: `mp4/<exact relative stem>.mp4`
- Multi-session checkpoints: `temp/checkpoints/<song_id>/checkpoint.json` + `chunk_0000.mp4 ...`
- Idle work-stealing claims: `temp/claims/<song_id>.json`
- Supreme logs (`logs/`):
  - `logs/render_status.txt` — complete `#0001..#1517` alphabetical master ledger (`[DONE]`, `[PARTIAL]`, `[FAILED]`, `[PENDING]`)
  - `logs/progress_summary.txt` — dashboard showing verified before run, rendered this run, total verified, resumable checkpoints, failures, remaining, and ETA
  - `logs/remaining_alphabetical.txt` — exact A->Z list of unverified MIDIs still left to render
  - `logs/failures_detailed.txt` — detailed diagnostics and error reasons for every failed MIDI
  - `logs/history.json`, `logs/batch_status.json`, `logs/failures.json`, `logs/completed.json`
  - `logs/runs/run_NNNN_<ts>.txt` and `logs/workers/run_NNNN_worker_SS.log`
- **No audio / WAV steps** are included in this build.

## Pipeline Reliability & Speed Upgrades

1. **Fail-fast HF HTTP 404/401/403 handling**: eliminated the ~2-minute retry sleep per fresh MIDI when probing non-existent `checkpoint.json` files (plus pre-known `has_temp_checkpoint` gate).
2. **Non-blocking async transfers**: buffered RGBA pipe writer thread in `fahh_midi.py` + background `_AsyncRepoCommitter` HF uploads + next-MIDI background prefetching.
3. **Graceful cutoff, predictive chunk guard & `SIGTERM` salvage**: workers check if the next chunk will fit before starting and immediately abort/flush completed local chunks on `SIGTERM` instead of losing in-flight progress at the GitHub Actions limit.
4. **Idle shard work-stealing**: workers finishing their assigned shard early claim remaining tail items (`temp/claims/<song_id>.json` TTL locks) in reverse order so all 20 runners stay busy.
5. **15-second cooldown continuous loop**: `finalize_and_continue` recovers even if `prepare` hits a transient failure, sleeps only **15 seconds (`cooldown_seconds: 15`)**, and re-triggers `gh workflow run parallel-render-20w.yml` until all **1,517 / 1,517** MIDIs are verified complete.

## Setup Before Running on GitHub Actions

1. Create or push to your GitHub repository from this folder.
2. Add two repository secrets under `Settings -> Secrets and variables -> Actions`:
   - **`HF_TOKEN`** — Hugging Face token with read access to `RdxradiTor/pianocore-subset-a-unique`.
   - **`HF_TOKEN1`** — Hugging Face token with write access to `rdxradirtor/gytf65dy5ngfkhg`.
3. Ensure Actions has read/write workflow permissions enabled (`Settings -> Actions -> General -> Workflow permissions`).
4. Trigger **Actions -> `Parallel 20-Worker MIDI-to-MP4 Batch Render (rdxradirtor/gytf65dy5ngfkhg)` -> `Run workflow`**.

## Local Verification Commands

```bash
npm ci
npm run lint
npm test
npm run build
python -u automation/test_parallel_pipeline.py
```
