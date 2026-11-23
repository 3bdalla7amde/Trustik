// Injectable clock. now() is monotonic (for durations); epoch() is wall-clock (labels only).
export const realClock = {
  now: () => performance.now(),
  epoch: () => Date.now(),
};
