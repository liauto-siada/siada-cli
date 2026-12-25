import { describe, expect, test } from "bun:test";

// Stub minimal chrome global before importing modules that transitively register listeners
(globalThis as unknown as { chrome?: unknown }).chrome ??= {
  runtime: { onMessage: { addListener: () => {} } },
  tabs: { onRemoved: { addListener: () => {} } },
};

const { buildRemoteBridgeWsUrl, isSecureWebOrigin, mapToSharedBrowserTool } = await import("./remote-bridge");

describe("buildRemoteBridgeWsUrl", () => {
  test("converts https/http base URLs to wss/ws with default /ws/chrome-bridge path", () => {
    expect(buildRemoteBridgeWsUrl("https://agent.example.com", "tok_123")).toBe(
      "wss://agent.example.com/ws/chrome-bridge?token=tok_123",
    );
    expect(buildRemoteBridgeWsUrl("http://localhost:8000/", "tok_abc")).toBe(
      "ws://localhost:8000/ws/chrome-bridge?token=tok_abc",
    );
  });

  test("preserves explicit custom WebSocket path", () => {
    expect(buildRemoteBridgeWsUrl("wss://agent.example.com/custom/ws", "tok_1")).toBe(
      "wss://agent.example.com/custom/ws?token=tok_1",
    );
  });

  test("rejects unsupported protocols or empty inputs", () => {
    expect(() => buildRemoteBridgeWsUrl("javascript:alert(1)", "tok")).toThrow();
    expect(() => buildRemoteBridgeWsUrl("file:///etc/passwd", "tok")).toThrow();
    expect(() => buildRemoteBridgeWsUrl("https://agent.example.com", "")).toThrow();
  });
});

describe("mapToSharedBrowserTool", () => {
  test("maps shared actions and pins tabId strictly to authorizedTabId", () => {
    const readParams = mapToSharedBrowserTool("get_text", { tabId: 999, offset: 100, limit: 5000 }, 42);
    expect(readParams).toEqual({
      action: "read",
      tabId: 42,
      offset: 100,
      limit: 5000,
    });

    expect(mapToSharedBrowserTool("paragraphs", {}, 42)).toEqual({
      action: "paragraphs",
      tabId: 42,
    });
  });

  test("returns null for non-shared CDP/DOM actions", () => {
    expect(mapToSharedBrowserTool("click", { x: 10, y: 20 }, 42)).toBeNull();
    expect(mapToSharedBrowserTool("snapshot", {}, 42)).toBeNull();
    expect(mapToSharedBrowserTool("screenshot", {}, 42)).toBeNull();
  });
});

describe("isSecureWebOrigin", () => {
  test("allows https and loopback http origins", () => {
    expect(isSecureWebOrigin("https://siada.example.com")).toBe(true);
    expect(isSecureWebOrigin("http://localhost:4200")).toBe(true);
    expect(isSecureWebOrigin("http://127.0.0.1:4200")).toBe(true);
    expect(isSecureWebOrigin("http://[::1]:4200")).toBe(true);
  });

  test("rejects plaintext remote http and invalid origins", () => {
    expect(isSecureWebOrigin("http://evil.example.com")).toBe(false);
    expect(isSecureWebOrigin("javascript:alert(1)")).toBe(false);
    expect(isSecureWebOrigin("")).toBe(false);
    expect(isSecureWebOrigin(null)).toBe(false);
  });
});
