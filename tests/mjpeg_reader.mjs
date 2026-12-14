import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { test } from 'node:test';

const path = new URL('../scam/ui/js/lib/mjpeg.js', import.meta.url);
const source = await readFile(path, 'base64');
const { mjpegFrames, startMjpeg, stopMjpeg } = await import(`data:text/javascript;base64,${source}`);
const frameSize = (size) => {
  const bytes = Buffer.alloc(4);
  bytes.writeUInt32BE(size);
  return bytes;
};
const packet = (bytes) => Buffer.concat([frameSize(bytes.length), bytes]);

test('reads split headers, split JPEGs and multiple frames from one chunk', async () => {
  const inputs = [Buffer.from([255, 216, 13, 10, 255, 217]), Buffer.from([1, 2, 3])];
  const payload = Buffer.concat(inputs.map(packet));
  const pieces = [payload.subarray(0, 2), payload.subarray(2, 7), payload.subarray(7)];
  const body = new ReadableStream({
    start(controller) {
      for (const piece of pieces) controller.enqueue(piece);
      controller.close();
    },
  });
  const output = [];
  for await (const bytes of mjpegFrames(body)) output.push(Buffer.from(bytes));
  assert.deepEqual(output, inputs);
});

test('rejects oversized frames and releases the reader', async () => {
  let cancelled = false;
  const body = new ReadableStream({
    start(controller) {
      controller.enqueue(frameSize(8 * 1024 * 1024 + 1));
    },
    cancel() { cancelled = true; },
  });
  await assert.rejects(mjpegFrames(body).next(), /Invalid JPEG frame size/);
  assert.equal(cancelled, true);
  assert.equal(body.locked, false);
});

test('leaving the page aborts streaming; the same camera can start a new request', async () => {
  const originalFetch = globalThis.fetch;
  globalThis.window = { location: { href: 'http://127.0.0.1:8600/' } };
  const signals = [];
  globalThis.fetch = async (url, { signal }) => {
    assert.equal(url.searchParams.get('format'), 'framed');
    signals.push(signal);
    return {
      ok: true,
      body: new ReadableStream({
        start(controller) {
          controller.enqueue(packet(Buffer.from([255, 216, 255, 217])));
          signal.addEventListener('abort', () => controller.error(signal.reason));
        },
      }),
    };
  };
  const img = { src: '', dataset: { streamUrl: '/camera', fallbackUrl: '/snapshot' } };
  try {
    startMjpeg(img);
    await new Promise(setImmediate);
    assert.match(img.src, /^blob:/);
    stopMjpeg(img);
    assert.equal(signals[0].aborted, true);
    startMjpeg(img);
    await new Promise(setImmediate);
    assert.equal(signals.length, 2);
    assert.equal(signals[1].aborted, false);
    assert.match(img.src, /^blob:/);
  } finally {
    stopMjpeg(img);
    globalThis.fetch = originalFetch;
    delete globalThis.window;
  }
});
