import { afterEach, expect, it, vi } from "vitest";
import { connectUpdateSocket } from "./components";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("reconnects after disconnect but never reconnects after cleanup", () => {
  vi.useFakeTimers();
  const sockets: { onclose?: () => void; close: () => void }[] = [];
  class FakeSocket {
    onclose?: () => void;
    constructor() { sockets.push(this); }
    close() { this.onclose?.(); }
  }
  vi.stubGlobal("window", globalThis);
  vi.stubGlobal("location", { protocol: "http:", host: "localhost" });
  vi.stubGlobal("WebSocket", FakeSocket);
  const cleanup = connectUpdateSocket(() => {});
  expect(sockets).toHaveLength(1);
  sockets[0].onclose?.();
  vi.advanceTimersByTime(5000);
  expect(sockets).toHaveLength(2);
  cleanup();
  vi.advanceTimersByTime(5000);
  expect(sockets).toHaveLength(2);
});
