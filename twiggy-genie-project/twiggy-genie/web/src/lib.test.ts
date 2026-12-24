import { beforeAll, describe, expect, it, vi } from "vitest";
import type { ChatMessage, ToolCall } from "./types";

// The modules under test touch these at import time; everything else runs in plain Node.
vi.stubGlobal("localStorage", { getItem: () => null, setItem() {}, removeItem() {} });
vi.stubGlobal("window", { location: { origin: "http://localhost:5173" } });

let parseEvents: typeof import("./api").parseEvents;
let applyEvent: typeof import("./useChat").applyEvent;
let describeTool: typeof import("./format").describeTool;

beforeAll(async () => {
  ({ parseEvents } = await import("./api"));
  ({ applyEvent } = await import("./useChat"));
  ({ describeTool } = await import("./format"));
});

const empty: ChatMessage = {
  key: "k",
  role: "assistant",
  content: "",
  toolCalls: [],
  preview: null,
  orderId: null,
  awaitingYes: false,
  error: null,
  streaming: true,
};

describe("parseEvents", () => {
  it("keeps an incomplete event for the next chunk", () => {
    const first = parseEvents('event: text\ndata: {"delta":"Hi"}\n\nevent: te');
    expect(first.events).toEqual([{ id: "", name: "text", data: { delta: "Hi" } }]);
    const second = parseEvents(`${first.rest}xt\ndata: {"delta":"!"}\n\n`);
    expect(second.events[0]?.data).toEqual({ delta: "!" });
    expect(second.rest).toBe("");
  });

  it("reads IDs and ignores heartbeats and retry hints", () => {
    const { events } = parseEvents(
      'retry: 2000\n\n: heartbeat\n\nid: 3\r\nevent: status\r\ndata: {"status":"PREPARING"}\r\n\r\n',
    );
    expect(events).toEqual([{ id: "3", name: "status", data: { status: "PREPARING" } }]);
  });
});

describe("applyEvent", () => {
  it("streams text and withdraws it when the model restarts", () => {
    let message = applyEvent(empty, "text", { delta: "Half a" });
    message = applyEvent(message, "text_reset", { text: "" });
    message = applyEvent(message, "text", { delta: "Whole reply" });
    expect(message.content).toBe("Whole reply");
  });

  it("fills in a tool call when it ends", () => {
    let message = applyEvent(empty, "tool_start", { id: 0, name: "view_cart", arguments: {} });
    expect(message.toolCalls[0]?.ok).toBeUndefined();
    message = applyEvent(message, "tool_end", { id: 0, name: "view_cart", arguments: {}, ok: true });
    expect(message.toolCalls).toHaveLength(1);
    expect(message.toolCalls[0]?.ok).toBe(true);
  });

  it("asks for a yes only after a preview", () => {
    expect(applyEvent(empty, "text", { delta: "ok?" }).awaitingYes).toBe(false);
    expect(applyEvent(empty, "preview", { total_amount: 1 }).awaitingYes).toBe(true);
  });
});

describe("describeTool", () => {
  const call = (name: string, args: ToolCall["arguments"], ok?: boolean, result?: ToolCall["result"]) =>
    describeTool({ id: 0, name, arguments: args, ok, result });

  it("spells out search filters and results", () => {
    const line = call(
      "search_restaurants",
      { query: "dosa", max_price: 300, exclude_allergens: ["tree_nut"] },
      true,
      { total_dishes: 1, total_restaurants: 1 },
    );
    expect(line.action).toBe("Searched for “dosa”: under ₹300, no tree nut");
    expect(line.outcome).toBe("1 dish at 1 restaurant");
  });

  it("shows why a call was refused", () => {
    expect(call("add_to_cart", { dish_id: "D1" }, false, { message: "Contains peanut." }).outcome).toBe(
      "Contains peanut.",
    );
  });

  it("claims no outcome while running", () => {
    expect(call("preview_order", {}).outcome).toBe("");
  });
});
