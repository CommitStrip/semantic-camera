const MAX_FRAME = 8 * 1024 * 1024;
const streams = new WeakMap();

export async function* mjpegFrames(body) {
  const reader = body.getReader();
  let pending = new Uint8Array(0);
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) return;
      const joined = new Uint8Array(pending.length + value.length);
      joined.set(pending);
      joined.set(value, pending.length);
      pending = joined;

      while (pending.length >= 4) {
        const size = new DataView(pending.buffer, pending.byteOffset).getUint32(0);
        if (size === 0 || size > MAX_FRAME) throw new Error('Invalid JPEG frame size');
        const end = 4 + size;
        if (pending.length < end) break;
        yield pending.subarray(4, end);
        pending = pending.subarray(end);
      }
    }
  } finally {
    try { await reader.cancel(); } catch (error) { /* aborted */ }
    reader.releaseLock();
  }
}

export function startMjpeg(img) {
  if (streams.has(img)) return;
  const controller = new AbortController();
  const stream = { controller, frameUrl: null };
  streams.set(img, stream);

  (async () => {
    const url = new URL(img.dataset.streamUrl, window.location.href);
    url.searchParams.set('format', 'framed');
    const response = await fetch(url, { signal: controller.signal });
    if (!response.ok || !response.body) throw new Error('MJPEG unavailable');
    for await (const frame of mjpegFrames(response.body)) {
      if (controller.signal.aborted) return;
      const previous = stream.frameUrl;
      stream.frameUrl = URL.createObjectURL(new Blob([frame], { type: 'image/jpeg' }));
      img.src = stream.frameUrl;
      if (previous) URL.revokeObjectURL(previous);
    }
  })().catch(() => {}).finally(() => {
    if (controller.signal.aborted) return;
    stopMjpeg(img);
    img.dataset.stream = 'snapshot';
    if (img.dataset.fallbackUrl) img.src = img.dataset.fallbackUrl;
  });
}

export function stopMjpeg(img) {
  const stream = streams.get(img);
  if (!stream) return;
  streams.delete(img);
  stream.controller.abort();
  if (stream.frameUrl) URL.revokeObjectURL(stream.frameUrl);
}
