import assert from "node:assert/strict";
import test from "node:test";
import { parseMidi } from "./midi";
import { DEFAULT_SYNC } from "./settings";
import { buildManifest, frameOfMidiTime, midiTimeOfFrame, totalFrames } from "./sync";

/** Build a valid minimal Format-0 Standard MIDI File (120 BPM, 480 PPQ -> 960 ticks/sec). */
function buildSingleNoteMidi(onsetTicks: number, durTicks: number): Uint8Array {
  const vlq = (n: number): number[] => {
    const out = [n & 0x7f];
    let v = n >> 7;
    while (v > 0) {
      out.unshift((v & 0x7f) | 0x80);
      v >>= 7;
    }
    return out;
  };
  const trackEvents = [
    0x00, 0xff, 0x51, 0x03, 0x07, 0xa1, 0x20, // Set Tempo: 500,000 us/beat (120 BPM)
    ...vlq(onsetTicks), 0x90, 60, 100,        // Note On C4 vel 100
    ...vlq(durTicks), 0x80, 60, 0,            // Note Off C4
    0x00, 0xff, 0x2f, 0x00,                   // End of Track
  ];
  const len = trackEvents.length;
  return new Uint8Array([
    0x4d, 0x54, 0x68, 0x64, 0, 0, 0, 6, 0, 0, 0, 1, 0x01, 0xe0, // MThd: format 0, 1 track, 480 ppq
    0x4d, 0x54, 0x72, 0x6b, (len >> 24) & 0xff, (len >> 16) & 0xff, (len >> 8) & 0xff, len & 0xff,
    ...trackEvents,
  ]);
}

test("deterministic frame math preserves sub-frame inverse precision", () => {
  const sync = { ...DEFAULT_SYNC, fps: 60, leadInSeconds: 2.0, tailOutSeconds: 2.5 };
  // 240 ticks @ 960 ticks/s = 0.25s onset; 960 ticks = 1.0s duration (song ends at 1.25s)
  const song = parseMidi(buildSingleNoteMidi(240, 960), { fileName: "Sync_Check.mid" });
  const f = frameOfMidiTime(song.notes[0].start, sync);
  assert.equal(f, 135); // (0.25 + 2.0) * 60 = 135 exact
  assert.ok(Math.abs(midiTimeOfFrame(f, sync) - 0.25) < 1e-9);
  assert.equal(totalFrames(song, sync), Math.ceil((2.0 + song.duration + 2.5) * 60));
});

test("buildManifest handles normal and empty-note songs without throwing", () => {
  const sync = { ...DEFAULT_SYNC, fps: 60, width: 1920, height: 1200, leadInSeconds: 2.0, tailOutSeconds: 2.0 };
  const song = parseMidi(buildSingleNoteMidi(240, 1920), { fileName: "Sync_Check.mid" });

  const normalManifest = buildManifest(song, sync);
  assert.ok(Math.abs(normalManifest.synchronization.firstNoteMidiTimeSeconds - 0.25) < 1e-6);
  assert.ok(Math.abs(normalManifest.synchronization.firstNoteVideoTimeSeconds - 2.25) < 1e-6);
  assert.equal(normalManifest.synchronization.firstNoteVideoFrame, 135);

  const emptySong = { ...song, notes: [] };
  const emptyManifest = buildManifest(emptySong, sync);
  assert.equal(emptyManifest.synchronization.firstNoteMidiTimeSeconds, 0);
  assert.equal(emptyManifest.synchronization.firstNoteVideoTimeSeconds, 2.0);
  assert.equal(emptyManifest.synchronization.firstNoteVideoFrame, 120);
});
