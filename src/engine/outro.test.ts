import assert from "node:assert/strict";
import test from "node:test";
import { computeOutroState, DEFAULT_OUTRO_SECONDS } from "./outro";
import { DEFAULTS } from "./settings";

test("default outro is 3 seconds cleanly divided into 2s smooth deceleration + 1s static hold", () => {
  assert.equal(DEFAULTS.video.tailOutSeconds, 3);
  const dur = 10.0;

  // Before piece ends -> unchanged 1:1 clock and speed 1.0
  const pre = computeOutroState(9.5, dur, DEFAULT_OUTRO_SECONDS);
  assert.equal(pre.inOutro, false);
  assert.equal(pre.speedFactor, 1);
  assert.equal(pre.scrollTime, 9.5);

  // Entry at t == dur -> C1 continuous velocity = 1.0
  const atEnd = computeOutroState(10.0, dur, DEFAULT_OUTRO_SECONDS);
  assert.equal(atEnd.inOutro, false);
  assert.equal(atEnd.scrollTime, 10.0);

  // Mid-coast (t = dur + 1.0s) -> decelerating (~0.5 speed), monotonic scroll progression
  const mid = computeOutroState(11.0, dur, DEFAULT_OUTRO_SECONDS);
  assert.equal(mid.inOutro, true);
  assert.equal(mid.isStopped, false);
  assert.ok(Math.abs(mid.speedFactor - 0.5) < 1e-6);
  assert.ok(mid.scrollTime > 10.5 && mid.scrollTime < 11.0);

  // End of coast (t = dur + 2.0s) -> complete stop (velocity = 0), moved 1.0s equivalent
  const stopped = computeOutroState(12.0, dur, DEFAULT_OUTRO_SECONDS);
  assert.equal(stopped.inOutro, true);
  assert.equal(stopped.isStopped, true);
  assert.equal(stopped.speedFactor, 0);
  assert.ok(Math.abs(stopped.scrollTime - 11.0) < 1e-6);

  // Final 1.0s rest hold (t = dur + 2.5s and 3.0s) -> completely stationary!
  const holdMid = computeOutroState(12.5, dur, DEFAULT_OUTRO_SECONDS);
  const holdEnd = computeOutroState(13.0, dur, DEFAULT_OUTRO_SECONDS);
  assert.equal(holdMid.speedFactor, 0);
  assert.equal(holdEnd.speedFactor, 0);
  assert.equal(holdMid.scrollTime, stopped.scrollTime);
  assert.equal(holdEnd.scrollTime, stopped.scrollTime);
});
