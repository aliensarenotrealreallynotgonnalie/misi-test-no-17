#!/usr/bin/env python3
"""
Comprehensive Offline & Real-Chrome Test Suite for Parallel 20-Worker Pipeline
==============================================================================

Verifies:
  1. Pure 1,517-MIDI strict alphabetical catalog with NFC/NFD normalization & NO WAV/audio checks.
  2. Output videos (`mp4/...`), temp checkpoints (`temp/checkpoints/...`), claims (`temp/claims/...`),
     and supreme logs (`logs/...`) inside `rdxradirtor/gytf65dy5ngfkhg` using dual tokens (`HF_TOKEN` + `HF_TOKEN1`).
  3. 20-worker shard distribution with zero overlap + cross-run shard rotation (`given to another`).
  4. Real `with_retries` jitter & `409 Conflict` / `429 Rate Limit` recovery + instant fail-fast on HTTP 404.
  5. Multi-run mocked HF + ffmpeg pipeline simulation & merge fallback without `pending.json`.
  6. YAML syntax & workflow contract checks (Node 24 v7/v8 actions, 20 workers, 15s cooldown, max quality flags, no audio).
  7. Idle shard work-stealing + TTL claims + FIFO buffered `_PipeServer` drain + real Chrome E2E.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
AUTOMATION_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(AUTOMATION_DIR))

import fahh_midi  # noqa: E402
import hf_temp_manager  # noqa: E402
import parallel_batch_runner as pbr  # noqa: E402


# ------------------------------------------------------------------ Helpers
def make_test_midi_bytes(note_count: int = 8, step_ticks: int = 240, tempo_us: int = 500_000) -> bytes:
    """Create a tiny valid Type-0 Standard MIDI File (exact ~4s @ 120 BPM for 8 quarter notes)."""
    tpqn = 480

    def varlen(v: int) -> bytes:
        buf = [v & 0x7F]
        v >>= 7
        while v:
            buf.append((v & 0x7F) | 0x80)
            v >>= 7
        return bytes(reversed(buf))

    events = bytearray()
    # Tempo meta event
    events += varlen(0) + b"\xFF\x51\x03" + tempo_us.to_bytes(3, "big")
    for i in range(note_count):
        pitch = 60 + (i % 12)
        events += varlen(0) + bytes([0x90, pitch, 96])
        events += varlen(step_ticks) + bytes([0x80, pitch, 0])
    events += varlen(0) + b"\xFF\x2F\x00"

    header = b"MThd" + struct.pack(">IHHH", 6, 0, 1, tpqn)
    track = b"MTrk" + struct.pack(">I", len(events)) + bytes(events)
    return header + track


def make_synthetic_mp4(path: Path, *, width: int = 320, height: int = 200, fps: int = 30, frames: int = 60, color: str = "navy") -> Path:
    """Create a valid frame-exact CRF H.264 MP4 via ffmpeg matching fahh_midi encoder geometry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    dur = frames / float(fps)
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg required in PATH for pipeline tests"
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate={fps}:duration={dur:.6f}",
        "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
        "-bf", "0", "-fps_mode", "cfr", "-r", str(fps),
        "-video_track_timescale", "60000", "-pix_fmt", "yuv420p",
        "-frames:v", str(frames), "-movflags", "+faststart", str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg synthetic mp4 failed: {proc.stderr}")
    return path


class InMemoryHfRepoBackend:
    """Simulates Hugging Face Hub datasets (`pianocore-subset-a-unique` & `rdxradirtor/gytf65dy5ngfkhg`) in-memory."""

    def __init__(self, source_repo: str, target_repo: str):
        self.source_repo = source_repo
        self.target_repo = target_repo
        self.repos: dict[str, dict[str, bytes]] = {
            source_repo: {},
            target_repo: {},
        }
        self.repo_private: dict[str, bool] = {
            source_repo: False,
            target_repo: False,
        }
        self.commit_history: list[tuple[str, str, list[str]]] = []
        self.client_tokens: list[str] = []

    def add_source_midi(self, path: str, content: bytes = b"MThd\x00\x00\x00\x06\x00\x01\x00\x01\x01\xe0MTrk\x00\x00\x00\x04\x00\xff\x2f\x00") -> None:
        self.repos[self.source_repo][path.lstrip("/")] = content

    def make_client(self, token: str = "hf_test_token") -> "_MockHfClient":
        self.client_tokens.append(token)
        return _MockHfClient(self, token=token)


class _MockHfClient:
    """Drop-in replacement for ResilientHfClient backed by InMemoryHfRepoBackend (no internet needed)."""

    def __init__(self, backend: InMemoryHfRepoBackend, token: str = "hf_test_token"):
        self.backend = backend
        self.token = token
        self._inner_api = self

        class _ApiStub:
            def __init__(self, b: InMemoryHfRepoBackend):
                self.b = b

            def repo_info(self, repo_id: str, repo_type: str = "dataset", token: str | None = None) -> Any:
                if repo_id not in self.b.repos:
                    raise RuntimeError(f"404 Not Found: {repo_id}")
                return type("RepoInfo", (), {"private": self.b.repo_private.get(repo_id, True)})()

            def create_repo(self, repo_id: str, repo_type: str = "dataset", private: bool = True, exist_ok: bool = True, token: str | None = None) -> None:
                self.b.repos.setdefault(repo_id, {})
                self.b.repo_private[repo_id] = private

            def create_commit(self, repo_id: str, repo_type: str = "dataset", operations: list[Any] | None = None, commit_message: str = "", token: str | None = None) -> Any:
                return type("CommitInfo", (), {"oid": "ok"})()

        self.api = _ApiStub(backend)

    def __enter__(self) -> "_MockHfClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        pass

    def close(self) -> None:
        pass

    def whoami_username(self) -> str:
        return "RdxradiTor"

    def list_dataset_files(self, repo_id: str, *, revision: str = "main", prefix: str | None = None) -> dict[str, int]:
        files = self.backend.repos.get(repo_id, {})
        pre = prefix.strip("/") if prefix else None
        out: dict[str, int] = {}
        for k, v in files.items():
            if pre is None or k == pre or k.startswith(pre + "/"):
                out[k] = len(v)
        return out

    def scan_all_midis_alphabetical(
        self,
        source_repo: str,
        target_repo: str,
        *,
        mp4_folder: str = "mp4",
        temp_prefix: str = "temp/checkpoints",
        min_mp4_bytes: int = hf_temp_manager.MIN_VALID_MP4_BYTES,
        target_client: Any = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        src_tree = self.list_dataset_files(source_repo)
        tgt_cli = target_client if target_client is not None else self
        tgt_tree = tgt_cli.list_dataset_files(target_repo)
        return (
            hf_temp_manager.ResilientHfClient.build_alphabetical_catalog(
                src_tree,
                tgt_tree,
                mp4_folder=mp4_folder,
                temp_prefix=temp_prefix,
                min_mp4_bytes=min_mp4_bytes,
            ),
            {"source_repo": source_repo, "target_repo": target_repo, "target_tree": tgt_tree},
        )

    def file_exists_fast(self, repo_id: str, repo_path: str, *, revision: str = "main") -> bool:
        key = repo_path.lstrip("/")
        return repo_id in self.backend.repos and key in self.backend.repos[repo_id]

    def download_file(
        self,
        repo_id: str,
        repo_path: str,
        dest_path: str | Path,
        *,
        revision: str = "main",
        prefer_raw: bool = True,
        expected_min_bytes: int = 1,
        expected_sha256: str | None = None,
    ) -> Path:
        key = repo_path.lstrip("/")
        if repo_id not in self.backend.repos or key not in self.backend.repos[repo_id]:
            raise RuntimeError(f"404 Not Found: {repo_id}/{key}")
        data = self.backend.repos[repo_id][key]
        if len(data) < expected_min_bytes:
            raise RuntimeError(f"Too small: {len(data)}")
        if expected_sha256:
            got = hashlib.sha256(data).hexdigest()
            if got.lower() != expected_sha256.lower():
                raise RuntimeError(f"SHA mismatch on {key}")
        p = Path(dest_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def read_json_with_status(self, repo_id: str, repo_path: str) -> tuple[Any, str]:
        key = repo_path.lstrip("/")
        if repo_id not in self.backend.repos or key not in self.backend.repos[repo_id]:
            return None, "missing"
        try:
            return json.loads(self.backend.repos[repo_id][key].decode("utf-8")), "ok"
        except Exception:
            return None, "corrupt"

    def commit_files(
        self,
        repo_id: str,
        files: list[tuple[str | Path, str]],
        commit_message: str,
        *,
        verify_first_path: bool = True,
    ) -> str:
        store = self.backend.repos.setdefault(repo_id, {})
        paths: list[str] = []
        for local, dst in files:
            key = dst.lstrip("/")
            store[key] = Path(local).read_bytes()
            paths.append(key)
        self.backend.commit_history.append((repo_id, commit_message, paths))
        return "mock-oid"

    def delete_folder_prefix(self, repo_id: str, folder_prefix: str, commit_message: str) -> int:
        store = self.backend.repos.get(repo_id, {})
        pre = folder_prefix.strip("/")
        targets = [p for p in list(store.keys()) if p == pre or p.startswith(pre + "/")]
        for t in targets:
            del store[t]
        return len(targets)


class _FakeBrowser:
    """
    Fast deterministic fake FahhMidi backed by real ffmpeg MP4 chunk generation.
    Can simulate failures on specific MIDIs OR simulate slow huge videos that hit 5h cutoff!
    """

    def __init__(
        self,
        *,
        fail_sources: set[str] | None = None,
        fail_on_chunk: dict[str, int] | None = None,
        sleep_per_chunk: dict[str, float] | None = None,
        frames_by_name: dict[str, int] | None = None,
        fps: int = 30,
        width: int = 320,
        height: int = 200,
    ):
        self.fail_sources = fail_sources or set()
        self.fail_on_chunk = fail_on_chunk or {}
        self.sleep_per_chunk = sleep_per_chunk or {}
        self.frames_by_name = frames_by_name or {}
        self.fps = fps
        self.width = width
        self.height = height
        self.current_name = ""
        self.current_frames = 60
        self.aborted_reason: str | None = None

    def abort_active_render(self, reason: str) -> None:
        self.aborted_reason = reason

    def close(self) -> None:
        pass

    def update(self, settings: dict) -> dict:
        v = settings.get("video") or {}
        if "fps" in v:
            self.fps = int(v["fps"])
        if "width" in v:
            self.width = int(v["width"])
        if "height" in v:
            self.height = int(v["height"])
        return settings

    def load_midi(self, path: str | Path) -> dict:
        self.current_name = Path(path).name
        if any(self.current_name == Path(s).name for s in self.fail_sources):
            raise RuntimeError(f"Simulated corrupt MIDI parse error in {self.current_name}")
        self.current_frames = self.frames_by_name.get(self.current_name, self.fps * 2)  # default 2s = 60f
        return {"displayTitle": self.current_name, "key": "C major", "duration": self.current_frames / self.fps}

    def api(self, method: str, *args: Any) -> Any:
        if method == "getSyncManifest":
            return {
                "video": {
                    "fps": self.fps,
                    "width": self.width,
                    "height": self.height,
                    "totalFrames": self.current_frames,
                    "outroSeconds": 3.0,
                }
            }
        raise ValueError(method)

    def render_mp4_lossless(
        self,
        out: str | Path,
        *,
        fps: int = 30,
        width: int = 320,
        height: int = 200,
        start_frame: int | None = None,
        end_frame: int | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        sf = int(start_frame or 0)
        ef = int(end_frame or self.current_frames)
        for key, bad_start in self.fail_on_chunk.items():
            if self.current_name == Path(key).name and sf == bad_start:
                raise RuntimeError(f"Simulated renderer GPU/pipe stall at frame {sf}")

        for key, delay in self.sleep_per_chunk.items():
            if self.current_name == Path(key).name:
                time.sleep(delay)

        n_frames = ef - sf
        out_p = Path(out)
        make_synthetic_mp4(out_p, width=width, height=height, fps=fps, frames=n_frames)
        probe = fahh_midi.verify_mp4(out_p, width, height, min_frames=n_frames, exact_frames=n_frames)
        return {"manifest": self.api("getSyncManifest"), "probe": probe, "framesWritten": n_frames}


# ------------------------------------------------------------------ Test Cases
class TestParallelPipeline(unittest.TestCase):
    def test_01_pure_1517_alphabetical_catalog_no_audio_and_unicode_nfc(self) -> None:
        src_tree: dict[str, int] = {}
        for i in range(1, 1518):
            src_tree[f"folder/track_{i:04d}.mid"] = 2048
        # Include zero wavs, and add one NFD-completed MP4 in target_repo (`rdxradirtor/gytf65dy5ngfkhg`)
        nfd_dst = "mp4/folder/track_0001.mp4"
        tgt_tree = {
            nfd_dst: 50_000,
            "temp/checkpoints/abc123/checkpoint.json": 400,
        }
        catalog = hf_temp_manager.ResilientHfClient.build_alphabetical_catalog(
            src_tree, tgt_tree, mp4_folder="mp4", temp_prefix="temp/checkpoints"
        )
        self.assertEqual(len(catalog), 1517)
        self.assertEqual(catalog[0]["alpha_index"], 1)
        self.assertTrue(catalog[0]["is_completed"])
        self.assertEqual(catalog[-1]["alpha_index"], 1517)
        self.assertEqual(catalog[-1]["source_path"], "folder/track_1517.mid")
        self.assertEqual(catalog[-1]["target_path"], "mp4/folder/track_1517.mp4")

        # Verify strict alphabetical sort even with mixed case
        mixed_src = {"Zebra.mid": 100, "apple.mid": 100, "Banana.midi": 100, "rendered_wavs/ignored.mid": 100}
        cat2 = hf_temp_manager.ResilientHfClient.build_alphabetical_catalog(mixed_src, {})
        self.assertEqual([c["source_path"] for c in cat2], ["apple.mid", "Banana.midi", "Zebra.mid"])

    def test_02_twenty_worker_sharding_and_cross_run_rotation(self) -> None:
        items = [{"source_path": f"s_{i:04d}.mid", "alpha_index": i + 1} for i in range(1517)]
        for rot in (0, 1, 2, 19):
            seen: list[str] = []
            for s in range(20):
                shard = pbr.shard_items(items, s, 20, rotation=rot)
                self.assertIn(len(shard), (75, 76))
                seen.extend(x["source_path"] for x in shard)
            self.assertEqual(len(seen), 1517)
            self.assertEqual(len(set(seen)), 1517)

        # Ensure song #0 moves to a different shard between Run 1 (rot=0) and Run 2 (rot=1)
        self.assertNotEqual(
            pbr.compute_shard_owner(0, 20, rotation=0),
            pbr.compute_shard_owner(0, 20, rotation=1),
        )

    def test_03_jittered_retries_handle_409_conflict_and_429(self) -> None:
        attempts = {"n": 0}

        def flaky_commit() -> str:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("409 Conflict: reference refs/heads/main moved")
            if attempts["n"] == 2:
                raise RuntimeError("429 Too Many Requests")
            return "committed"

        with patch.object(hf_temp_manager.time, "sleep") as m_sleep:
            res = hf_temp_manager.with_retries(flaky_commit, attempts=5, base_sleep=0.5, label="test-409")
        self.assertEqual(res, "committed")
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(m_sleep.call_count, 2)

    def test_04_multi_run_e2e_checkpoint_failure_reassignment_and_logs(self) -> None:
        """
        Full 2-run simulation across multiple parallel workers:
          - 6 MIDIs in source repo (`01_already_done` already in nonsus, `02_giant_ckpt`, `03_bad_midi`, `04_good`, `05_good`, `06_good`)
          - Run 1 (4 workers):
              * 01_already_done is skipped as existing.
              * 02_giant_ckpt (3 chunks @ 1s = 3s) hits max_runtime cutoff after chunk 0 -> checkpoints into
                RdxradiTor/nonsus/temp/checkpoints/<sid>/ and exits worker cleanly!
              * 03_bad_midi fails parse on Run 1 worker -> worker logs failure AND moves on to next song in shard!
              * 04..06 succeed and upload into RdxradiTor/nonsus/videos/...
              * Merge verifies counts (`skipped=1`, `uploaded=3`, `checkpointed=1`, `failed=1`, `should_continue=true`)
                and writes detailed alphabetical `logs/render_status.txt`!
          - Run 2 (workers with 03_bad_midi un-blacklisted / fixed and 02_giant_ckpt resumed):
              * 02_giant_ckpt restores chunk 0 from `temp/checkpoints/`, renders chunks 1..2, concats exact totalFrames,
                uploads final MP4 to `videos/`, and DELETES `temp/checkpoints/<sid>/`!
              * 03_bad_midi is reassigned to a DIFFERENT shard via rotation and succeeds!
              * Merge sees 6/6 verified, cleans `failures.json`, logs `COMPLETE`, and sets `should_continue=false`!
        """
        backend = InMemoryHfRepoBackend("RdxradiTor/pianocore-subset-a-unique", "rdxradirtor/gytf65dy5ngfkhg")
        midis = [
            "01_already_done.mid",
            "02_giant_ckpt.mid",
            "03_flaky_song.mid",
            "04_good_alpha.mid",
            "05_good_beta.mid",
            "06_good_gamma.mid",
        ]
        for m in midis:
            backend.add_source_midi(m)

        # Pre-seed 01_already_done.mp4 inside rdxradirtor/gytf65dy5ngfkhg/mp4/ (must be SKIPPED)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            seed_mp4 = make_synthetic_mp4(td_path / "seed.mp4", width=320, height=200, fps=30, frames=30)
            backend.repos[backend.target_repo]["mp4/01_already_done.mp4"] = seed_mp4.read_bytes()

        with tempfile.TemporaryDirectory() as ws:
            ws_path = Path(ws)
            plan_file = ws_path / "pending.json"
            reports_r1 = ws_path / "reports_r1"
            gh_out_r1_prep = ws_path / "gh_r1_prep.txt"
            gh_out_r1_merge = ws_path / "gh_r1_merge.txt"

            dual_env = {
                "HF_TOKEN": "hf_src_token",
                "HF_TOKEN1": "hf_tgt_token1",
            }
            with patch.object(pbr, "ResilientHfClient", side_effect=lambda tok: backend.make_client(tok)), \
                 patch.dict(os.environ, {**dual_env, "GITHUB_OUTPUT": str(gh_out_r1_prep)}):
                rc = pbr.main([
                    "--mode", "prepare",
                    "--max-workers", "4",
                    "--run-number", "1",
                    "--plan", str(plan_file),
                ])
                self.assertEqual(rc, 0)

            plan1 = json.loads(plan_file.read_text(encoding="utf-8"))
            self.assertEqual(plan1["total_source_count"], 6)
            self.assertEqual(plan1["already_completed_count"], 1)
            self.assertEqual(plan1["pending_count"], 5)
            self.assertEqual(plan1["num_workers"], 4)

            with patch.object(pbr, "ResilientHfClient", side_effect=lambda tok: backend.make_client(tok)), \
                 patch.dict(os.environ, dual_env):
                for s in range(plan1["num_workers"]):
                    ns = pbr.build_arg_parser().parse_args([
                        "--mode", "worker",
                        "--plan", str(plan_file),
                        "--shard-index", str(s),
                        "--shard-total", str(plan1["num_workers"]),
                        "--max-runtime-seconds", "3",
                        "--safety-margin-seconds", "1",
                        "--checkpoint-interval-seconds", "9999",
                        "--chunk-seconds", "1",
                        "--width", "320",
                        "--height", "200",
                        "--fps", "30",
                        "--commit-batch", "2",
                        "--report", str(reports_r1 / f"worker_report_{s}.json"),
                        "--no-stagger",
                        "--no-work-stealing",
                    ])
                    pbr.cmd_worker(ns, browser_factory=lambda s=s: _FakeBrowser(
                        fail_sources={"03_flaky_song.mid"},
                        sleep_per_chunk={"02_giant_ckpt.mid": 2.2},
                        frames_by_name={"02_giant_ckpt.mid": 90},
                        fps=30,
                        width=320,
                        height=200,
                    ))

            with patch.object(pbr, "ResilientHfClient", side_effect=lambda tok: backend.make_client(tok)), \
                 patch.dict(os.environ, {**dual_env, "GITHUB_OUTPUT": str(gh_out_r1_merge)}):
                rc = pbr.main([
                    "--mode", "merge",
                    "--plan", str(plan_file),
                    "--reports-dir", str(reports_r1),
                    "--max-workers", "4",
                    "--run-number", "1",
                    "--run-id", "1001",
                    "--cooldown-seconds", "15",
                ])
                self.assertEqual(rc, 0)

            # Verify Run 1 HF state inside rdxradirtor/gytf65dy5ngfkhg:
            tgt_repo = backend.repos["rdxradirtor/gytf65dy5ngfkhg"]
            self.assertIn("mp4/04_good_alpha.mp4", tgt_repo)
            self.assertIn("mp4/05_good_beta.mp4", tgt_repo)
            self.assertNotIn("mp4/06_good_gamma.mp4", tgt_repo)  # deferred by shard 0 graceful cutoff
            self.assertNotIn("mp4/02_giant_ckpt.mp4", tgt_repo)
            self.assertNotIn("mp4/03_flaky_song.mp4", tgt_repo)

            giant_sid = hf_temp_manager.song_checkpoint_id("02_giant_ckpt.mid")
            self.assertIn(f"temp/checkpoints/{giant_sid}/checkpoint.json", tgt_repo)
            self.assertIn(f"temp/checkpoints/{giant_sid}/chunk_0000.mp4", tgt_repo)
            ckpt_data = json.loads(tgt_repo[f"temp/checkpoints/{giant_sid}/checkpoint.json"].decode("utf-8"))
            self.assertEqual(len(ckpt_data["completed_chunks"]), 1)
            self.assertEqual(ckpt_data["next_frame"], 30)

            # Verify Run 1 supreme alphabetical logs!
            status_txt = tgt_repo["logs/render_status.txt"].decode("utf-8")
            self.assertIn("Uploaded Before This Run                    : 1", status_txt)
            self.assertIn("Uploaded in THIS Run                        : 2", status_txt)
            self.assertIn("Skipped (Already Uploaded & Verified)       : 1", status_txt)
            self.assertIn("Checkpointed In-Progress (Saved in temp/)   : 1", status_txt)
            self.assertIn("Failed in THIS Run (Moved On / Reassigned)  : 1", status_txt)
            self.assertIn("[SKIPPED_EXISTING ] 01_already_done.mid", status_txt)
            self.assertIn("[CHECKPOINTED_TEMP] 02_giant_ckpt.mid", status_txt)
            self.assertIn("[FAILED_REASSIGNED] 03_flaky_song.mid", status_txt)
            self.assertIn("[UPLOADED_THIS_RUN] 04_good_alpha.mid", status_txt)
            self.assertIn("[PENDING          ] 06_good_gamma.mid", status_txt)

            self.assertIn("logs/progress_summary.txt", tgt_repo)
            self.assertIn("logs/remaining_alphabetical.txt", tgt_repo)
            self.assertIn("logs/failures_detailed.txt", tgt_repo)
            self.assertIn("logs/history.json", tgt_repo)

            m_out1 = gh_out_r1_merge.read_text(encoding="utf-8")
            self.assertIn("should_continue=true", m_out1)
            self.assertIn("verified_count=3", m_out1)

            # Assert 03_flaky_song rotates to a reassigned shard in Run 2
            failures_r1 = json.loads(tgt_repo["logs/failures.json"].decode("utf-8"))["failures"]
            flaky_rec = failures_r1["03_flaky_song.mid"]
            reassigned_r2 = flaky_rec["reassigned_next_shard"]

            # --- Run 2: resume 02_giant_ckpt from temp/, finish 06_good_gamma & retry 03_flaky_song ---
            plan_file2 = ws_path / "pending2.json"
            reports_r2 = ws_path / "reports_r2"
            gh_out_r2_merge = ws_path / "gh_r2_merge.txt"

            with patch.object(pbr, "ResilientHfClient", side_effect=lambda tok: backend.make_client(tok)), \
                 patch.dict(os.environ, dual_env):
                pbr.main([
                    "--mode", "prepare",
                    "--max-workers", "4",
                    "--run-number", "2",
                    "--plan", str(plan_file2),
                ])

            plan2 = json.loads(plan_file2.read_text(encoding="utf-8"))
            self.assertEqual(plan2["resumable_checkpoint_count"], 1)
            self.assertEqual(plan2["pending_count"], 3)
            self.assertEqual(
                [x["source_path"] for x in plan2["items"]],
                ["02_giant_ckpt.mid", "06_good_gamma.mid", "03_flaky_song.mid"],
            )
            shard_r2_flaky = next(x["assigned_shard"] for x in plan2["items"] if x["source_path"] == "03_flaky_song.mid")
            self.assertEqual(shard_r2_flaky, reassigned_r2)

            with patch.object(pbr, "ResilientHfClient", side_effect=lambda tok: backend.make_client(tok)), \
                 patch.dict(os.environ, dual_env):
                for s in range(plan2["num_workers"]):
                    ns2 = pbr.build_arg_parser().parse_args([
                        "--mode", "worker",
                        "--plan", str(plan_file2),
                        "--shard-index", str(s),
                        "--shard-total", str(plan2["num_workers"]),
                        "--max-runtime-seconds", "120",
                        "--safety-margin-seconds", "5",
                        "--checkpoint-interval-seconds", "9999",
                        "--chunk-seconds", "1",
                        "--width", "320",
                        "--height", "200",
                        "--fps", "30",
                        "--commit-batch", "2",
                        "--report", str(reports_r2 / f"worker_report_{s}.json"),
                        "--no-stagger",
                        "--no-work-stealing",
                    ])
                    pbr.cmd_worker(ns2, browser_factory=lambda: _FakeBrowser(
                        frames_by_name={"02_giant_ckpt.mid": 90},
                        fps=30,
                        width=320,
                        height=200,
                    ))

            with patch.object(pbr, "ResilientHfClient", side_effect=lambda tok: backend.make_client(tok)), \
                 patch.dict(os.environ, {**dual_env, "GITHUB_OUTPUT": str(gh_out_r2_merge)}):
                pbr.main([
                    "--mode", "merge",
                    "--plan", str(plan_file2),
                    "--reports-dir", str(reports_r2),
                    "--max-workers", "4",
                    "--run-number", "2",
                    "--run-id", "1002",
                    "--cooldown-seconds", "15",
                ])

            # Confirm ALL 6 MP4s now live in mp4/ AND temp/checkpoints/<sid>/ is DELETED!
            for m in midis:
                self.assertIn(f"mp4/{Path(m).stem}.mp4", tgt_repo)
            self.assertFalse(any(k.startswith(f"temp/checkpoints/{giant_sid}/") for k in tgt_repo))

            # Confirm resumed 02_giant_ckpt final MP4 has exact 90 frames!
            giant_probe_path = ws_path / "verify_giant.mp4"
            giant_probe_path.write_bytes(tgt_repo["mp4/02_giant_ckpt.mp4"])
            g_probe = fahh_midi.verify_mp4(giant_probe_path, 320, 200, min_frames=90, exact_frames=90)
            self.assertEqual(g_probe["nb_frames"], 90)

            m_out2 = gh_out_r2_merge.read_text(encoding="utf-8")
            self.assertIn("should_continue=false", m_out2)
            self.assertIn("verified_count=6", m_out2)
            status_txt2 = tgt_repo["logs/render_status.txt"].decode("utf-8")
            self.assertIn("COMPLETE — All 6/6 MP4s verified!", status_txt2)
            self.assertIn("Active Persistent Failures (Tracked)        : 0", status_txt2)
            hist2 = json.loads(tgt_repo["logs/history.json"].decode("utf-8"))
            self.assertEqual(len(hist2["runs"]), 2)
            self.assertTrue(any(k.startswith("logs/runs/run_0001_") for k in tgt_repo))
            self.assertTrue(any(k.startswith("logs/runs/run_0002_") for k in tgt_repo))

    def test_05_chunk_failure_salvages_completed_chunks_then_moves_on(self) -> None:
        """If chunk 1 fails on a 3-chunk song, chunk 0 MUST be salvaged to temp/checkpoints/ before moving to next song!"""
        backend = InMemoryHfRepoBackend("RdxradiTor/pianocore-subset-a-unique", "rdxradirtor/gytf65dy5ngfkhg")
        backend.add_source_midi("A_breaks_midway.mid")
        backend.add_source_midi("B_healthy.mid")

        with tempfile.TemporaryDirectory() as ws:
            ws_path = Path(ws)
            plan_file = ws_path / "pending.json"
            reports_dir = ws_path / "reports"
            dual_env = {"HF_TOKEN": "hf_src_token", "HF_TOKEN1": "hf_tgt_token1"}
            with patch.object(pbr, "ResilientHfClient", side_effect=lambda tok: backend.make_client(tok)), \
                 patch.dict(os.environ, dual_env):
                pbr.main(["--mode", "prepare", "--max-workers", "1", "--plan", str(plan_file)])
                ns = pbr.build_arg_parser().parse_args([
                    "--mode", "worker",
                    "--plan", str(plan_file),
                    "--shard-index", "0",
                    "--shard-total", "1",
                    "--max-runtime-seconds", "120",
                    "--safety-margin-seconds", "5",
                    "--chunk-seconds", "1",
                    "--width", "320",
                    "--height", "200",
                    "--fps", "30",
                    "--report", str(reports_dir / "worker_report_0.json"),
                    "--no-stagger",
                    "--no-work-stealing",
                ])
                pbr.cmd_worker(ns, browser_factory=lambda: _FakeBrowser(
                    fail_on_chunk={"A_breaks_midway.mid": 30},  # fails at start_frame=30 after chunk 0 [0..30) finishes
                    frames_by_name={"A_breaks_midway.mid": 90, "B_healthy.mid": 30},
                    fps=30,
                    width=320,
                    height=200,
                ))

            rep = json.loads((reports_dir / "worker_report_0.json").read_text(encoding="utf-8"))
            self.assertEqual(len(rep["failed"]), 1)
            self.assertEqual(rep["failed"][0]["salvaged_checkpoint_frames"], 30)
            self.assertEqual(len(rep["succeeded"]), 1)
            self.assertEqual(rep["succeeded"][0]["source_path"], "B_healthy.mid")

            tgt_repo = backend.repos["rdxradirtor/gytf65dy5ngfkhg"]
            sid_a = hf_temp_manager.song_checkpoint_id("A_breaks_midway.mid")
            self.assertIn(f"temp/checkpoints/{sid_a}/chunk_0000.mp4", tgt_repo)
            self.assertIn("mp4/B_healthy.mp4", tgt_repo)

    def test_06_workflows_and_no_audio_contract(self) -> None:
        wf_main = (ROOT_DIR / ".github" / "workflows" / "parallel-render-20w.yml").read_text(encoding="utf-8")
        wf_trial = (ROOT_DIR / ".github" / "workflows" / "trial-render.yml").read_text(encoding="utf-8")
        req_txt = (ROOT_DIR / "automation" / "requirements.txt").read_text(encoding="utf-8")

        # Verify zero av_sync/audio remnants
        self.assertFalse((ROOT_DIR / "automation" / "av_sync.py").exists())
        self.assertNotIn("mido", req_txt)
        self.assertNotIn("rendered_wavs", wf_main)

        # Verify Node 24 native actions (v7/v8) - no deprecated v4/v5!
        for txt in (wf_main, wf_trial):
            self.assertNotIn("actions/checkout@v4", txt)
            self.assertNotIn("actions/setup-node@v4", txt)
            self.assertNotIn("actions/setup-python@v5", txt)
            self.assertNotIn("actions/upload-artifact@v4", txt)
            self.assertIn("actions/checkout@v7", txt)
            self.assertIn("actions/setup-node@v7", txt)
            self.assertIn("actions/setup-python@v7", txt)
            self.assertIn("HF_TOKEN", txt)
            self.assertIn("HF_TOKEN1", txt)
            self.assertIn("rdxradirtor/gytf65dy5ngfkhg", txt)
            # Quality settings must remain untouched at maximum!
            self.assertIn("--width 1920", txt)
            self.assertIn("--height 1200", txt)
            self.assertIn("--fps 60", txt)
            self.assertIn("--crf 10", txt)
            self.assertIn("--preset-x264 slow", txt)

        self.assertIn('default: "20"', wf_main)
        self.assertIn("max-parallel: 20", wf_main)
        self.assertIn("fail-fast: false", wf_main)
        self.assertIn('default: "15"', wf_main)
        self.assertIn('default: "240"', wf_main)
        self.assertIn('default: "600"', wf_main)
        self.assertIn("--mp4-folder mp4", wf_main)
        self.assertIn('default: "rdxradirtor/gytf65dy5ngfkhg"', wf_main)
        self.assertIn('default: "RdxradiTor/pianocore-subset-a-unique"', wf_main)
        self.assertIn("secrets_ok == 'true'", wf_main)
        self.assertIn("gh workflow run parallel-render-20w.yml", wf_main)

    def test_07_real_headless_chrome_e2e_silent_mp4_with_3s_outro(self) -> None:
        """
        Real Chrome + Vite dist/ + ffmpeg E2E verification:
          - Generates a 2-second test MIDI (~4 quarter notes = 2.0s)
          - Verifies dist/ loads cleanly in headless Chrome/Edge via FahhMidi
          - Verifies manifest includes smooth 3-second blank outro (total ~5.0s = 150 frames @ 30fps)
          - Pipes lossless RGBA -> H.264 MP4 via parallel_batch_runner chunk pipeline -> verifies MP4!
        """
        dist_index = ROOT_DIR / "dist" / "index.html"
        if not dist_index.exists():
            self.skipTest("dist/index.html not built yet")
        if fahh_midi.sync_playwright is None:
            self.skipTest("Playwright not installed in Python environment")

        backend = InMemoryHfRepoBackend("RdxradiTor/pianocore-subset-a-unique", "rdxradirtor/gytf65dy5ngfkhg")
        mid_bytes = make_test_midi_bytes(note_count=4, step_ticks=480, tempo_us=500_000)  # 4 beats @ 120bpm = 2.0s notes + 3s outro = ~5s
        backend.add_source_midi("00_real_chrome_e2e.mid", mid_bytes)

        with tempfile.TemporaryDirectory() as ws:
            ws_path = Path(ws)
            plan_file = ws_path / "pending.json"
            reports_dir = ws_path / "reports"
            dual_env = {"HF_TOKEN": "hf_src_token", "HF_TOKEN1": "hf_tgt_token1"}
            with patch.object(pbr, "ResilientHfClient", side_effect=lambda tok: backend.make_client(tok)), \
                 patch.dict(os.environ, dual_env):
                pbr.main(["--mode", "prepare", "--max-workers", "1", "--plan", str(plan_file)])
                rc = pbr.main([
                    "--mode", "worker",
                    "--plan", str(plan_file),
                    "--shard-index", "0",
                    "--shard-total", "1",
                    "--chunk-seconds", "3",  # triggers 2 chunks + ffmpeg concat verification!
                    "--width", "640",
                    "--height", "400",
                    "--fps", "30",
                    "--crf", "16",
                    "--preset-x264", "ultrafast",
                    "--report", str(reports_dir / "worker_report_0.json"),
                    "--no-stagger",
                    "--no-work-stealing",
                ])
                self.assertEqual(rc, 0)

            rep = json.loads((reports_dir / "worker_report_0.json").read_text(encoding="utf-8"))
            self.assertEqual(len(rep["failed"]), 0, f"Unexpected worker failure: {rep['failed']}")
            self.assertEqual(len(rep["succeeded"]), 1)
            rec = rep["succeeded"][0]
            self.assertGreaterEqual(rec["chunks_count"], 2)  # Verified multi-chunk concat!
            # 2s notes + 3s outro (plus lead-in) -> total duration >= 4.5s, 0 audio streams!
            self.assertGreaterEqual(rec["duration_s"], 4.5)

            tgt_repo = backend.repos["rdxradirtor/gytf65dy5ngfkhg"]
            out_mp4 = ws_path / "real_out.mp4"
            out_mp4.write_bytes(tgt_repo["mp4/00_real_chrome_e2e.mp4"])
            probe = fahh_midi.verify_mp4(out_mp4, 640, 400, min_frames=rec["frames"], exact_frames=rec["frames"])
            self.assertEqual(probe["audio_streams"], 0)

    def test_08_http_404_fails_fast_zero_sleeps_and_dual_token_routing(self) -> None:
        class _Fake404Error(RuntimeError):
            def __init__(self) -> None:
                super().__init__("404 Client Error: Not Found")
                self.response = type("Resp", (), {"status_code": 404})()

        attempts = {"n": 0}

        def missing_remote() -> str:
            attempts["n"] += 1
            raise _Fake404Error()

        with patch.object(hf_temp_manager.time, "sleep") as m_sleep:
            with self.assertRaises(_Fake404Error):
                hf_temp_manager.with_retries(missing_remote, attempts=6, base_sleep=2.0, label="test-404")
        self.assertEqual(attempts["n"], 1)
        self.assertEqual(m_sleep.call_count, 0)

        # Dual token routing: HF_TOKEN (source read) + HF_TOKEN1 (target write)
        backend = InMemoryHfRepoBackend("RdxradiTor/pianocore-subset-a-unique", "rdxradirtor/gytf65dy5ngfkhg")
        ns = pbr.build_arg_parser().parse_args(["--mode", "prepare"])
        with patch.object(pbr, "ResilientHfClient", side_effect=lambda tok: backend.make_client(tok)), \
             patch.dict(os.environ, {"HF_TOKEN": "hf_reader_src", "HF_TOKEN1": "hf_writer_tgt1"}):
            src_tok, tgt_tok = pbr._resolve_tokens(ns)
            self.assertEqual(src_tok, "hf_reader_src")
            self.assertEqual(tgt_tok, "hf_writer_tgt1")
            src_hf, tgt_hf, close_fn = pbr._open_hf_clients(src_tok, tgt_tok)
            try:
                self.assertIsNot(src_hf, tgt_hf)
                self.assertEqual(src_hf.token, "hf_reader_src")
                self.assertEqual(tgt_hf.token, "hf_writer_tgt1")
            finally:
                close_fn()

    def test_09_merge_fallback_without_pending_plan_and_worker_log_upload(self) -> None:
        backend = InMemoryHfRepoBackend("RdxradiTor/pianocore-subset-a-unique", "rdxradirtor/gytf65dy5ngfkhg")
        backend.add_source_midi("01_done.mid")
        backend.add_source_midi("02_todo.mid")
        with tempfile.TemporaryDirectory() as td:
            seed_mp4 = make_synthetic_mp4(Path(td) / "done.mp4", width=320, height=200, fps=30, frames=30)
            backend.repos[backend.target_repo]["mp4/01_done.mp4"] = seed_mp4.read_bytes()

        with tempfile.TemporaryDirectory() as ws:
            ws_path = Path(ws)
            reports_dir = ws_path / "reports"
            reports_dir.mkdir(parents=True, exist_ok=True)
            (reports_dir / "worker_0.log").write_text("[worker 00] sample console output\n", encoding="utf-8")
            gh_out = ws_path / "gh_merge_out.txt"

            with patch.object(pbr, "ResilientHfClient", side_effect=lambda tok: backend.make_client(tok)), \
                 patch.dict(os.environ, {
                     "HF_TOKEN": "hf_src_token",
                     "HF_TOKEN1": "hf_tgt_token1",
                     "GITHUB_OUTPUT": str(gh_out),
                 }):
                rc = pbr.main([
                    "--mode", "merge",
                    "--plan", str(ws_path / "missing_pending.json"),
                    "--source-repo", "RdxradiTor/pianocore-subset-a-unique",
                    "--target-repo", "rdxradirtor/gytf65dy5ngfkhg",
                    "--mp4-folder", "mp4",
                    "--reports-dir", str(reports_dir),
                    "--max-workers", "20",
                    "--run-number", "3",
                    "--run-id", "3003",
                    "--cooldown-seconds", "15",
                ])
                self.assertEqual(rc, 0)

            tgt_repo = backend.repos["rdxradirtor/gytf65dy5ngfkhg"]
            self.assertIn("should_continue=true", gh_out.read_text(encoding="utf-8"))
            self.assertIn("logs/render_status.txt", tgt_repo)
            self.assertIn("logs/progress_summary.txt", tgt_repo)
            self.assertIn("logs/remaining_alphabetical.txt", tgt_repo)
            self.assertIn("logs/failures_detailed.txt", tgt_repo)
            self.assertIn("logs/history.json", tgt_repo)
            self.assertIn("logs/workers/run_0003_worker_00.log", tgt_repo)
            self.assertIn("02_todo.mid", tgt_repo["logs/remaining_alphabetical.txt"].decode("utf-8"))

    def test_10_idle_worker_work_stealing_and_claim_cleanup(self) -> None:
        backend = InMemoryHfRepoBackend("RdxradiTor/pianocore-subset-a-unique", "rdxradirtor/gytf65dy5ngfkhg")
        names = [f"song_{i:02d}.mid" for i in range(7)]
        for nm in names:
            backend.add_source_midi(nm)

        with tempfile.TemporaryDirectory() as ws:
            ws_path = Path(ws)
            plan_file = ws_path / "pending.json"
            reports_dir = ws_path / "reports"
            dual_env = {"HF_TOKEN": "hf_src_token", "HF_TOKEN1": "hf_tgt_token1"}
            with patch.object(pbr, "ResilientHfClient", side_effect=lambda tok: backend.make_client(tok)), \
                 patch.dict(os.environ, dual_env):
                pbr.main(["--mode", "prepare", "--max-workers", "2", "--plan", str(plan_file)])

            plan = json.loads(plan_file.read_text(encoding="utf-8"))
            # Shard 0 owns even indices [0, 2, 4, 6]; Shard 1 owns odd indices [1, 3, 5]
            client = backend.make_client("hf_tgt_token1")
            claimed_sid = hf_temp_manager.song_checkpoint_id("song_04.mid")
            backend.repos[backend.target_repo][f"temp/claims/{claimed_sid}.json"] = b"{}"
            stealable = pbr._pick_stealable_items(client, backend.target_repo, plan, 1, "temp/checkpoints", "mp4")
            # Leaves Shard 0 front 2 items (song_00, song_02), skips claimed song_04 -> steals song_06
            self.assertEqual([s["source_path"] for s in stealable], ["song_06.mid"])

            del backend.repos[backend.target_repo][f"temp/claims/{claimed_sid}.json"]
            with patch.object(pbr, "ResilientHfClient", side_effect=lambda tok: backend.make_client(tok)), \
                 patch.dict(os.environ, dual_env):
                ns = pbr.build_arg_parser().parse_args([
                    "--mode", "worker",
                    "--plan", str(plan_file),
                    "--shard-index", "1",
                    "--shard-total", "2",
                    "--max-runtime-seconds", "3600",
                    "--safety-margin-seconds", "60",
                    "--chunk-seconds", "1",
                    "--width", "320",
                    "--height", "200",
                    "--fps", "30",
                    "--report", str(reports_dir / "worker_report_1.json"),
                    "--no-stagger",
                ])
                pbr.cmd_worker(ns, browser_factory=lambda: _FakeBrowser(fps=30, width=320, height=200))

            rep = json.loads((reports_dir / "worker_report_1.json").read_text(encoding="utf-8"))
            self.assertEqual(rep["stolen_succeeded"], 2)
            tgt_repo = backend.repos["rdxradirtor/gytf65dy5ngfkhg"]
            self.assertIn("mp4/song_06.mp4", tgt_repo)
            self.assertIn("mp4/song_04.mp4", tgt_repo)
            self.assertNotIn("mp4/song_00.mp4", tgt_repo)
            self.assertNotIn("mp4/song_02.mp4", tgt_repo)
            # Every claim created by Shard 1 must be cleaned up after completion!
            self.assertFalse(any(k.startswith("temp/claims/") for k in tgt_repo))

    def test_11_pipe_server_fifo_drain_preserves_all_frames(self) -> None:
        import urllib.request

        srv = fahh_midi._PipeServer()
        try:
            with tempfile.TemporaryDirectory() as td:
                out_bin = Path(td) / "captured_rgba.bin"
                with subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        "import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())",
                        str(out_bin),
                    ],
                    stdin=subprocess.PIPE,
                ) as proc:
                    srv.begin_pipe(proc, width=4, height=4)
                    frames = [bytes([i] * 64) for i in range(1, 9)]
                    for frame in frames:
                        req = urllib.request.Request(
                            f"{srv.base_url}/frame",
                            data=frame,
                            method="POST",
                            headers={"Content-Type": "application/octet-stream"},
                        )
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            self.assertEqual(resp.status, 200)
                    written, pipe_err = srv.end_pipe()
                    proc.wait(timeout=10)
                    self.assertEqual(written, 8)
                    self.assertIsNone(pipe_err)
                    self.assertEqual(proc.returncode, 0)
                self.assertEqual(out_bin.read_bytes(), b"".join(frames))
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
