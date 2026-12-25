import { mountFloatingLauncher, OPEN_SIDEPANEL_MESSAGE } from "./launcher";

// Only the top-level page gets an entry point; never duplicate it in iframes.
if (window === window.top) {
  mountFloatingLauncher(
    document,
    chrome.runtime.getURL("icons/icon48.png"),
    async () => {
      const response = await chrome.runtime.sendMessage({ type: OPEN_SIDEPANEL_MESSAGE });
      if (response?.ok !== true) {
        throw new Error(response?.error || "The extension did not open the side panel");
      }
    },
  );

  // Let web apps auto-discover this extension and invoke Remote Bridge RPCs
  // without requiring `externally_connectable` domain whitelists in manifest.json.
  // Security is enforced in the background service worker via trusted origin
  // allowlisting and an isolated extension confirmation popup for new origins.
  const ALLOWED_RPC_TYPES = new Set([
    "remote_bridge_connect",
    "remote_bridge_disconnect",
    "remote_bridge_list_tabs",
    "remote_bridge_status",
    "remote_bridge_ping",
  ]);

  const announceRemoteBridge = () => {
    window.postMessage(
      {
        type: "siada_remote_bridge_announce",
        extensionId: chrome.runtime.id,
        version: chrome.runtime.getManifest().version,
        transport: "content_script",
      },
      window.location.origin,
    );
  };

  window.addEventListener("message", (event) => {
    if (event.source !== window) return;
    const data = event.data as Record<string, unknown> | undefined;
    if (!data || typeof data !== "object") return;

    if (data.type === "siada_remote_bridge_discover") {
      announceRemoteBridge();
      return;
    }

    if (data.type === "siada_remote_bridge_rpc") {
      const requestId = typeof data.requestId === "string" ? data.requestId : "";
      const payload = data.payload as Record<string, unknown> | undefined;
      if (!requestId || !payload || typeof payload !== "object") return;
      const rpcType = typeof payload.type === "string" ? payload.type : "";
      if (!ALLOWED_RPC_TYPES.has(rpcType)) {
        window.postMessage(
          {
            type: "siada_remote_bridge_rpc_response",
            requestId,
            response: { ok: false, error: `Unsupported RPC type: ${rpcType}` },
          },
          window.location.origin,
        );
        return;
      }

      void chrome.runtime
        .sendMessage({ ...payload, _viaContentScript: true })
        .then((response) => {
          window.postMessage(
            {
              type: "siada_remote_bridge_rpc_response",
              requestId,
              response: response ?? { ok: false, error: "Empty response from extension" },
            },
            window.location.origin,
          );
        })
        .catch((err) => {
          window.postMessage(
            {
              type: "siada_remote_bridge_rpc_response",
              requestId,
              response: {
                ok: false,
                error: err instanceof Error ? err.message : String(err),
              },
            },
            window.location.origin,
          );
        });
    }
  });
  announceRemoteBridge();
}