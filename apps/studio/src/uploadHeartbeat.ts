// A slow status request must not hold the next file block. The server still
// checks the grant, pause state, permissions and version inside the apply transaction.
export async function withUploadHeartbeat<T>(
  signal: AbortSignal,
  check: (signal: AbortSignal) => Promise<{state: {paused?: boolean; source_wins?: boolean}}>,
  send: (signal: AbortSignal) => Promise<T>,
): Promise<T> {
  signal.throwIfAborted();
  const stop = new AbortController();
  const active = AbortSignal.any([signal, stop.signal]);
  let timer: ReturnType<typeof setTimeout>;
  async function beat() {
    if (active.aborted) return;
    const deadline = AbortSignal.timeout(12000);
    try {
      const {state} = await check(AbortSignal.any([active, deadline]));
      if (state.paused || !state.source_wins) stop.abort();
    } catch (e) {
      const status = (e as {status?: number})?.status;
      if (status && [401, 403, 404, 409].includes(status)) stop.abort(e);
    }
    if (!active.aborted) timer = setTimeout(beat, 8000);
  }
  timer = setTimeout(beat, 8000);
  try {
    const data = await send(active);
    active.throwIfAborted();
    return data;
  } finally {
    clearTimeout(timer);
    stop.abort();
  }
}
