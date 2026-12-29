(() => {
  "use strict";

  function watch(controller, idleMs) {
    let timer;
    let timedOut = false;
    function activity() {
      clearTimeout(timer);
      timer = setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, idleMs);
    }
    activity();
    return { activity, stop: () => clearTimeout(timer), get timedOut() { return timedOut; } };
  }

  async function read(response, watcher, onProgress = () => {}) {
    watcher.activity();
    if (!response.body?.getReader) return response.blob();
    const reader = response.body.getReader();
    const type = response.headers.get("Content-Type") || "";
    // A compressed response's Content-Length is smaller than the decoded stream.
    const total = !response.headers.get("Content-Encoding") && Number(response.headers.get("Content-Length"));
    let bytes = 0;
    let lastUpdate = 0;
    const chunks = [];
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        watcher.activity();
        chunks.push(value);
        bytes += value.byteLength;
        const now = Date.now();
        if (now - lastUpdate >= 250) {
          onProgress(progress(bytes, total));
          lastUpdate = now;
        }
      }
      return new Blob(chunks, { type });
    } finally {
      reader.releaseLock();
    }
  }

  function progress(bytes, total) {
    const size = bytes >= 1024 * 1024
      ? `${(bytes / (1024 * 1024)).toFixed(1)} MB`
      : `${Math.max(1, Math.round(bytes / 1024))} KB`;
    return total > 0 ? `${Math.min(100, Math.floor(bytes / total * 100))}% · ${size}` : size;
  }

  window.FileTransfer = { watch, read, progress };
})();
