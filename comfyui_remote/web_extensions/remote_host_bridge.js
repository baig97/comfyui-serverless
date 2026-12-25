/**
 * ComfyUI Remote — Native Host Bridge for Missing Model Downloads
 *
 * Loaded synchronously in `<head>` before ComfyUI's Vue bundle mounts so
 * `GraphView` and the Missing Models right-side panel / Error Overlay /
 * Workflow Template Setup bind directly to our RunPod remote model downloader
 * instead of triggering local browser file downloads.
 *
 * Exposes ONLY the model-download surface of `window.__comfyDesktop2`:
 *   - isRemote()
 *   - downloadModel(url, filename, directory)
 *   - onDownloadProgress(callback)
 *   - listModelDownloads()
 *   - pauseDownload(jobRef)
 *   - resumeDownload(jobRef)
 *   - cancelDownload(jobRef)
 */
(function initComfyRemoteHostBridge() {
  if (typeof window === "undefined") return;
  if (window.__comfyDesktop2 && window.__comfyDesktop2.__comfyRemoteBridge) return;

  const listeners = new Set();
  let eventSource = null;
  let reconnectTimer = null;

  function emitProgress(evt) {
    if (!evt || typeof evt !== "object") return;
    for (const fn of Array.from(listeners)) {
      try {
        fn(evt);
      } catch (err) {
        console.error("[comfyui-remote] Download progress listener error:", err);
      }
    }
  }

  function ensureEventStream() {
    if (eventSource || listeners.size === 0 || typeof EventSource === "undefined") {
      return;
    }
    try {
      const es = new EventSource("/api/remote/models/events");
      eventSource = es;
      es.onmessage = (msg) => {
        try {
          const data = JSON.parse(msg.data);
          emitProgress(data);
        } catch (err) {
          console.warn("[comfyui-remote] Malformed model progress event:", err);
        }
      };
      es.onerror = () => {
        if (eventSource === es) {
          es.close();
          eventSource = null;
        }
        if (listeners.size > 0 && !reconnectTimer) {
          reconnectTimer = window.setTimeout(() => {
            reconnectTimer = null;
            ensureEventStream();
          }, 2000);
        }
      };
    } catch (err) {
      console.warn("[comfyui-remote] Failed opening model download SSE stream:", err);
    }
  }

  function maybeCloseEventStream() {
    if (listeners.size > 0) return;
    if (reconnectTimer) {
      window.clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    if (eventSource) {
      eventSource.close();
      eventSource = null;
    }
  }

  async function controlDownload(jobRef, action) {
    if (!jobRef) return false;
    const res = await fetch(
      `/api/remote/models/downloads/${encodeURIComponent(String(jobRef))}/${action}`,
      { method: "POST" }
    );
    if (!res.ok) return false;
    const data = await res.json().catch(() => ({}));
    return Boolean(data.ok);
  }

  const bridge = Object.assign(window.__comfyDesktop2 || {}, {
    __comfyRemoteBridge: true,

    // Returning false tells ComfyUI's missingModelDownload router to use this host bridge
    // instead of opening the model URL in a browser tab for local download.
    isRemote() {
      return false;
    },

    async downloadModel(url, filename, directory) {
      const res = await fetch("/api/remote/models/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url, filename, directory }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) {
        const msg = data.error || `Failed starting remote model download (HTTP ${res.status})`;
        throw new Error(msg);
      }
      // Emit initial status (`pending`/`downloading`/`completed`) BEFORE resolving `true`
      // so ComfyUI's missingModelDownload store binds `jobId` and does not treat the
      // resolved Promise as an already-finished unreported request.
      emitProgress(data);
      return true;
    },

    onDownloadProgress(callback) {
      if (typeof callback !== "function") {
        return () => {};
      }
      listeners.add(callback);
      ensureEventStream();
      return () => {
        listeners.delete(callback);
        maybeCloseEventStream();
      };
    },

    async listModelDownloads() {
      const res = await fetch("/api/remote/models/downloads");
      if (!res.ok) return [];
      const data = await res.json().catch(() => []);
      return Array.isArray(data) ? data : [];
    },

    async pauseDownload(jobRef) {
      return controlDownload(jobRef, "pause");
    },

    async resumeDownload(jobRef) {
      return controlDownload(jobRef, "resume");
    },

    async cancelDownload(jobRef) {
      return controlDownload(jobRef, "cancel");
    },
  });

  window.__comfyDesktop2 = bridge;
})();
