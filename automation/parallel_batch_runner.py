#!/usr/bin/env python3
"""
Parallel 20-Worker Checkpointed Batch Renderer (`rdxradirtor/gytf65dy5ngfkhg`)
===============================================================================

Streams all 1,517 MIDIs strictly alphabetically from `RdxradiTor/pianocore-subset-a-unique`
(read via `HF_TOKEN`) into lossless-quality silent 16:10 (`1920x1200 @ 60fps`,
`-crf 10 -preset slow`) MP4s inside `rdxradirtor/gytf65dy5ngfkhg` (write via `HF_TOKEN1`).

Destination folder structure inside `rdxradirtor/gytf65dy5ngfkhg`:
  - `mp4/<exact relative stem>.mp4`          Verified final MP4 videos
  - `temp/checkpoints/<song_id>/...`         Chunked multi-session checkpoints
  - `temp/claims/<song_id>.json`             Idle work-stealing TTL claims
  - `logs/render_status.txt`                 Supreme A->Z #0001..#1517 master ledger
  - `logs/progress_summary.txt`              Before / this-run / remaining dashboard
  - `logs/remaining_alphabetical.txt`        Strict A->Z queue of remaining songs
  - `logs/failures_detailed.txt`             Full diagnostics for every failed MIDI
  - `logs/batch_status.json`, `logs/failures.json`, `logs/completed.json`,
    `logs/history.json`, `logs/runs/run_NNNN_<ts>.txt`, `logs/workers/...`

Zero visual or encoder quality settings are altered. Speed and reliability gains
come strictly from eliminating wasted sleeps/waits:
  - Immediate fail-fast on HTTP 404 (fixes 2 min/song wasted sleeping).
  - Non-blocking background HF commits + next-MIDI prefetching.
  - Predictive chunk-duration deadline guard + immediate SIGTERM pipe abort & salvage.
  - Idle shard work-stealing (front-to-back owners, back-to-front stealers + TTL claims).
  - Recoverable `merge` fallback even if `prepare` hits a transient failure.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import posixpath
import queue
import random
import shutil
import signal
import sys
import tempfile
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from huggingface_hub.errors import HfHubHTTPError

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hf_temp_manager import (  # noqa: E402
    MIN_VALID_MP4_BYTES,
    ResilientHfClient,
    TempLocation,
    ensure_free_disk_bytes,
    is_midi_file,
    map_midi_to_mp4_path,
    sha256_file,
    song_checkpoint_id,
    utc_now,
    with_retries,
)

DEFAULT_SOURCE_REPO = "RdxradiTor/pianocore-subset-a-unique"
DEFAULT_TARGET_REPO = "rdxradirtor/gytf65dy5ngfkhg"
DEFAULT_MP4_FOLDER = "mp4"
DEFAULT_TEMP_PREFIX = "temp/checkpoints"
DEFAULT_CLAIMS_PREFIX = "temp/claims"

DEFAULT_FPS = 60
DEFAULT_WIDTH = 1920
DEFAULT_HEIGHT = 1200
DEFAULT_CRF = 10
DEFAULT_PRESET_X264 = "slow"
DEFAULT_CHUNK_SECONDS = 15
DEFAULT_MAX_WORKERS = 20
DEFAULT_MAX_RUNTIME_SECONDS = 18000  # 5h graceful cutoff (well inside 6h GitHub cap)
DEFAULT_SAFETY_MARGIN_SECONDS = 480  # 8m buffer to flush commits & checkpoints safely
DEFAULT_CHECKPOINT_INTERVAL_SECONDS = 600  # async remote checkpoint flush every 10m
DEFAULT_CHECKPOINT_INTERVAL_CHUNKS = 2
DEFAULT_COMMIT_BATCH = 2
DEFAULT_STAGE_MAX_BYTES = 1200 * 1024 * 1024  # 1.2 GiB local staging ceiling
DEFAULT_STALL_TIMEOUT_SECONDS = 240.0
DEFAULT_COOLDOWN_SECONDS = 15
CLAIM_TTL_SECONDS = 4 * 3600
MIN_FREE_DISK_BYTES = 3 * 1024 * 1024 * 1024  # 3 GiB safety headroom


def utc_compact() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def ist_now_str() -> str:
    ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    return ist.strftime("%Y-%m-%d %H:%M:%S IST")


def _parse_iso_utc(ts: str) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.strptime(ts.strip(), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _is_recent_iso(ts: str, ttl_seconds: float) -> bool:
    dt = _parse_iso_utc(ts)
    if dt is None:
        return False
    return (datetime.now(timezone.utc) - dt).total_seconds() < ttl_seconds


def set_github_outputs(pairs: dict[str, Any]) -> None:
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if not gh_out:
        return
    with open(gh_out, "a", encoding="utf-8") as fh:
        for k, v in pairs.items():
            fh.write(f"{k}={v}\n")


def _resolve_tokens(args: argparse.Namespace) -> tuple[str, str]:
    """Return `(source_token, target_token)` supporting `HF_TOKEN` (read) and `HF_TOKEN1` (write)."""
    src_tok = (getattr(args, "source_token", None) or os.environ.get("HF_TOKEN") or "").strip()
    tgt_tok = (getattr(args, "target_token", None) or os.environ.get("HF_TOKEN1") or src_tok).strip()
    if not src_tok and tgt_tok:
        src_tok = tgt_tok
    if not src_tok or not tgt_tok:
        raise SystemExit(
            "Both HF_TOKEN (source dataset read) and HF_TOKEN1 (target dataset write) "
            "environment variables are required."
        )
    return src_tok, tgt_tok


def _open_hf_clients(source_token: str, target_token: str) -> tuple[Any, Any, Callable[[], None]]:
    """Open separate read (source) and write (target) HF clients, or share one when tokens match."""
    src_hf = ResilientHfClient(source_token)
    if target_token == source_token:
        return src_hf, src_hf, src_hf.close
    tgt_hf = ResilientHfClient(target_token)

    def _close_both() -> None:
        src_hf.close()
        tgt_hf.close()

    return src_hf, tgt_hf, _close_both


def compute_shard_owner(position: int, shard_total: int, *, rotation: int = 0) -> int:
    if shard_total <= 0:
        raise ValueError("shard_total must be positive")
    return (position + rotation) % shard_total


def shard_items(
    items: list[dict[str, Any]],
    shard_index: int,
    shard_total: int,
    *,
    rotation: int = 0,
) -> list[dict[str, Any]]:
    """Deterministic disjoint partitioning across workers with cross-run shard rotation."""
    if shard_total <= 0:
        raise ValueError("shard_total must be positive")
    if shard_index < 0 or shard_index >= shard_total:
        raise ValueError("shard_index out of range")
    return [
        item
        for idx, item in enumerate(items)
        if compute_shard_owner(idx, shard_total, rotation=rotation) == shard_index
    ]


def resolve_target_and_temp(
    tgt_hf: Any,
    requested_repo: str,
    *,
    temp_prefix: str = DEFAULT_TEMP_PREFIX,
) -> tuple[str, TempLocation]:
    """
    Bind BOTH final videos (`mp4/`), logs (`logs/`), and temporary checkpoints (`temp/checkpoints/`)
    to `requested_repo` (`rdxradirtor/gytf65dy5ngfkhg`), creating it cleanly if absent.
    """
    username = tgt_hf.whoami_username()
    if not username:
        raise RuntimeError("Target HF token (HF_TOKEN1) did not resolve to a valid Hugging Face account.")

    is_private: Optional[bool] = None
    exists = False
    try:
        info = with_retries(
            lambda: tgt_hf.api.repo_info(repo_id=requested_repo, repo_type="dataset", token=tgt_hf.token),
            attempts=4,
            label="check-target-repo",
        )
        exists = True
        is_private = bool(getattr(info, "private", False))
    except HfHubHTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            exists = False
        else:
            raise
    except Exception as exc:
        if "404" in str(exc) or "Not Found" in str(exc):
            exists = False
        else:
            raise

    if not exists:
        try:
            with_retries(
                lambda: tgt_hf.api.create_repo(
                    repo_id=requested_repo,
                    repo_type="dataset",
                    private=False,
                    exist_ok=True,
                    token=tgt_hf.token,
                ),
                attempts=4,
                label="create-target-public",
            )
            is_private = False
        except Exception as pub_err:
            print(
                f"[hf] Public repo create failed for '{requested_repo}' ({pub_err}); trying private...",
                file=sys.stderr,
                flush=True,
            )
            with_retries(
                lambda: tgt_hf.api.create_repo(
                    repo_id=requested_repo,
                    repo_type="dataset",
                    private=True,
                    exist_ok=True,
                    token=tgt_hf.token,
                ),
                attempts=3,
                label="create-target-private",
            )
            is_private = True

    with_retries(
        lambda: tgt_hf.api.create_commit(
            repo_id=requested_repo,
            repo_type="dataset",
            operations=[],
            commit_message=f"Verify write access to {requested_repo} (mp4/temp/logs)",
            token=tgt_hf.token,
        ),
        attempts=5,
        label="verify-target-write",
    )

    temp_loc = TempLocation(
        repo_id=requested_repo,
        root_prefix=temp_prefix.strip().strip("/"),
        is_dedicated_repo=False,
        is_private=is_private,
        note=f"Using '{requested_repo}/{temp_prefix.strip().strip('/')}/' inside target repo",
    )
    return requested_repo, temp_loc


def plan_alphabetical_batches(
    catalog: list[dict[str, Any]],
    previous_failures: dict[str, dict[str, Any]],
    checkpoint_docs: Optional[dict[str, dict[str, Any]]] = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """
    Order all uncompleted MIDIs in strict alphabetical priority tiers:
      1) Resumable multi-session checkpoints (`temp/checkpoints/<sid>/`) — finish partial videos first.
      2) Fresh MIDIs (`attempts == 0`) — strictly alphabetical #0001..#N.
      3) Deferred previously-failed MIDIs (`attempts > 0`) — sorted by `(attempts, alpha_index)`
         so persistent corrupt/problematic MIDIs never block healthy renders yet keep retrying.
    """
    completed_items: list[dict[str, Any]] = []
    resumable: list[dict[str, Any]] = []
    fresh: list[dict[str, Any]] = []
    deferred_failed: list[dict[str, Any]] = []

    ckpt_map = checkpoint_docs or {}

    for entry in catalog:
        src = entry["source_path"]
        dst = entry["target_path"]
        sid = entry["song_id"]
        if entry.get("is_completed"):
            completed_items.append(dict(entry))
            continue

        prev = previous_failures.get(src) or {}
        attempts = int(prev.get("attempts", 0)) if prev else 0
        last_err = prev.get("last_error") if prev else None
        last_shard = prev.get("shard") if prev else None
        has_ckpt = bool(entry.get("has_temp_checkpoint"))
        ckpt_info = ckpt_map.get(sid) or {}

        item = {
            "alpha_index": int(entry["alpha_index"]),
            "song_id": sid,
            "source_path": src,
            "target_path": dst,
            "midi_size_bytes": int(entry.get("midi_size_bytes", 0)),
            "attempts": attempts,
            "last_error": last_err,
            "last_failed_shard": last_shard,
            "has_temp_checkpoint": has_ckpt,
            "checkpoint_chunks_done": len(ckpt_info.get("completed_chunks", [])) if isinstance(ckpt_info, dict) else 0,
            "checkpoint_total_frames": int(ckpt_info.get("total_frames", 0)) if isinstance(ckpt_info, dict) else 0,
            "checkpoint_next_frame": int(ckpt_info.get("next_frame", 0)) if isinstance(ckpt_info, dict) else 0,
        }

        if has_ckpt:
            item["queue_bucket"] = "resumable_checkpoint"
            resumable.append(item)
        elif attempts > 0:
            item["queue_bucket"] = "retry_deferred"
            deferred_failed.append(item)
        else:
            item["queue_bucket"] = "fresh_alphabetical"
            fresh.append(item)

    resumable.sort(key=lambda x: x["alpha_index"])
    fresh.sort(key=lambda x: x["alpha_index"])
    deferred_failed.sort(key=lambda x: (x["attempts"], x["alpha_index"]))

    pending = resumable + fresh + deferred_failed
    stats = {
        "total_source_count": len(catalog),
        "completed_count": len(completed_items),
        "resumable_checkpoint_count": len(resumable),
        "fresh_pending_count": len(fresh),
        "deferred_failed_count": len(deferred_failed),
        "pending_count": len(pending),
    }
    return pending, completed_items, stats


# ---------------------------------------------------------------------- Mode: PREPARE
def cmd_prepare(args: argparse.Namespace) -> int:
    source_token, target_token = _resolve_tokens(args)
    src_hf, tgt_hf, close_fn = _open_hf_clients(source_token, target_token)
    try:
        target_repo, temp_loc = resolve_target_and_temp(
            tgt_hf, args.target_repo, temp_prefix=args.temp_prefix
        )
        catalog, scan_meta = src_hf.scan_all_midis_alphabetical(
            args.source_repo,
            target_repo,
            mp4_folder=args.mp4_folder,
            temp_prefix=temp_loc.root_prefix,
            min_mp4_bytes=MIN_VALID_MP4_BYTES,
            target_client=tgt_hf,
        )

        # Read persistent state from target HF logs/
        failures_doc, fail_status = tgt_hf.read_json_with_status(target_repo, "logs/failures.json")
        if fail_status == "corrupt":
            print("[prepare] WARNING: logs/failures.json was corrupt; resetting cleanly.", file=sys.stderr, flush=True)
            failures_doc = {}
        prev_failures: dict[str, dict[str, Any]] = (
            failures_doc.get("failures", {}) if isinstance(failures_doc, dict) else {}
        )

        prior_batch, _ = tgt_hf.read_json_with_status(target_repo, "logs/batch_status.json")
        history_doc, _ = tgt_hf.read_json_with_status(target_repo, "logs/history.json")
        prior_runs = history_doc.get("runs", []) if isinstance(history_doc, dict) else []

        # Fetch lightweight checkpoint metadata for resumable big videos
        checkpoint_docs: dict[str, dict[str, Any]] = {}
        for cent in catalog:
            if cent.get("has_temp_checkpoint"):
                sid = cent["song_id"]
                cpath = f"{temp_loc.root_prefix}/{sid}/checkpoint.json"
                cdoc, cstat = tgt_hf.read_json_with_status(target_repo, cpath)
                if cstat == "ok" and isinstance(cdoc, dict):
                    checkpoint_docs[sid] = cdoc

        pending, completed, stats = plan_alphabetical_batches(
            catalog, prev_failures, checkpoint_docs=checkpoint_docs
        )

        num_workers = min(max(1, args.max_workers), len(pending)) if pending else 0
        run_number = max(1, int(args.run_number))
        rotation = (run_number - 1) % num_workers if num_workers > 0 else 0

        for qpos, pitem in enumerate(pending):
            pitem["queue_pos"] = qpos
            pitem["assigned_shard"] = (
                compute_shard_owner(qpos, num_workers, rotation=rotation) if num_workers > 0 else None
            )

        plan = {
            "plan_version": 3,
            "generated_at": utc_now(),
            "run_number": run_number,
            "run_id": str(getattr(args, "run_id", "") or ""),
            "rotation": rotation,
            "source_repo": args.source_repo,
            "target_repo": target_repo,
            "mp4_folder": args.mp4_folder,
            "temp_prefix": temp_loc.root_prefix,
            "total_source_count": stats["total_source_count"],
            "already_completed_count": stats["completed_count"],
            "resumable_checkpoint_count": stats["resumable_checkpoint_count"],
            "fresh_pending_count": stats["fresh_pending_count"],
            "deferred_failed_count": stats["deferred_failed_count"],
            "pending_count": stats["pending_count"],
            "num_workers": num_workers,
            "prior_batch_status": prior_batch if isinstance(prior_batch, dict) else {},
            "prior_runs_count": len(prior_runs),
            "catalog": catalog,
            "items": pending,
            "previous_failures": prev_failures,
            "checkpoint_docs": checkpoint_docs,
        }

        plan_path = Path(args.plan)
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        plan_path.write_text(json.dumps(plan, indent=2), encoding="utf-8")

        matrix_list = list(range(num_workers))
        print(
            f"[prepare] Run #{run_number} | source={args.source_repo} ({stats['total_source_count']} MIDIs A->Z) | "
            f"target={target_repo}/{args.mp4_folder}/ | uploaded_before={stats['completed_count']} | "
            f"remaining={stats['pending_count']} (resumable={stats['resumable_checkpoint_count']}, "
            f"fresh={stats['fresh_pending_count']}, retry_deferred={stats['deferred_failed_count']}) | "
            f"workers={num_workers} (rotation={rotation}) | prior_runs={len(prior_runs)}",
            flush=True,
        )
        set_github_outputs(
            {
                "target_repo": target_repo,
                "total_count": stats["total_source_count"],
                "completed_count": stats["completed_count"],
                "pending_count": stats["pending_count"],
                "resumable_count": stats["resumable_checkpoint_count"],
                "failed_count": stats["deferred_failed_count"],
                "num_workers": num_workers,
                "has_work": str(num_workers > 0).lower(),
                "matrix": json.dumps(matrix_list),
            }
        )
    finally:
        close_fn()
    return 0


# ---------------------------------------------------------------------- Worker Helpers
def _default_browser_factory(fps: int, width: int, height: int, stall_timeout_s: float) -> Any:
    from fahh_midi import FahhMidi

    fm = FahhMidi(
        viewport=(width, height),
        startup_settings={"video": {"fps": fps, "width": width, "height": height}},
        timeout_s=180,
        stall_timeout_s=stall_timeout_s,
    )
    fm.start()
    fm.update({"video": {"fps": fps, "width": width, "height": height}})
    return fm


class _AsyncRepoCommitter:
    """
    Single background HF uploader per worker shard so chunk checkpoints and completed
    MP4 uploads overlap with Chromium rendering without contention or blocking.
    """

    def __init__(self, tgt_hf: Any, target_repo: str, shard_index: int) -> None:
        self.tgt_hf = tgt_hf
        self.target_repo = target_repo
        self.shard_index = shard_index
        self._q: "queue.Queue[Optional[tuple[Callable[[], Any], Optional[Callable[[], None]]]]]" = queue.Queue()
        self._lock = threading.Lock()
        self._errors: list[Exception] = []
        self._pending_tasks = 0
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while True:
            item = self._q.get()
            try:
                if item is None:
                    break
                fn, on_done = item
                try:
                    fn()
                    if on_done is not None:
                        on_done()
                except Exception as exc:
                    with self._lock:
                        self._errors.append(exc)
                    print(
                        f"[worker {self.shard_index}] [bg-upload] ERROR: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
            finally:
                with self._lock:
                    if self._pending_tasks > 0:
                        self._pending_tasks -= 1
                self._q.task_done()

    def submit(self, fn: Callable[[], Any], *, on_done: Optional[Callable[[], None]] = None) -> None:
        with self._lock:
            self._pending_tasks += 1
        self._q.put((fn, on_done))

    def pending_count(self) -> int:
        with self._lock:
            return self._pending_tasks

    def wait_and_raise(self, timeout: Optional[float] = None) -> None:
        """Wait for all queued background commits and re-raise any upload error."""
        if timeout is None:
            self._q.join()
        else:
            deadline = time.monotonic() + timeout
            while self.pending_count() > 0 and time.monotonic() < deadline:
                time.sleep(0.25)
        with self._lock:
            if self._errors:
                err = self._errors.pop(0)
                raise err

    def close(self) -> None:
        self._q.put(None)
        self._thread.join(timeout=30.0)


def _restore_remote_checkpoint(
    tgt_hf: Any,
    target_repo: str,
    song_temp_prefix: str,
    song_dir: Path,
    *,
    expected_width: int,
    expected_height: int,
    expected_fps: int,
    expected_total_frames: int,
    expected_chunk_frames: int,
    check_remote: bool = True,
) -> tuple[list[dict[str, Any]], set[str], bool]:
    """
    Restore contiguous verified 15s chunks from `<target_repo>/temp/checkpoints/<sid>/`.
    Returns `(valid_chunks, uploaded_chunk_filenames, remote_checkpoint_existed)`.
    """
    from fahh_midi import verify_mp4

    if not check_remote:
        return [], set(), False

    ckpt_path = f"{song_temp_prefix}/checkpoint.json"
    doc, status = tgt_hf.read_json_with_status(target_repo, ckpt_path)
    if status != "ok" or not isinstance(doc, dict):
        return [], set(), False

    if (
        int(doc.get("width", -1)) != expected_width
        or int(doc.get("height", -1)) != expected_height
        or int(doc.get("fps", -1)) != expected_fps
        or int(doc.get("total_frames", -1)) != expected_total_frames
        or int(doc.get("chunk_frames", -1)) != expected_chunk_frames
    ):
        print(
            f"[checkpoint] Layout changed ({doc.get('width')}x{doc.get('height')}@{doc.get('fps')}, "
            f"frames={doc.get('total_frames')}); ignoring stale checkpoint.",
            flush=True,
        )
        return [], set(), True

    raw_chunks = doc.get("completed_chunks", [])
    if not isinstance(raw_chunks, list) or not raw_chunks:
        return [], set(), True

    raw_chunks_sorted = sorted(raw_chunks, key=lambda c: int(c.get("index", 0)))
    valid_chunks: list[dict[str, Any]] = []
    uploaded_names: set[str] = set()
    expected_start = 0

    for expected_idx, cmeta in enumerate(raw_chunks_sorted):
        if int(cmeta.get("index", -1)) != expected_idx:
            break
        s_f = int(cmeta.get("start_frame", -1))
        e_f = int(cmeta.get("end_frame", -1))
        fname = str(cmeta.get("filename", f"chunk_{expected_idx:04d}.mp4"))
        if s_f != expected_start or e_f <= s_f or e_f > expected_total_frames:
            break

        local_chunk = song_dir / fname
        remote_chunk = f"{song_temp_prefix}/{fname}"
        try:
            ensure_free_disk_bytes(song_dir, MIN_FREE_DISK_BYTES, label="restore-checkpoint-chunk")
            tgt_hf.download_file(
                target_repo,
                remote_chunk,
                local_chunk,
                prefer_raw=False,
                expected_min_bytes=512,
                expected_sha256=cmeta.get("sha256"),
            )
            verify_mp4(
                local_chunk,
                expected_width,
                expected_height,
                min_frames=e_f - s_f,
                exact_frames=e_f - s_f,
            )
        except Exception as exc:
            print(
                f"[checkpoint] Chunk {fname} failed verification ({exc}); resuming from frame {expected_start}.",
                file=sys.stderr,
                flush=True,
            )
            local_chunk.unlink(missing_ok=True)
            break

        valid_chunks.append(
            {
                "index": expected_idx,
                "start_frame": s_f,
                "end_frame": e_f,
                "filename": fname,
                "sha256": str(cmeta.get("sha256") or sha256_file(local_chunk)),
                "bytes": int(local_chunk.stat().st_size),
                "local_path": str(local_chunk),
            }
        )
        uploaded_names.add(fname)
        expected_start = e_f

    print(
        f"[checkpoint] Restored {len(valid_chunks)} verified chunk(s) -> frame {expected_start}/{expected_total_frames}",
        flush=True,
    )
    return valid_chunks, uploaded_names, True


def _build_checkpoint_doc_and_files(
    song_temp_prefix: str,
    song_dir: Path,
    *,
    source_path: str,
    target_path: str,
    song_id: str,
    alpha_index: int,
    width: int,
    height: int,
    fps: int,
    crf: int,
    preset: str,
    total_frames: int,
    chunk_frames: int,
    completed_chunks: list[dict[str, Any]],
    uploaded_names: set[str],
    shard_index: int,
    reason: str,
    snapshot_seq: int,
) -> tuple[dict[str, Any], list[tuple[Path, str]], list[str], Path]:
    next_frame = int(completed_chunks[-1]["end_frame"]) if completed_chunks else 0
    ckpt_doc = {
        "song_id": song_id,
        "alpha_index": alpha_index,
        "source_path": source_path,
        "target_path": target_path,
        "width": width,
        "height": height,
        "fps": fps,
        "crf": crf,
        "preset": preset,
        "total_frames": total_frames,
        "chunk_frames": chunk_frames,
        "completed_chunks": [
            {
                "index": c["index"],
                "start_frame": c["start_frame"],
                "end_frame": c["end_frame"],
                "filename": c["filename"],
                "sha256": c["sha256"],
                "bytes": c["bytes"],
            }
            for c in completed_chunks
        ],
        "next_frame": next_frame,
        "progress_pct": round((100.0 * next_frame / total_frames), 2) if total_frames > 0 else 0.0,
        "last_shard": shard_index,
        "save_reason": reason,
        "updated_at": utc_now(),
    }

    ckpt_snap = song_dir / f".checkpoint_snap_{snapshot_seq}.json"
    ckpt_snap.write_text(json.dumps(ckpt_doc, indent=2), encoding="utf-8")

    files_to_commit: list[tuple[Path, str]] = []
    new_names: list[str] = []
    for c in completed_chunks:
        fname = str(c["filename"])
        if fname not in uploaded_names:
            lpath = Path(c["local_path"])
            if lpath.exists():
                files_to_commit.append((lpath, f"{song_temp_prefix}/{fname}"))
                new_names.append(fname)

    files_to_commit.append((ckpt_snap, f"{song_temp_prefix}/checkpoint.json"))
    return ckpt_doc, files_to_commit, new_names, ckpt_snap


def _upload_checkpoint_state(
    tgt_hf: Any,
    target_repo: str,
    song_temp_prefix: str,
    song_dir: Path,
    *,
    source_path: str,
    target_path: str,
    song_id: str,
    alpha_index: int,
    width: int,
    height: int,
    fps: int,
    crf: int,
    preset: str,
    total_frames: int,
    chunk_frames: int,
    completed_chunks: list[dict[str, Any]],
    uploaded_names: set[str],
    shard_index: int,
    reason: str,
    committer: Optional[_AsyncRepoCommitter] = None,
    sync: bool = True,
    snapshot_seq: int = 0,
) -> dict[str, Any]:
    """Commit newly completed chunks + updated checkpoint.json (synchronously or via background committer)."""
    ckpt_doc, files_to_commit, new_names, ckpt_snap = _build_checkpoint_doc_and_files(
        song_temp_prefix,
        song_dir,
        source_path=source_path,
        target_path=target_path,
        song_id=song_id,
        alpha_index=alpha_index,
        width=width,
        height=height,
        fps=fps,
        crf=crf,
        preset=preset,
        total_frames=total_frames,
        chunk_frames=chunk_frames,
        completed_chunks=completed_chunks,
        uploaded_names=uploaded_names,
        shard_index=shard_index,
        reason=reason,
        snapshot_seq=snapshot_seq,
    )
    msg = (
        f"Checkpoint shard {shard_index}: {source_path} "
        f"({ckpt_doc['next_frame']}/{total_frames}f, +{len(new_names)} chunks, {reason})"
    )

    def _do_commit() -> None:
        try:
            tgt_hf.commit_files(
                target_repo,
                files_to_commit,
                commit_message=msg,
                verify_first_path=True,
            )
            print(
                f"[worker {shard_index}] [checkpoint saved] {source_path} -> "
                f"{ckpt_doc['next_frame']}/{total_frames} frames ({ckpt_doc['progress_pct']:.1f}%) "
                f"in {target_repo}/{song_temp_prefix}/ ({reason})",
                flush=True,
            )
        finally:
            ckpt_snap.unlink(missing_ok=True)

    # Mark reserved optimistically so parallel next enqueue won't re-upload the exact same chunk
    uploaded_names.update(new_names)
    if committer is not None and not sync:
        committer.submit(_do_commit)
    else:
        _do_commit()
    return ckpt_doc


def _render_song_with_checkpoint(
    *,
    src_hf: Any,
    tgt_hf: Any,
    item: dict[str, Any],
    source_repo: str,
    target_repo: str,
    temp_prefix: str,
    shard_index: int,
    item_idx: int,
    total_shard_items: int,
    fps: int,
    width: int,
    height: int,
    crf: int,
    preset: str,
    chunk_seconds: int,
    stall_timeout_s: float,
    log_interval_s: float,
    checkpoint_interval_s: float,
    deadline_mono: float,
    safety_margin_s: float,
    stop_flag: Callable[[], bool],
    work_dir: Path,
    browser_ref: dict[str, Any],
    browser_factory: Callable[[], Any],
    prefetched_mid: Optional[Path] = None,
    committer: Optional[_AsyncRepoCommitter] = None,
    chunk_durations: Optional[collections.deque[float]] = None,
) -> tuple[str, dict[str, Any]]:
    """
    Render one MIDI across 15s frame-exact chunks with multi-session checkpoint recovery.
    Uses prefetched MIDI if available, predictive chunk-fit deadline guard, async checkpoint
    flushing, and immediate signal/SIGKILL salvage.
    """
    from fahh_midi import concat_mp4_chunks, verify_mp4

    src = str(item["source_path"])
    dst = str(item["target_path"])
    sid = str(item.get("song_id") or song_checkpoint_id(src))
    alpha_idx = int(item.get("alpha_index", 0))
    song_temp_prefix = f"{temp_prefix.strip().strip('/')}/{sid}"

    song_dir = work_dir / f"song_{sid}"
    if song_dir.exists():
        shutil.rmtree(song_dir, ignore_errors=True)
    song_dir.mkdir(parents=True, exist_ok=True)

    ensure_free_disk_bytes(song_dir, MIN_FREE_DISK_BYTES, label=f"start:{src}")

    local_mid = song_dir / posixpath.basename(src)
    if prefetched_mid is not None and prefetched_mid.exists() and prefetched_mid.stat().st_size >= 16:
        shutil.move(str(prefetched_mid), str(local_mid))
    else:
        src_hf.download_file(source_repo, src, local_mid, prefer_raw=True, expected_min_bytes=16)

    def ensure_browser() -> Any:
        if browser_ref.get("fm") is None:
            browser_ref["fm"] = browser_factory()
        return browser_ref["fm"]

    fm = ensure_browser()
    song_info = fm.load_midi(local_mid)
    manifest = fm.api("getSyncManifest")
    v_meta = manifest["video"]
    m_width = int(v_meta["width"])
    m_height = int(v_meta["height"])
    m_fps = int(v_meta["fps"])
    total_frames = int(v_meta["totalFrames"])
    outro_s = float(v_meta.get("outroSeconds", 3.0))

    if m_width != width or m_height != height or m_fps != fps:
        fm.update({"video": {"width": width, "height": height, "fps": fps}})
        manifest = fm.api("getSyncManifest")
        v_meta = manifest["video"]
        m_width = int(v_meta["width"])
        m_height = int(v_meta["height"])
        m_fps = int(v_meta["fps"])
        total_frames = int(v_meta["totalFrames"])

    chunk_frames = max(m_fps, int(chunk_seconds) * m_fps)

    # Only hit HF for checkpoint.json if prepare indicated one OR this song is being retried/stolen
    check_remote_ckpt = bool(item.get("has_temp_checkpoint") or item.get("_force_ckpt_check"))
    completed_chunks, uploaded_names, remote_existed = _restore_remote_checkpoint(
        tgt_hf,
        target_repo,
        song_temp_prefix,
        song_dir,
        expected_width=m_width,
        expected_height=m_height,
        expected_fps=m_fps,
        expected_total_frames=total_frames,
        expected_chunk_frames=chunk_frames,
        check_remote=check_remote_ckpt,
    )

    all_slices: list[tuple[int, int, int]] = []
    pos = 0
    c_i = 0
    while pos < total_frames:
        end = min(total_frames, pos + chunk_frames)
        all_slices.append((c_i, pos, end))
        pos = end
        c_i += 1
    if not all_slices:
        raise RuntimeError(f"Empty frame manifest (totalFrames={total_frames}) for {src}")

    total_chunks = len(all_slices)
    last_ckpt_flush_mono = time.monotonic()
    last_ckpt_chunk_count = len(completed_chunks)
    song_start_mono = time.monotonic()
    flushed_remote_any = False
    snap_seq = 0

    def save_partial(reason: str, *, sync: bool) -> dict[str, Any]:
        nonlocal flushed_remote_any, last_ckpt_flush_mono, last_ckpt_chunk_count, snap_seq
        snap_seq += 1
        doc = _upload_checkpoint_state(
            tgt_hf,
            target_repo,
            song_temp_prefix,
            song_dir,
            source_path=src,
            target_path=dst,
            song_id=sid,
            alpha_index=alpha_idx,
            width=m_width,
            height=m_height,
            fps=m_fps,
            crf=crf,
            preset=preset,
            total_frames=total_frames,
            chunk_frames=chunk_frames,
            completed_chunks=completed_chunks,
            uploaded_names=uploaded_names,
            shard_index=shard_index,
            reason=reason,
            committer=committer,
            sync=sync,
            snapshot_seq=snap_seq,
        )
        flushed_remote_any = True
        last_ckpt_flush_mono = time.monotonic()
        last_ckpt_chunk_count = len(completed_chunks)
        return doc

    def _finish_cutoff(reason: str) -> tuple[str, dict[str, Any]]:
        if completed_chunks:
            if committer is not None:
                try:
                    committer.wait_and_raise(timeout=120.0)
                except Exception as exc:
                    print(f"[worker {shard_index}] pre-cutoff bg flush warning: {exc}", file=sys.stderr, flush=True)
            ckpt_doc = save_partial(reason, sync=True)
            return "checkpointed", {
                "alpha_index": alpha_idx,
                "song_id": sid,
                "source_path": src,
                "target_path": dst,
                "song_temp_prefix": song_temp_prefix,
                "chunks_done": len(completed_chunks),
                "total_chunks": total_chunks,
                "next_frame": ckpt_doc["next_frame"],
                "total_frames": total_frames,
                "progress_pct": ckpt_doc["progress_pct"],
                "reason": reason,
                "shard": shard_index,
                "updated_at": utc_now(),
            }
        return "stopped_clean", {
            "alpha_index": alpha_idx,
            "source_path": src,
            "reason": reason,
        }

    for chunk_idx, s_f, e_f in all_slices[len(completed_chunks):]:
        now = time.monotonic()
        rem_s = deadline_mono - now
        # Predictive fit check: don't start a new chunk if average recent chunk time won't finish before hard cutoff
        est_next_s = (sum(chunk_durations) / len(chunk_durations)) * 0.6 if chunk_durations else 0.0
        effective_margin = safety_margin_s + min(900.0, max(0.0, est_next_s))
        if stop_flag() or rem_s <= effective_margin:
            reason = "signal" if stop_flag() else "max_runtime_cutoff"
            return _finish_cutoff(reason)

        ensure_free_disk_bytes(song_dir, MIN_FREE_DISK_BYTES, label=f"chunk:{src}:{chunk_idx}")
        fname = f"chunk_{chunk_idx:04d}.mp4"
        chunk_out = song_dir / fname

        rendered_ok = False
        last_chunk_err: Optional[Exception] = None
        c_t0 = time.monotonic()
        for attempt in range(2):
            if stop_flag():
                return _finish_cutoff("signal")
            try:
                cur_fm = ensure_browser()
                if attempt > 0:
                    song_info = cur_fm.load_midi(local_mid)
                    cur_fm.update({"video": {"width": m_width, "height": m_height, "fps": m_fps}})
                cur_fm.render_mp4_lossless(
                    chunk_out,
                    fps=m_fps,
                    width=m_width,
                    height=m_height,
                    crf=crf,
                    preset=preset,
                    start_frame=s_f,
                    end_frame=e_f,
                    write_manifest=False,
                    log_interval_s=log_interval_s,
                    log_label=(
                        f"worker {shard_index} ({item_idx + 1}/{total_shard_items}) "
                        f"c{chunk_idx + 1}/{total_chunks} [{s_f}:{e_f}]"
                    ),
                    stall_timeout_s=stall_timeout_s,
                    stop_check=stop_flag,
                )
                rendered_ok = True
                break
            except Exception as c_exc:
                chunk_out.unlink(missing_ok=True)
                try:
                    if browser_ref.get("fm") is not None:
                        browser_ref["fm"].close()
                except Exception:
                    pass
                browser_ref["fm"] = None
                if stop_flag():
                    return _finish_cutoff("signal")
                last_chunk_err = c_exc
                print(
                    f"[worker {shard_index}] Chunk {chunk_idx + 1}/{total_chunks} of {src} "
                    f"failed (attempt {attempt + 1}/2): {c_exc}",
                    file=sys.stderr,
                    flush=True,
                )

        if not rendered_ok:
            if stop_flag():
                return _finish_cutoff("signal")
            salvaged_frames = 0
            if completed_chunks:
                try:
                    c_doc = save_partial("salvaged_after_chunk_failure", sync=True)
                    salvaged_frames = int(c_doc["next_frame"])
                except Exception as save_exc:
                    print(
                        f"[worker {shard_index}] WARNING: could not salvage {len(completed_chunks)} "
                        f"chunks after error ({save_exc})",
                        file=sys.stderr,
                        flush=True,
                    )
            assert last_chunk_err is not None
            err = RuntimeError(f"{last_chunk_err} (salvaged_frames={salvaged_frames}/{total_frames})")
            setattr(err, "salvaged_frames", salvaged_frames)
            raise err

        if chunk_durations is not None:
            chunk_durations.append(time.monotonic() - c_t0)

        verify_mp4(chunk_out, m_width, m_height, min_frames=e_f - s_f, exact_frames=e_f - s_f)
        completed_chunks.append(
            {
                "index": chunk_idx,
                "start_frame": s_f,
                "end_frame": e_f,
                "filename": fname,
                "sha256": sha256_file(chunk_out),
                "bytes": int(chunk_out.stat().st_size),
                "local_path": str(chunk_out),
            }
        )

        # Frequent background checkpointing without pausing Chromium between chunks
        chunks_since_flush = len(completed_chunks) - last_ckpt_chunk_count
        elapsed_since_flush = time.monotonic() - last_ckpt_flush_mono
        if chunk_idx + 1 < total_chunks and (
            (checkpoint_interval_s > 0 and elapsed_since_flush >= checkpoint_interval_s)
            or chunks_since_flush >= DEFAULT_CHECKPOINT_INTERVAL_CHUNKS
        ):
            save_partial("periodic_async", sync=(committer is None))

    # Ensure any async chunk upload finishes before deleting local song_dir!
    if committer is not None and flushed_remote_any:
        committer.wait_and_raise(timeout=300.0)

    chunk_paths = [Path(c["local_path"]) for c in sorted(completed_chunks, key=lambda x: int(x["index"]))]
    final_mp4 = work_dir / f"final_{sid}.mp4"
    if len(chunk_paths) == 1:
        probe = verify_mp4(
            chunk_paths[0],
            m_width,
            m_height,
            min_frames=total_frames,
            exact_frames=total_frames,
        )
        chunk_paths[0].replace(final_mp4)
    else:
        ensure_free_disk_bytes(work_dir, MIN_FREE_DISK_BYTES, label=f"concat:{src}")
        probe = concat_mp4_chunks(
            chunk_paths,
            final_mp4,
            expected_width=m_width,
            expected_height=m_height,
            expected_fps=m_fps,
            expected_total_frames=total_frames,
        )

    shutil.rmtree(song_dir, ignore_errors=True)

    dt = time.monotonic() - song_start_mono
    rec = {
        "alpha_index": alpha_idx,
        "song_id": sid,
        "source_path": src,
        "target_path": dst,
        "title": song_info.get("displayTitle"),
        "key": song_info.get("key"),
        "size_bytes": int(probe["size_bytes"]),
        "frames": int(probe["nb_frames"]),
        "duration_s": round(float(probe["duration"]), 3),
        "outro_seconds": outro_s,
        "chunks_count": total_chunks,
        "resumed_from_checkpoint": bool(remote_existed),
        "stolen": bool(item.get("_stolen", False)),
        "render_seconds": round(dt, 2),
        "avg_render_fps": round(float(probe["nb_frames"]) / max(0.01, dt), 2),
        "shard": shard_index,
        "completed_at": utc_now(),
    }
    return "completed", {
        "local_mp4": final_mp4,
        "record": rec,
        "had_remote_checkpoint": bool(remote_existed or flushed_remote_any),
        "song_temp_prefix": song_temp_prefix,
        "claim_path": item.get("_claim_path"),
    }


def _commit_staged_videos(
    tgt_hf: Any,
    target_repo: str,
    staged: list[dict[str, Any]],
    shard_index: int,
) -> list[dict[str, Any]]:
    """Commit finished MP4s to `target_repo` with jittered conflict retries, then clean temp/ & claims/."""
    if not staged:
        return []
    files_arg = [(Path(s["local_mp4"]), str(s["record"]["target_path"])) for s in staged]
    msg = f"Add {len(staged)} rendered 16:10 MP4(s) (shard {shard_index})"
    tgt_hf.commit_files(target_repo, files_arg, commit_message=msg, verify_first_path=True)

    committed: list[dict[str, Any]] = []
    for entry in staged:
        rec = entry["record"]
        Path(entry["local_mp4"]).unlink(missing_ok=True)
        for prefix_key in ("song_temp_prefix", "claim_path"):
            pref = entry.get(prefix_key)
            if not pref:
                continue
            if prefix_key == "song_temp_prefix" and not entry.get("had_remote_checkpoint"):
                continue
            try:
                removed = tgt_hf.delete_folder_prefix(
                    target_repo,
                    str(pref),
                    commit_message=f"Clean {prefix_key} for {rec['source_path']}",
                )
                if removed:
                    print(f"[worker {shard_index}] Cleaned {removed} temp file(s) at {pref}", flush=True)
            except Exception as cln_err:
                print(
                    f"[worker {shard_index}] Non-fatal cleanup failure for {pref}: {cln_err}",
                    file=sys.stderr,
                    flush=True,
                )
        committed.append(rec)

    staged.clear()
    return committed


def _pick_stealable_items(
    tgt_hf: Any,
    target_repo: str,
    plan: dict[str, Any],
    own_shard: int,
    temp_prefix: str,
    mp4_folder: str,
) -> list[dict[str, Any]]:
    """
    Find remaining uncompleted items from other shards so fast workers help stragglers
    instead of sitting idle. Scans reverse order inside each other shard so stealers meet
    front-to-back owners in the middle cleanly without collision.
    """
    try:
        tgt_tree = tgt_hf.list_dataset_files(target_repo)
    except Exception:
        return []

    tp_pre = temp_prefix.strip().strip("/") + "/"
    claims_pre = f"{DEFAULT_CLAIMS_PREFIX}/"

    done_paths = {p for p, sz in tgt_tree.items() if sz >= MIN_VALID_MP4_BYTES}
    active_ckpts = {
        p[len(tp_pre):].split("/")[0]
        for p in tgt_tree
        if p.startswith(tp_pre) and p.endswith("/checkpoint.json")
    }
    claimed_sids = {
        p[len(claims_pre):].split(".")[0]
        for p in tgt_tree
        if p.startswith(claims_pre) and p.endswith(".json")
    }

    # Gather tail items from busiest other shards first (interleaved reversed order)
    by_other_shard: dict[int, list[dict[str, Any]]] = {}
    for pitem in plan.get("items", []):
        s_owner = pitem.get("assigned_shard")
        if s_owner == own_shard:
            continue
        dst = str(pitem["target_path"])
        sid = str(pitem["song_id"])
        if dst in done_paths or sid in active_ckpts or sid in claimed_sids:
            continue
        by_other_shard.setdefault(int(s_owner or 0), []).append(pitem)

    candidates: list[dict[str, Any]] = []
    # Leave each active owner its frontmost 2 items (which it may currently be rendering)
    reversed_queues = [list(reversed(q[2:])) for q in by_other_shard.values() if len(q) > 2]
    while reversed_queues:
        next_round = []
        for rq in reversed_queues:
            if rq:
                candidates.append(rq.pop(0))
            if rq:
                next_round.append(rq)
        reversed_queues = next_round
    return candidates


# ---------------------------------------------------------------------- Mode: WORKER
def cmd_worker(
    args: argparse.Namespace,
    *,
    browser_factory: Optional[Callable[[], Any]] = None,
) -> int:
    source_token, target_token = _resolve_tokens(args)

    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    source_repo = str(plan["source_repo"])
    target_repo = str(plan["target_repo"])
    mp4_folder = str(plan.get("mp4_folder", args.mp4_folder))
    temp_prefix = str(plan.get("temp_prefix", DEFAULT_TEMP_PREFIX))
    rotation = int(plan.get("rotation", 0))
    items = shard_items(plan["items"], args.shard_index, args.shard_total, rotation=rotation)

    if not getattr(args, "no_stagger", False) and args.shard_total > 1:
        time.sleep(random.uniform(0.05, min(3.0, args.shard_index * 0.15 + 0.2)))

    report: dict[str, Any] = {
        "shard_index": args.shard_index,
        "shard_total": args.shard_total,
        "rotation": rotation,
        "started_at": utc_now(),
        "source_repo": source_repo,
        "target_repo": target_repo,
        "assigned_count": len(items),
        "stolen_attempted": 0,
        "stolen_succeeded": 0,
        "succeeded": [],
        "checkpointed": [],
        "failed": [],
        "stopped_early": False,
        "stop_reason": None,
        "elapsed_seconds": 0.0,
    }
    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)

    if not items:
        report["finished_at"] = utc_now()
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"[worker {args.shard_index}] empty shard, done.", flush=True)
        return 0

    stop_requested = False
    browser_ref: dict[str, Any] = {"fm": None}

    def _handle_sig(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True
        print(
            f"\n[worker {args.shard_index}] signal {signum} received; aborting active pipe & saving checkpoints cleanly...",
            file=sys.stderr,
            flush=True,
        )
        fm_cur = browser_ref.get("fm")
        if fm_cur is not None and hasattr(fm_cur, "abort_active_render"):
            try:
                fm_cur.abort_active_render(f"signal {signum}")
            except Exception:
                pass

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    start_mono = time.monotonic()
    deadline_mono = start_mono + max(1.0, float(args.max_runtime_seconds))
    safety_margin_s = max(0.0, float(args.safety_margin_seconds))

    eff_factory = browser_factory or (
        lambda: _default_browser_factory(
            args.fps, args.width, args.height, float(args.stall_timeout_seconds)
        )
    )
    work_dir = Path(tempfile.mkdtemp(prefix=f"fahh_w{args.shard_index}_"))
    prefetch_dir = work_dir / "_prefetch"
    prefetch_dir.mkdir(parents=True, exist_ok=True)
    chunk_durations: collections.deque[float] = collections.deque(maxlen=6)

    src_hf, tgt_hf, close_fn = _open_hf_clients(source_token, target_token)
    committer = _AsyncRepoCommitter(tgt_hf, target_repo, args.shard_index)
    staged: list[dict[str, Any]] = []
    processed_sids: set[str] = set()

    # Background MIDI prefetcher state
    prefetch_lock = threading.Lock()
    prefetched_files: dict[str, Path] = {}

    def _start_prefetch(next_item: dict[str, Any]) -> None:
        nsrc = str(next_item["source_path"])
        nsid = str(next_item.get("song_id") or song_checkpoint_id(nsrc))
        dest = prefetch_dir / f"{nsid}_{posixpath.basename(nsrc)}"

        def _dl() -> None:
            try:
                src_hf.download_file(source_repo, nsrc, dest, prefer_raw=True, expected_min_bytes=16)
                with prefetch_lock:
                    prefetched_files[nsid] = dest
            except Exception:
                dest.unlink(missing_ok=True)

        threading.Thread(target=_dl, daemon=True).start()

    def _flush_staged_async_or_sync(*, force_sync: bool) -> None:
        if not staged:
            return
        batch = list(staged)
        staged.clear()

        def _job() -> None:
            done_recs = _commit_staged_videos(tgt_hf, target_repo, batch, args.shard_index)
            with prefetch_lock:
                report["succeeded"].extend(done_recs)
                report["stolen_succeeded"] += sum(1 for r in done_recs if r.get("stolen"))

        if force_sync:
            committer.wait_and_raise(timeout=600.0)
            _job()
        else:
            committer.submit(_job)

    def _process_item(item: dict[str, Any], idx_label: int, total_label: int) -> str:
        src = str(item["source_path"])
        dst = str(item["target_path"])
        sid = str(item.get("song_id") or song_checkpoint_id(src))
        processed_sids.add(sid)
        t0 = time.monotonic()

        with prefetch_lock:
            pf_mid = prefetched_files.pop(sid, None)

        try:
            outcome, payload = _render_song_with_checkpoint(
                src_hf=src_hf,
                tgt_hf=tgt_hf,
                item=item,
                source_repo=source_repo,
                target_repo=target_repo,
                temp_prefix=temp_prefix,
                shard_index=args.shard_index,
                item_idx=idx_label,
                total_shard_items=total_label,
                fps=args.fps,
                width=args.width,
                height=args.height,
                crf=args.crf,
                preset=args.preset_x264,
                chunk_seconds=args.chunk_seconds,
                stall_timeout_s=args.stall_timeout_seconds,
                log_interval_s=args.log_interval,
                checkpoint_interval_s=args.checkpoint_interval_seconds,
                deadline_mono=deadline_mono,
                safety_margin_s=safety_margin_s,
                stop_flag=lambda: stop_requested,
                work_dir=work_dir,
                browser_ref=browser_ref,
                browser_factory=eff_factory,
                prefetched_mid=pf_mid,
                committer=committer,
                chunk_durations=chunk_durations,
            )

            if outcome == "checkpointed":
                report["checkpointed"].append(payload)
                report["stopped_early"] = True
                report["stop_reason"] = str(payload.get("reason", "checkpoint_cutoff"))
                return "stop"

            if outcome == "stopped_clean":
                report["stopped_early"] = True
                report["stop_reason"] = str(payload.get("reason", "max_runtime_reached"))
                return "stop"

            rec = payload["record"]
            staged.append(payload)
            dt = time.monotonic() - t0
            steal_tag = " [STOLEN]" if rec.get("stolen") else ""
            print(
                f"[worker {args.shard_index}] ({idx_label + 1}/{total_label}) [#{rec['alpha_index']:04d}]{steal_tag} "
                f"OK {src} -> {rec['size_bytes'] / (1024 * 1024):.2f}MB in {dt:.1f}s "
                f"({rec['frames']}f @ {rec['avg_render_fps']}fps, chunks={rec['chunks_count']}, "
                f"resumed={rec['resumed_from_checkpoint']})",
                flush=True,
            )

            staged_bytes = sum(int(s["record"]["size_bytes"]) for s in staged)
            should_flush = (
                len(staged) >= args.commit_batch
                or staged_bytes >= DEFAULT_STAGE_MAX_BYTES
                or payload.get("had_remote_checkpoint")
                or (deadline_mono - time.monotonic()) <= (safety_margin_s + 120.0)
            )
            if should_flush:
                # Drain previous commit if already busy before enqueueing next batch so disk stays bounded
                if committer.pending_count() >= 1:
                    committer.wait_and_raise(timeout=600.0)
                _flush_staged_async_or_sync(force_sync=False)
            return "ok"

        except Exception as exc:
            dt = time.monotonic() - t0
            if stop_requested:
                report["stopped_early"] = True
                report["stop_reason"] = "signal"
                shutil.rmtree(work_dir / f"song_{sid}", ignore_errors=True)
                return "stop"
            err_msg = f"{type(exc).__name__}: {exc}"
            salvaged = int(getattr(exc, "salvaged_frames", 0))
            print(
                f"[worker {args.shard_index}] ({idx_label + 1}/{total_label}) FAIL {src} "
                f"after {dt:.1f}s -> moving to next song: {err_msg}",
                file=sys.stderr,
                flush=True,
            )
            report["failed"].append(
                {
                    "alpha_index": int(item.get("alpha_index", 0)),
                    "song_id": sid,
                    "source_path": src,
                    "target_path": dst,
                    "attempts": int(item.get("attempts", 0)) + 1,
                    "last_error": err_msg,
                    "salvaged_checkpoint_frames": salvaged,
                    "last_attempt_utc": utc_now(),
                    "shard": args.shard_index,
                }
            )
            shutil.rmtree(work_dir / f"song_{sid}", ignore_errors=True)
            try:
                if browser_ref.get("fm") is not None:
                    browser_ref["fm"].close()
            except Exception:
                pass
            browser_ref["fm"] = None
            return "failed"

    try:
        for idx, item in enumerate(items):
            rem_s = deadline_mono - time.monotonic()
            if stop_requested or rem_s <= safety_margin_s:
                report["stopped_early"] = True
                report["stop_reason"] = "signal" if stop_requested else "max_runtime_reached"
                print(
                    f"[worker {args.shard_index}] graceful stop ({idx}/{len(items)} processed, "
                    f"{rem_s:.0f}s left, reason={report['stop_reason']}).",
                    flush=True,
                )
                break

            if idx + 1 < len(items):
                _start_prefetch(items[idx + 1])

            res_state = _process_item(item, idx, len(items))
            if res_state == "stop":
                break

        # Phase 2: Idle work-stealing if primary shard finished early and substantial budget remains
        if (
            not stop_requested
            and not report["stopped_early"]
            and not getattr(args, "no_work_stealing", False)
            and args.shard_total > 1
            and (deadline_mono - time.monotonic()) > (safety_margin_s + 240.0)
        ):
            steal_pool = _pick_stealable_items(
                tgt_hf, target_repo, plan, args.shard_index, temp_prefix, mp4_folder
            )
            if steal_pool:
                print(
                    f"[worker {args.shard_index}] Primary shard done early with "
                    f"{deadline_mono - time.monotonic():.0f}s left; {len(steal_pool)} steal candidate(s) available.",
                    flush=True,
                )
            for s_idx, s_item in enumerate(steal_pool):
                if stop_requested or (deadline_mono - time.monotonic()) <= (safety_margin_s + 120.0):
                    report["stopped_early"] = True
                    report["stop_reason"] = "signal" if stop_requested else "max_runtime_reached"
                    break
                sid = str(s_item["song_id"])
                if sid in processed_sids:
                    continue
                claim_path = f"{DEFAULT_CLAIMS_PREFIX}/{sid}.json"
                # Re-check live target repo hasn't completed or claimed this file yet
                if tgt_hf.file_exists_fast(target_repo, str(s_item["target_path"])):
                    continue
                if tgt_hf.file_exists_fast(target_repo, claim_path):
                    continue
                # Claim atomically on target repo so other free workers skip it
                claim_file = work_dir / f"claim_{sid}.json"
                claim_file.write_text(
                    json.dumps(
                        {
                            "song_id": sid,
                            "source_path": s_item["source_path"],
                            "worker_shard": args.shard_index,
                            "claimed_at": utc_now(),
                        }
                    ),
                    encoding="utf-8",
                )
                try:
                    tgt_hf.commit_files(
                        target_repo,
                        [(claim_file, claim_path)],
                        commit_message=f"Claim straggler {s_item['source_path']} (shard {args.shard_index})",
                        verify_first_path=False,
                    )
                except Exception:
                    claim_file.unlink(missing_ok=True)
                    continue
                claim_file.unlink(missing_ok=True)

                stolen_copy = dict(s_item)
                stolen_copy["_stolen"] = True
                stolen_copy["_claim_path"] = claim_path
                stolen_copy["_force_ckpt_check"] = True
                report["stolen_attempted"] += 1
                res_state = _process_item(stolen_copy, s_idx, len(steal_pool))
                if res_state in ("stop", "failed"):
                    try:
                        tgt_hf.delete_folder_prefix(target_repo, claim_path, commit_message=f"Release claim {sid}")
                    except Exception:
                        pass
                    if res_state == "stop":
                        break

        if staged:
            _flush_staged_async_or_sync(force_sync=True)
        committer.wait_and_raise(timeout=600.0)

    finally:
        try:
            committer.wait_and_raise(timeout=180.0)
        except Exception as bg_exc:
            print(f"[worker {args.shard_index}] Background upload error on shutdown: {bg_exc}", file=sys.stderr, flush=True)
        committer.close()
        close_fn()
        if browser_ref.get("fm") is not None:
            try:
                browser_ref["fm"].close()
            except Exception:
                pass
        shutil.rmtree(work_dir, ignore_errors=True)
        report["elapsed_seconds"] = round(time.monotonic() - start_mono, 2)
        report["finished_at"] = utc_now()
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(
        f"[worker {args.shard_index}] summary: uploaded={len(report['succeeded'])} "
        f"(stolen={report['stolen_succeeded']}) | checkpointed={len(report['checkpointed'])} | "
        f"failed_moved_on={len(report['failed'])} | elapsed={report['elapsed_seconds']}s | "
        f"stopped_early={report['stopped_early']} ({report['stop_reason']})",
        flush=True,
    )
    return 0


# ---------------------------------------------------------------------- Mode: MERGE + SUPREME LOGS
def build_detailed_render_status_txt(
    *,
    run_number: int,
    run_id: str,
    source_repo: str,
    target_repo: str,
    mp4_folder: str,
    temp_prefix: str,
    catalog: list[dict[str, Any]],
    uploaded_this_run_map: dict[str, dict[str, Any]],
    skipped_existing_sources: set[str],
    checkpoint_docs: dict[str, dict[str, Any]],
    failed_this_run_map: dict[str, dict[str, Any]],
    merged_failures: dict[str, dict[str, Any]],
    shard_rows: list[dict[str, Any]],
    pending_after: list[dict[str, Any]],
    verified_count: int,
    total_source_count: int,
    remaining_count: int,
    next_rotation: int,
    next_num_workers: int,
    cooldown_seconds: int,
    reassignment_next_shard: dict[str, int],
    history_runs: Optional[list[dict[str, Any]]] = None,
) -> str:
    """
    Generate the supreme detailed alphabetical master ledger (`logs/render_status.txt`) showing:
      - Uploaded before this run, uploaded in THIS run, total verified, remaining left,
      - Multi-session checkpoints in `temp/`, failed & reassigned counts,
      - Cumulative run-by-run history (`run #1..#N`),
      - Per-worker shard telemetry (`00..19`),
      - Every single MIDI `#0001..#1517` in strict alphabetical order.
    """
    pct = (100.0 * verified_count / total_source_count) if total_source_count > 0 else 0.0
    uploaded_before_count = len(skipped_existing_sources)
    lines: list[str] = []
    lines.append("=" * 102)
    lines.append("FAHH MIDI 20-WORKER PARALLEL RENDERER — SUPREME ALPHABETICAL MASTER LOG")
    lines.append("=" * 102)
    lines.append(f"Updated (UTC)          : {utc_now()}")
    lines.append(f"Updated (IST)          : {ist_now_str()}")
    lines.append(f"Workflow Run           : #{run_number} (ID: {run_id or 'local'})")
    lines.append(f"Source MIDI Dataset    : {source_repo} ({total_source_count} MIDIs sorted A->Z)")
    lines.append(f"Target Video & Temp    : {target_repo} (videos -> {mp4_folder}/ | temp -> {temp_prefix}/ | logs -> logs/)")
    lines.append(f"Completion Progress    : {verified_count} / {total_source_count} verified MP4s ({pct:.2f}%)")
    lines.append(f"Remaining To Complete  : {remaining_count}")
    if remaining_count == 0 and verified_count == total_source_count:
        lines.append(f"Loop Status            : COMPLETE — All {total_source_count}/{total_source_count} MP4s verified!")
    else:
        lines.append(
            f"Loop Status            : CONTINUING — Sleeping {cooldown_seconds}s "
            f", then launching Run #{run_number + 1} "
            f"(workers={next_num_workers}, rotation={next_rotation})"
        )

    lines.append("")
    lines.append("-" * 102)
    lines.append("RUN BREAKDOWN SUMMARY")
    lines.append("-" * 102)
    lines.append(f"Uploaded Before This Run                    : {uploaded_before_count}")
    lines.append(f"Uploaded in THIS Run                        : {len(uploaded_this_run_map)}")
    lines.append(f"Skipped (Already Uploaded & Verified)       : {len(skipped_existing_sources)}")
    lines.append(f"Checkpointed In-Progress (Saved in temp/)   : {len(checkpoint_docs)}")
    lines.append(f"Failed in THIS Run (Moved On / Reassigned)  : {len(failed_this_run_map)}")
    lines.append(f"Total Verified MP4s in {target_repo:<21}: {verified_count} / {total_source_count}")
    lines.append(f"Total Pending Queue (Next Run)              : {remaining_count}")
    lines.append(f"Active Persistent Failures (Tracked)        : {len(merged_failures)}")

    if history_runs:
        lines.append("")
        lines.append("-" * 102)
        lines.append(f"CUMULATIVE RUN-BY-RUN HISTORY ({len(history_runs)} runs recorded)")
        lines.append("-" * 102)
        lines.append(f"{'Run#':<6} {'UTC Timestamp':<22} {'Before':>7} {'+New':>6} {'Total':>7} {'Left':>6} {'Ckpts':>6} {'FailRun':>8}")
        for h in history_runs:
            lines.append(
                f"#{int(h.get('run_number', 0)):<5} {str(h.get('updated_at', '')):<22} "
                f"{int(h.get('uploaded_before', 0)):>7} {int(h.get('uploaded_this_run', 0)):>6} "
                f"{int(h.get('verified_total', 0)):>7} {int(h.get('remaining', 0)):>6} "
                f"{int(h.get('checkpoints', 0)):>6} {int(h.get('failed_this_run', 0)):>8}"
            )

    lines.append("")
    lines.append("-" * 102)
    lines.append("WORKER SHARD TELEMETRY (00..19)")
    lines.append("-" * 102)
    lines.append(
        f"{'Shard':<7} {'Status':<18} {'Assigned':>8} {'Uploaded':>8} {'Stolen':>6} {'Ckpt':>5} "
        f"{'Failed':>6} {'Elapsed':>9}  {'StopReason':<22}"
    )
    for row in shard_rows:
        el = row.get("elapsed_s", "-")
        el_s = f"{el}s" if isinstance(el, (int, float)) else str(el)
        lines.append(
            f"{row['shard']:<7} {row['status']:<18} {row['assigned']:>8} {row['uploaded']:>8} "
            f"{str(row.get('stolen', 0)):>6} {row['checkpointed']:>5} {row['failed']:>6} {el_s:>9}  "
            f"{str(row.get('stop_reason') or 'finished_all'):<22}"
        )

    lines.append("")
    lines.append("-" * 102)
    lines.append(f"UPLOADED IN THIS RUN ({len(uploaded_this_run_map)} files, alphabetical)")
    lines.append("-" * 102)
    if uploaded_this_run_map:
        for src in sorted(uploaded_this_run_map, key=lambda s: (unicodedata.normalize("NFC", s).lower(), s)):
            u = uploaded_this_run_map[src]
            mb = int(u.get("size_bytes", 0)) / (1024 * 1024)
            lines.append(
                f"  [#{int(u.get('alpha_index', 0)):04d}] {src} -> {u.get('target_path')} "
                f"| {mb:.2f} MB | {u.get('frames', 0)}f | {u.get('render_seconds', 0)}s "
                f"({u.get('avg_render_fps', '?')}fps) | shard={u.get('shard')} | "
                f"resumed={u.get('resumed_from_checkpoint', False)} | stolen={u.get('stolen', False)}"
            )
    else:
        lines.append("  (none uploaded in this run)")

    lines.append("")
    lines.append("-" * 102)
    lines.append(f"ACTIVE MULTI-SESSION CHECKPOINTS IN {target_repo}/{temp_prefix}/ ({len(checkpoint_docs)})")
    lines.append("-" * 102)
    if checkpoint_docs:
        for sid, cdoc in sorted(checkpoint_docs.items(), key=lambda kv: int(kv[1].get("alpha_index", 0))):
            next_s = reassignment_next_shard.get(str(cdoc.get("source_path", "")), 0)
            lines.append(
                f"  [#{int(cdoc.get('alpha_index', 0)):04d}] {cdoc.get('source_path')} "
                f"| frame {cdoc.get('next_frame', 0)}/{cdoc.get('total_frames', 0)} "
                f"({cdoc.get('progress_pct', 0)}%) | chunks={len(cdoc.get('completed_chunks', []))} "
                f"| last_shard={cdoc.get('last_shard')} -> next_shard={next_s} "
                f"| reason={cdoc.get('save_reason', '')} | dir={temp_prefix}/{sid}/"
            )
    else:
        lines.append("  (no unfinished multi-session checkpoints active)")

    lines.append("")
    lines.append("-" * 102)
    lines.append(f"FAILED IN THIS RUN & GIVEN TO ANOTHER WORKER NEXT RUN ({len(failed_this_run_map)})")
    lines.append("-" * 102)
    if failed_this_run_map:
        for src in sorted(failed_this_run_map, key=lambda s: (unicodedata.normalize("NFC", s).lower(), s)):
            frec = failed_this_run_map[src]
            prev_shard = frec.get("shard")
            nxt_shard = reassignment_next_shard.get(src, "?")
            lines.append(
                f"  [#{int(frec.get('alpha_index', 0)):04d}] {src} | attempts={frec.get('attempts')} "
                f"| failed_shard={prev_shard} -> reassigned_shard={nxt_shard} "
                f"| salvaged_frames={frec.get('salvaged_checkpoint_frames', 0)} "
                f"| err={frec.get('last_error')}"
            )
    else:
        lines.append("  (zero failures in this run)")

    if merged_failures:
        other_old = {k: v for k, v in merged_failures.items() if k not in failed_this_run_map}
        if other_old:
            lines.append("")
            lines.append("-" * 102)
            lines.append(f"CARRIED-OVER TRACKED FAILURES FROM EARLIER RUNS ({len(other_old)})")
            lines.append("-" * 102)
            for src in sorted(other_old, key=lambda s: (unicodedata.normalize("NFC", s).lower(), s)):
                frec = other_old[src]
                nxt_shard = reassignment_next_shard.get(src, "?")
                lines.append(
                    f"  [#{int(frec.get('alpha_index', 0)):04d}] {src} | attempts={frec.get('attempts')} "
                    f"| last_shard={frec.get('shard')} -> next_shard={nxt_shard} | err={frec.get('last_error')}"
                )

    lines.append("")
    lines.append("-" * 102)
    lines.append(f"COMPLETE ALPHABETICAL MASTER STATUS LEDGER (#0001 .. #{total_source_count:04d})")
    lines.append("-" * 102)

    pending_lookup = {p["source_path"]: p for p in pending_after}
    for entry in catalog:
        idx = int(entry["alpha_index"])
        src = entry["source_path"]
        sid = entry["song_id"]
        if entry.get("is_completed"):
            if src in uploaded_this_run_map:
                u = uploaded_this_run_map[src]
                mb = int(u.get("size_bytes", 0)) / (1024 * 1024)
                tag = "[UPLOADED_THIS_RUN]"
                detail = f"{mb:.2f}MB | shard={u.get('shard')} -> {entry['target_path']}"
            else:
                mb = int(entry.get("existing_mp4_bytes", 0)) / (1024 * 1024)
                tag = "[SKIPPED_EXISTING ]"
                detail = f"{mb:.2f}MB -> {entry['target_path']}"
        elif sid in checkpoint_docs:
            cd = checkpoint_docs[sid]
            nxt = reassignment_next_shard.get(src, "?")
            tag = "[CHECKPOINTED_TEMP]"
            detail = (
                f"{cd.get('next_frame', 0)}/{cd.get('total_frames', 0)}f ({cd.get('progress_pct', 0)}%) "
                f"| next_shard={nxt} | {temp_prefix}/{sid}/"
            )
        elif src in merged_failures:
            frec = merged_failures[src]
            nxt = reassignment_next_shard.get(src, "?")
            tag = "[FAILED_REASSIGNED]"
            short_err = str(frec.get("last_error", "")).replace("\n", " ")[:95]
            detail = f"attempts={frec.get('attempts')} | shard {frec.get('shard')}->{nxt} | {short_err}"
        else:
            p_item = pending_lookup.get(src) or {}
            nxt = reassignment_next_shard.get(src, p_item.get("assigned_shard", "?"))
            tag = "[PENDING          ]"
            detail = f"queued next_shard={nxt}"

        lines.append(f"  [{idx:04d}/{total_source_count:04d}] {tag} {src} :: {detail}")

    lines.append("")
    lines.append("=" * 102)
    lines.append("END OF REPORT")
    lines.append("=" * 102)
    return "\n".join(lines) + "\n"


def _build_remaining_and_summary_texts(
    *,
    run_number: int,
    run_id: str,
    source_repo: str,
    target_repo: str,
    mp4_folder: str,
    total_source_count: int,
    uploaded_before_count: int,
    uploaded_this_run_count: int,
    verified_count: int,
    remaining_count: int,
    checkpoint_docs: dict[str, dict[str, Any]],
    failed_this_run_map: dict[str, dict[str, Any]],
    merged_failures: dict[str, dict[str, Any]],
    catalog: list[dict[str, Any]],
    reassignment_next_shard: dict[str, int],
    cooldown_seconds: int,
    next_num_workers: int,
    next_rotation: int,
) -> tuple[str, str, str]:
    """Generate `progress_summary.txt`, `remaining_alphabetical.txt`, and `failures_detailed.txt`."""
    pct = (100.0 * verified_count / total_source_count) if total_source_count > 0 else 0.0
    summary = [
        "========================================================================",
        f"FAHH MIDI PROGRESS DASHBOARD — RUN #{run_number} ({ist_now_str()})",
        "========================================================================",
        f"Source MIDIs               : {source_repo} ({total_source_count} total)",
        f"Target Repository          : {target_repo} ({mp4_folder}/, temp/, logs/)",
        f"Run ID                     : {run_id or 'local'}",
        "------------------------------------------------------------------------",
        f"Uploaded BEFORE This Run   : {uploaded_before_count}",
        f"Uploaded IN This Run       : +{uploaded_this_run_count}",
        f"Total Rendered & Verified  : {verified_count} / {total_source_count} ({pct:.2f}%)",
        f"Remaining Left To Render   : {remaining_count}",
        f"In-Progress Checkpoints    : {len(checkpoint_docs)}",
        f"Failed This Run            : {len(failed_this_run_map)}",
        f"Unresolved Failure Queue   : {len(merged_failures)}",
        "------------------------------------------------------------------------",
        (
            f"STATUS: ALL {total_source_count}/{total_source_count} VIDEOS COMPLETE!"
            if remaining_count == 0 and verified_count == total_source_count
            else f"NEXT  : Run #{run_number + 1} starting after {cooldown_seconds}s wait "
                 f"(workers={next_num_workers}, rotation={next_rotation})"
        ),
        "========================================================================",
    ]

    rem_lines = [
        f"REMAINING VIDEOS IN STRICT ALPHABETICAL ORDER ({remaining_count} / {total_source_count} left)",
        f"Updated: {utc_now()} | {ist_now_str()}",
        "=" * 92,
    ]
    for entry in catalog:
        if entry.get("is_completed"):
            continue
        idx = int(entry["alpha_index"])
        src = entry["source_path"]
        sid = entry["song_id"]
        nxt = reassignment_next_shard.get(src, "?")
        if sid in checkpoint_docs:
            cd = checkpoint_docs[sid]
            rem_lines.append(
                f"  [#{idx:04d}] [CKPT {cd.get('progress_pct', 0):5.1f}%] {src} -> next_shard={nxt}"
            )
        elif src in merged_failures:
            att = merged_failures[src].get("attempts", 1)
            rem_lines.append(f"  [#{idx:04d}] [RETRY x{att:<3}] {src} -> next_shard={nxt}")
        else:
            rem_lines.append(f"  [#{idx:04d}] [FRESH     ] {src} -> next_shard={nxt}")
    if remaining_count == 0:
        rem_lines.append("  (0 remaining — ALL 1,517 VIDEOS COMPLETE!)")

    fail_lines = [
        f"UNRESOLVED FAILURES REPORT ({len(merged_failures)} tracked) — {ist_now_str()}",
        "=" * 92,
    ]
    if not merged_failures:
        fail_lines.append("  Zero unresolved failures!")
    else:
        for src in sorted(merged_failures, key=lambda s: (unicodedata.normalize("NFC", s).lower(), s)):
            frec = merged_failures[src]
            fail_lines.append(f"[#{int(frec.get('alpha_index', 0)):04d}] {src}")
            fail_lines.append(
                f"  attempts={frec.get('attempts')} | last_shard={frec.get('shard')} -> "
                f"next_shard={reassignment_next_shard.get(src, '?')} | "
                f"salvaged_frames={frec.get('salvaged_checkpoint_frames', 0)} | at={frec.get('last_attempt_utc')}"
            )
            fail_lines.append(f"  error: {frec.get('last_error')}")
            fail_lines.append("")

    return "\n".join(summary) + "\n", "\n".join(rem_lines) + "\n", "\n".join(fail_lines) + "\n"


def cmd_merge(args: argparse.Namespace) -> int:
    source_token, target_token = _resolve_tokens(args)
    src_hf, tgt_hf, close_fn = _open_hf_clients(source_token, target_token)
    try:
        plan_p = Path(args.plan)
        if plan_p.exists():
            plan = json.loads(plan_p.read_text(encoding="utf-8"))
        else:
            print(
                f"[merge] WARNING: plan file '{plan_p}' missing (prepare may have crashed); "
                "synthesizing recovery audit straight from live HF repos.",
                file=sys.stderr,
                flush=True,
            )
            plan = {}

        source_repo = str(plan.get("source_repo") or args.source_repo)
        target_repo = str(plan.get("target_repo") or args.target_repo)
        mp4_folder = str(plan.get("mp4_folder") or args.mp4_folder)
        temp_prefix = str(plan.get("temp_prefix") or args.temp_prefix)
        num_workers_planned = int(plan.get("num_workers") or 0)
        run_number = max(1, int(args.run_number or plan.get("run_number", 1)))
        run_id = str(args.run_id or os.environ.get("GITHUB_RUN_ID", ""))

        # Load prior failures from plan OR live HF repo if plan was absent
        if "previous_failures" in plan and isinstance(plan["previous_failures"], dict):
            merged_failures: dict[str, dict[str, Any]] = dict(plan["previous_failures"])
        else:
            fdoc, _ = tgt_hf.read_json_with_status(target_repo, "logs/failures.json")
            merged_failures = dict(fdoc.get("failures", {})) if isinstance(fdoc, dict) else {}

        reports_dir = Path(args.reports_dir)
        report_by_shard: dict[int, dict[str, Any]] = {}
        worker_logs: dict[int, Path] = {}
        if reports_dir.exists():
            for rp in sorted(reports_dir.rglob("worker_report_*.json")):
                try:
                    data = json.loads(rp.read_text(encoding="utf-8"))
                    report_by_shard[int(data.get("shard_index", -1))] = data
                except Exception as exc:
                    print(f"[merge] WARNING: unreadable report {rp}: {exc}", file=sys.stderr, flush=True)
            for lp in sorted(reports_dir.rglob("worker_*.log")):
                try:
                    s_id = int(lp.stem.split("_")[-1])
                    worker_logs[s_id] = lp
                except Exception:
                    pass

        uploaded_this_run_map: dict[str, dict[str, Any]] = {}
        failed_this_run_map: dict[str, dict[str, Any]] = {}
        stopped_early_any = False
        shard_rows: list[dict[str, Any]] = []

        expected_shard_ids = sorted(set(range(num_workers_planned)) | set(k for k in report_by_shard if k >= 0))
        for s_idx in expected_shard_ids:
            rep = report_by_shard.get(s_idx)
            if rep is None:
                shard_rows.append(
                    {
                        "shard": f"{s_idx:02d}",
                        "status": "MISSING_CRASHED",
                        "assigned": "-",
                        "uploaded": 0,
                        "stolen": 0,
                        "checkpointed": 0,
                        "failed": 0,
                        "elapsed_s": "-",
                        "stop_reason": "report_missing_or_killed",
                    }
                )
                continue

            if rep.get("stopped_early"):
                stopped_early_any = True

            for rec in rep.get("succeeded", []):
                src = str(rec["source_path"])
                uploaded_this_run_map[src] = rec
                merged_failures.pop(src, None)

            for bad in rep.get("failed", []):
                src = str(bad["source_path"])
                failed_this_run_map[src] = bad
                merged_failures[src] = bad

            shard_rows.append(
                {
                    "shard": f"{s_idx:02d}",
                    "status": "STOPPED_GRACEFUL" if rep.get("stopped_early") else "COMPLETED_SHARD",
                    "assigned": int(rep.get("assigned_count", 0)),
                    "uploaded": len(rep.get("succeeded", [])),
                    "stolen": int(rep.get("stolen_succeeded", 0)),
                    "checkpointed": len(rep.get("checkpointed", [])),
                    "failed": len(rep.get("failed", [])),
                    "elapsed_s": rep.get("elapsed_seconds", "-"),
                    "stop_reason": rep.get("stop_reason") or "finished_all",
                }
            )

        # Ground-truth audit of live target HF repo
        catalog_after, scan_meta = src_hf.scan_all_midis_alphabetical(
            source_repo,
            target_repo,
            mp4_folder=mp4_folder,
            temp_prefix=temp_prefix,
            min_mp4_bytes=MIN_VALID_MP4_BYTES,
            target_client=tgt_hf,
        )

        live_completed_set = {e["source_path"] for e in catalog_after if e.get("is_completed")}
        for src in list(uploaded_this_run_map):
            if src not in live_completed_set:
                del uploaded_this_run_map[src]

        for ok_src in live_completed_set:
            merged_failures.pop(ok_src, None)

        # Clean stale claims older than CLAIM_TTL_SECONDS
        tgt_tree = scan_meta.get("target_tree") or {}
        claims_pre = f"{DEFAULT_CLAIMS_PREFIX}/"
        for cp in list(tgt_tree):
            if cp.startswith(claims_pre) and cp.endswith(".json"):
                cdoc, cst = tgt_hf.read_json_with_status(target_repo, cp)
                if cst != "ok" or not isinstance(cdoc, dict) or not _is_recent_iso(
                    str(cdoc.get("claimed_at", "")), CLAIM_TTL_SECONDS
                ):
                    try:
                        tgt_hf.delete_folder_prefix(target_repo, cp, commit_message=f"Clean stale claim {cp}")
                    except Exception:
                        pass

        # Collect active checkpoint metadata from live target repo
        checkpoint_docs: dict[str, dict[str, Any]] = {}
        for e in catalog_after:
            if e.get("has_temp_checkpoint"):
                sid = e["song_id"]
                cdoc, cstat = tgt_hf.read_json_with_status(target_repo, f"{temp_prefix}/{sid}/checkpoint.json")
                if cstat == "ok" and isinstance(cdoc, dict):
                    checkpoint_docs[sid] = cdoc

        pending_after, completed_after, stats_after = plan_alphabetical_batches(
            catalog_after, merged_failures, checkpoint_docs=checkpoint_docs
        )

        total_source_count = stats_after["total_source_count"]
        verified_count = stats_after["completed_count"]
        remaining_count = stats_after["pending_count"]
        skipped_existing_sources = live_completed_set - set(uploaded_this_run_map.keys())
        uploaded_before_count = len(skipped_existing_sources)

        next_num_workers = min(max(1, args.max_workers), remaining_count) if remaining_count > 0 else 0
        next_rotation = run_number % next_num_workers if next_num_workers > 0 else 0
        reassignment_next_shard: dict[str, int] = {}
        for qpos, pitem in enumerate(pending_after):
            if next_num_workers > 0:
                reassignment_next_shard[pitem["source_path"]] = compute_shard_owner(
                    qpos, next_num_workers, rotation=next_rotation
                )

        for src, frec in list(merged_failures.items()):
            frec = dict(frec)
            if src in reassignment_next_shard:
                frec["reassigned_next_shard"] = reassignment_next_shard[src]
            merged_failures[src] = frec

        all_complete = remaining_count == 0 and verified_count == total_source_count
        should_continue = (verified_count < total_source_count) or (remaining_count > 0)

        # Load & append persistent history
        history_doc, h_stat = tgt_hf.read_json_with_status(target_repo, "logs/history.json")
        history_runs: list[dict[str, Any]] = (
            list(history_doc.get("runs", [])) if h_stat == "ok" and isinstance(history_doc, dict) else []
        )
        run_hist_entry = {
            "run_number": run_number,
            "run_id": run_id,
            "updated_at": utc_now(),
            "updated_ist": ist_now_str(),
            "uploaded_before": uploaded_before_count,
            "uploaded_this_run": len(uploaded_this_run_map),
            "verified_total": verified_count,
            "remaining": remaining_count,
            "checkpoints": len(checkpoint_docs),
            "failed_this_run": len(failed_this_run_map),
            "tracked_failures": len(merged_failures),
            "complete": all_complete,
        }
        # Replace entry if same run_number re-ran cleanly, else append
        history_runs = [r for r in history_runs if int(r.get("run_number", -1)) != run_number]
        history_runs.append(run_hist_entry)
        history_runs.sort(key=lambda r: int(r.get("run_number", 0)))

        master_txt = build_detailed_render_status_txt(
            run_number=run_number,
            run_id=run_id,
            source_repo=source_repo,
            target_repo=target_repo,
            mp4_folder=mp4_folder,
            temp_prefix=temp_prefix,
            catalog=catalog_after,
            uploaded_this_run_map=uploaded_this_run_map,
            skipped_existing_sources=skipped_existing_sources,
            checkpoint_docs=checkpoint_docs,
            failed_this_run_map=failed_this_run_map,
            merged_failures=merged_failures,
            shard_rows=shard_rows,
            pending_after=pending_after,
            verified_count=verified_count,
            total_source_count=total_source_count,
            remaining_count=remaining_count,
            next_rotation=next_rotation,
            next_num_workers=next_num_workers,
            cooldown_seconds=args.cooldown_seconds,
            reassignment_next_shard=reassignment_next_shard,
            history_runs=history_runs,
        )
        summary_txt, remaining_txt, failures_txt = _build_remaining_and_summary_texts(
            run_number=run_number,
            run_id=run_id,
            source_repo=source_repo,
            target_repo=target_repo,
            mp4_folder=mp4_folder,
            total_source_count=total_source_count,
            uploaded_before_count=uploaded_before_count,
            uploaded_this_run_count=len(uploaded_this_run_map),
            verified_count=verified_count,
            remaining_count=remaining_count,
            checkpoint_docs=checkpoint_docs,
            failed_this_run_map=failed_this_run_map,
            merged_failures=merged_failures,
            catalog=catalog_after,
            reassignment_next_shard=reassignment_next_shard,
            cooldown_seconds=args.cooldown_seconds,
            next_num_workers=next_num_workers,
            next_rotation=next_rotation,
        )

        status_doc = {
            "updated_at": utc_now(),
            "updated_ist": ist_now_str(),
            "run_number": run_number,
            "run_id": run_id,
            "source_repo": source_repo,
            "target_repo": target_repo,
            "mp4_folder": mp4_folder,
            "temp_prefix": temp_prefix,
            "total_source_midis": total_source_count,
            "uploaded_before_run_count": uploaded_before_count,
            "verified_mp4_count": verified_count,
            "remaining_count": remaining_count,
            "uploaded_this_run_count": len(uploaded_this_run_map),
            "skipped_existing_count": len(skipped_existing_sources),
            "active_checkpoints_count": len(checkpoint_docs),
            "failed_this_run_count": len(failed_this_run_map),
            "active_tracked_failures_count": len(merged_failures),
            "stopped_early_for_cooldown": stopped_early_any,
            "cooldown_seconds": args.cooldown_seconds,
            "next_run_rotation": next_rotation,
            "next_run_workers": next_num_workers,
            "complete": all_complete,
        }
        failures_doc = {
            "updated_at": utc_now(),
            "failed_count": len(merged_failures),
            "failures": merged_failures,
        }
        completed_doc = {
            "updated_at": utc_now(),
            "verified_count": verified_count,
            "completed_sources": [c["source_path"] for c in completed_after],
        }
        history_out_doc = {
            "updated_at": utc_now(),
            "total_runs": len(history_runs),
            "runs": history_runs,
        }

        tmp_dir = Path(tempfile.mkdtemp(prefix="fahh_merge_"))
        try:
            (tmp_dir / "render_status.txt").write_text(master_txt, encoding="utf-8")
            (tmp_dir / "progress_summary.txt").write_text(summary_txt, encoding="utf-8")
            (tmp_dir / "remaining_alphabetical.txt").write_text(remaining_txt, encoding="utf-8")
            (tmp_dir / "failures_detailed.txt").write_text(failures_txt, encoding="utf-8")
            (tmp_dir / "batch_status.json").write_text(json.dumps(status_doc, indent=2), encoding="utf-8")
            (tmp_dir / "failures.json").write_text(json.dumps(failures_doc, indent=2), encoding="utf-8")
            (tmp_dir / "completed.json").write_text(json.dumps(completed_doc, indent=2), encoding="utf-8")
            (tmp_dir / "history.json").write_text(json.dumps(history_out_doc, indent=2), encoding="utf-8")

            run_snap_name = f"run_{run_number:04d}_{utc_compact()}.txt"
            files_to_commit: list[tuple[str | Path, str]] = [
                (tmp_dir / "render_status.txt", "logs/render_status.txt"),
                (tmp_dir / "progress_summary.txt", "logs/progress_summary.txt"),
                (tmp_dir / "remaining_alphabetical.txt", "logs/remaining_alphabetical.txt"),
                (tmp_dir / "failures_detailed.txt", "logs/failures_detailed.txt"),
                (tmp_dir / "render_status.txt", f"logs/runs/{run_snap_name}"),
                (tmp_dir / "batch_status.json", "logs/batch_status.json"),
                (tmp_dir / "failures.json", "logs/failures.json"),
                (tmp_dir / "completed.json", "logs/completed.json"),
                (tmp_dir / "history.json", "logs/history.json"),
            ]
            for s_idx, lp in sorted(worker_logs.items()):
                if lp.exists() and lp.stat().st_size > 0:
                    files_to_commit.append((lp, f"logs/workers/run_{run_number:04d}_worker_{s_idx:02d}.log"))

            tgt_hf.commit_files(
                target_repo,
                files_to_commit,
                commit_message=(
                    f"Run #{run_number} logs: {verified_count}/{total_source_count} verified MP4s "
                    f"(+{len(uploaded_this_run_map)} uploaded, {uploaded_before_count} prior, "
                    f"{len(failed_this_run_map)} failed, {len(checkpoint_docs)} temp ckpts)"
                ),
                verify_first_path=True,
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        print(summary_txt, flush=True)
        print(
            f"[merge] Run #{run_number} verified={verified_count}/{total_source_count} | "
            f"uploaded_before={uploaded_before_count} | uploaded_this_run={len(uploaded_this_run_map)} | "
            f"skipped={len(skipped_existing_sources)} | checkpointed={len(checkpoint_docs)} | "
            f"failed_this_run={len(failed_this_run_map)} | remaining={remaining_count} | "
            f"should_continue={should_continue}",
            flush=True,
        )
        set_github_outputs(
            {
                "target_repo": target_repo,
                "verified_count": verified_count,
                "total_count": total_source_count,
                "remaining_count": remaining_count,
                "uploaded_before": uploaded_before_count,
                "uploaded_this_run": len(uploaded_this_run_map),
                "skipped_count": len(skipped_existing_sources),
                "checkpointed_count": len(checkpoint_docs),
                "failed_count": len(merged_failures),
                "should_continue": str(should_continue).lower(),
            }
        )
    finally:
        close_fn()
    return 0


# ---------------------------------------------------------------------- Mode: TRIAL
def cmd_trial(
    args: argparse.Namespace,
    *,
    browser_factory: Optional[Callable[[], Any]] = None,
) -> int:
    """Render ONE long (>5 min) MIDI into `<target_repo>/trial/` using full chunked pipeline."""
    source_token, target_token = _resolve_tokens(args)

    eff_factory = browser_factory or (
        lambda: _default_browser_factory(
            args.fps, args.width, args.height, float(args.stall_timeout_seconds)
        )
    )

    src_hf, tgt_hf, close_fn = _open_hf_clients(source_token, target_token)
    try:
        target_repo, _ = resolve_target_and_temp(tgt_hf, args.target_repo, temp_prefix=args.temp_prefix)
        tree = src_hf.list_dataset_files(args.source_repo)
        all_midis = sorted(
            p for p in tree if is_midi_file(p) and not p.startswith(("mp4/", "videos/", "temp/", "logs/", "trial/"))
        )
        if not all_midis:
            raise RuntimeError(f"No MIDI files found in {args.source_repo}")

        sorted_by_size = sorted(all_midis, key=lambda p: tree.get(p, 0), reverse=True)
        pool = sorted_by_size[: min(len(sorted_by_size), max(25, args.max_candidates))]
        random.shuffle(pool)

        browser_ref: dict[str, Any] = {"fm": None}
        work_dir = Path(tempfile.mkdtemp(prefix="fahh_trial_"))
        try:
            chosen_src: Optional[str] = None
            chosen_info: Optional[dict[str, Any]] = None

            fm = eff_factory()
            browser_ref["fm"] = fm
            for cand in pool:
                cand_mid = work_dir / posixpath.basename(cand)
                try:
                    src_hf.download_file(args.source_repo, cand, cand_mid, prefer_raw=True, expected_min_bytes=16)
                    info = fm.load_midi(cand_mid)
                    dur = float(info.get("duration", 0))
                    print(f"[trial] Probed {cand}: duration={dur:.1f}s ({info.get('noteCount', 0)} notes)", flush=True)
                    if dur >= args.min_duration:
                        chosen_src = cand
                        chosen_info = info
                        break
                except Exception as exc:
                    print(f"[trial] Skip probe error on {cand}: {exc}", file=sys.stderr, flush=True)
                finally:
                    cand_mid.unlink(missing_ok=True)

            if not chosen_src:
                chosen_src = sorted_by_size[0]
                chosen_mid = work_dir / posixpath.basename(chosen_src)
                src_hf.download_file(args.source_repo, chosen_src, chosen_mid, prefer_raw=True, expected_min_bytes=16)
                chosen_info = fm.load_midi(chosen_mid)

            assert chosen_src is not None
            dst_trial = f"trial/{posixpath.splitext(chosen_src.lstrip('/'))[0]}.mp4"
            trial_item = {
                "alpha_index": 0,
                "song_id": f"trial_{song_checkpoint_id(chosen_src)}",
                "source_path": chosen_src,
                "target_path": dst_trial,
            }
            outcome, payload = _render_song_with_checkpoint(
                src_hf=src_hf,
                tgt_hf=tgt_hf,
                item=trial_item,
                source_repo=args.source_repo,
                target_repo=target_repo,
                temp_prefix=args.temp_prefix,
                shard_index=0,
                item_idx=0,
                total_shard_items=1,
                fps=args.fps,
                width=args.width,
                height=args.height,
                crf=args.crf,
                preset=args.preset_x264,
                chunk_seconds=args.chunk_seconds,
                stall_timeout_s=args.stall_timeout_seconds,
                log_interval_s=args.log_interval,
                checkpoint_interval_s=args.checkpoint_interval_seconds,
                deadline_mono=time.monotonic() + float(args.max_runtime_seconds),
                safety_margin_s=float(args.safety_margin_seconds),
                stop_flag=lambda: False,
                work_dir=work_dir,
                browser_ref=browser_ref,
                browser_factory=eff_factory,
            )
            if outcome != "completed":
                raise RuntimeError(f"Trial render stopped before finishing: {outcome}")

            rec = payload["record"]
            local_mp4 = Path(payload["local_mp4"])
            trial_meta = {
                "rendered_at": utc_now(),
                "source_repo": args.source_repo,
                "target_repo": target_repo,
                "source_path": chosen_src,
                "target_path": dst_trial,
                "song_info": chosen_info,
                "render_record": rec,
            }
            meta_file = work_dir / "trial_meta.json"
            meta_file.write_text(json.dumps(trial_meta, indent=2), encoding="utf-8")

            tgt_hf.commit_files(
                target_repo,
                [(local_mp4, dst_trial), (meta_file, "trial/latest_trial.json")],
                commit_message=f"Trial render ({rec['duration_s']}s, {rec['frames']}f): {chosen_src}",
                verify_first_path=True,
            )
            print(
                f"[trial] SUCCESS -> https://huggingface.co/datasets/{target_repo}/blob/main/{dst_trial}",
                flush=True,
            )
        finally:
            if browser_ref.get("fm") is not None:
                try:
                    browser_ref["fm"].close()
                except Exception:
                    pass
            shutil.rmtree(work_dir, ignore_errors=True)
    finally:
        close_fn()
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Fahh MIDI 20-worker HF batch coordinator (rdxradirtor/gytf65dy5ngfkhg)")
    ap.add_argument("--mode", required=True, choices=("prepare", "worker", "merge", "trial"))
    ap.add_argument("--source-repo", default=DEFAULT_SOURCE_REPO)
    ap.add_argument("--target-repo", default=DEFAULT_TARGET_REPO)
    ap.add_argument("--mp4-folder", default=DEFAULT_MP4_FOLDER)
    ap.add_argument("--temp-prefix", default=DEFAULT_TEMP_PREFIX)
    ap.add_argument("--source-token", default=None)
    ap.add_argument("--target-token", default=None)
    ap.add_argument("--plan", default="batch_state/pending.json")
    ap.add_argument("--max-workers", type=int, default=DEFAULT_MAX_WORKERS)
    ap.add_argument("--run-number", type=int, default=1)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--shard-index", type=int, default=0)
    ap.add_argument("--shard-total", type=int, default=1)
    ap.add_argument("--max-runtime-seconds", type=int, default=DEFAULT_MAX_RUNTIME_SECONDS)
    ap.add_argument("--safety-margin-seconds", type=int, default=DEFAULT_SAFETY_MARGIN_SECONDS)
    ap.add_argument("--checkpoint-interval-seconds", type=int, default=DEFAULT_CHECKPOINT_INTERVAL_SECONDS)
    ap.add_argument("--cooldown-seconds", type=int, default=DEFAULT_COOLDOWN_SECONDS)
    ap.add_argument("--commit-batch", type=int, default=DEFAULT_COMMIT_BATCH)
    ap.add_argument("--chunk-seconds", type=int, default=DEFAULT_CHUNK_SECONDS)
    ap.add_argument("--fps", type=int, default=DEFAULT_FPS)
    ap.add_argument("--width", type=int, default=DEFAULT_WIDTH)
    ap.add_argument("--height", type=int, default=DEFAULT_HEIGHT)
    ap.add_argument("--crf", type=int, default=DEFAULT_CRF)
    ap.add_argument("--preset-x264", default=DEFAULT_PRESET_X264)
    ap.add_argument(
        "--stall-timeout-seconds",
        type=float,
        default=float(os.environ.get("FAHH_STALL_TIMEOUT_S", str(DEFAULT_STALL_TIMEOUT_SECONDS))),
    )
    ap.add_argument(
        "--log-interval",
        type=float,
        default=float(os.environ.get("FAHH_LOG_INTERVAL_S", "120")),
    )
    ap.add_argument("--min-duration", type=float, default=300.0)
    ap.add_argument("--max-candidates", type=int, default=60)
    ap.add_argument("--report", default="batch_state/worker_report.json")
    ap.add_argument("--reports-dir", default="batch_state/reports")
    ap.add_argument("--no-stagger", action="store_true")
    ap.add_argument("--no-work-stealing", action="store_true")
    return ap


def main(argv: Optional[list[str]] = None) -> int:
    ap = build_arg_parser()
    args = ap.parse_args(argv)
    if args.mode == "prepare":
        return cmd_prepare(args)
    if args.mode == "worker":
        return cmd_worker(args)
    if args.mode == "trial":
        return cmd_trial(args)
    return cmd_merge(args)


if __name__ == "__main__":
    raise SystemExit(main())
