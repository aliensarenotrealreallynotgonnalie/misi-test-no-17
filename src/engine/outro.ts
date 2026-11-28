/* ------------------------------------------------------------------ *
 *  Fahh MIDI · Smooth 3-second Outro Physics
 *
 *  Pure deterministic kinematics appended purely visually after
 *  `song.duration` (without modifying MIDI events or audio):
 *    1) First 2.0 s (`coastDuration`): waterfall speed smoothly
 *       decelerates from 1.0× to 0.0× using a C¹ raised-cosine curve,
 *       with beat lines & measure numbers suppressed so blank guide
 *       lines glide smoothly to rest.
 *    2) Final 1.0 s (`restDuration`): complete stationary hold at 0×,
 *       representing a clean, calm end to the performance.
 * ------------------------------------------------------------------ */

export const DEFAULT_OUTRO_SECONDS = 3.0;
export const DEFAULT_OUTRO_COAST_SECONDS = 2.0;

export interface OutroState {
  /** True strictly after the MIDI's final note release (`t > songDuration`). */
  inOutro: boolean;
  /** Seconds elapsed since `songDuration` (>= 0). */
  elapsed: number;
  /** Total configured outro tail duration (s). */
  tailDuration: number;
  /** Duration of the smooth deceleration coast phase (s). */
  coastDuration: number;
  /** Duration of the final stationary rest hold phase (s). */
  restDuration: number;
  /** Normalized progress across the coast phase in [0, 1]. */
  coastProgress: number;
  /** True during the final complete-stop hold (`elapsed >= coastDuration`). */
  isStopped: boolean;
  /** Instantaneous waterfall scroll speed multiplier in [0, 1] (1 during piece, 0 at stop). */
  speedFactor: number;
  /** Smoothly decelerated monotonic time (s) used for vertical lane scrolling. */
  scrollTime: number;
}

const clamp01 = (v: number) => Math.max(0, Math.min(1, v));

export function computeOutroState(t: number, songDuration: number, tailOutSeconds: number = DEFAULT_OUTRO_SECONDS): OutroState {
  const tail = Math.max(0, tailOutSeconds);
  const songEnd = Math.max(0, songDuration);
  if (tail <= 0 || t <= songEnd) {
    const coast = Math.min(DEFAULT_OUTRO_COAST_SECONDS, tail * (2 / 3));
    return {
      inOutro: false,
      elapsed: 0,
      tailDuration: tail,
      coastDuration: coast,
      restDuration: Math.max(0, tail - coast),
      coastProgress: 0,
      isStopped: false,
      speedFactor: 1,
      scrollTime: t,
    };
  }

  // Standard 3.0 s outro -> 2.0 s smooth deceleration + 1.0 s complete stop hold.
  // Smaller custom tails scale proportionally (2/3 coast, 1/3 hold); larger tails hold longer after 2.0 s stop.
  const coastDuration = tail >= DEFAULT_OUTRO_SECONDS ? DEFAULT_OUTRO_COAST_SECONDS : tail * (2 / 3);
  const restDuration = Math.max(0, tail - coastDuration);
  const elapsed = Math.min(tail, Math.max(0, t - songEnd));
  const u = coastDuration > 1e-6 ? clamp01(elapsed / coastDuration) : 1;

  // Raised-cosine velocity v(u) = 0.5 * (1 + cos(pi * u)):
  //   v(0) = 1.0 (zero jerk transition from piece playback)
  //   v(1) = 0.0, v'(1) = 0.0 (graceful easing to complete stop)
  const isStopped = elapsed >= coastDuration - 1e-6;
  const speedFactor = isStopped ? 0 : 0.5 * (1 + Math.cos(Math.PI * u));
  const integral = coastDuration * (0.5 * u + Math.sin(Math.PI * u) / (2 * Math.PI));

  return {
    inOutro: true,
    elapsed,
    tailDuration: tail,
    coastDuration,
    restDuration,
    coastProgress: u,
    isStopped,
    speedFactor,
    scrollTime: songEnd + integral,
  };
}
