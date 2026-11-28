// Per-key concurrency limiter (FIFO). Used per extractor and for the analyze call.
export function createLimiter() {
  const state = new Map();
  return {
    acquire(key, max = Infinity) {
      let s = state.get(key);
      if (!s) {
        s = { active: 0, queue: [] };
        state.set(key, s);
      }
      return new Promise((resolve) => {
        const grant = () => {
          s.active++;
          let released = false;
          resolve(() => {
            if (released) return;
            released = true;
            s.active--;
            const next = s.queue.shift();
            if (next) next();
          });
        };
        if (s.active < max) grant();
        else s.queue.push(grant);
      });
    },
  };
}
