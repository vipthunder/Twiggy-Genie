import { useCallback, useEffect, useRef, useState } from "react";
import { api, post, stream } from "./api";
import { messageOf } from "./format";
import type { Cart, ChatMessage, Order, Preview, ToolCall } from "./types";

const blank = (role: ChatMessage["role"], content = ""): ChatMessage => ({
  key: crypto.randomUUID(),
  role,
  content,
  toolCalls: [],
  preview: null,
  orderId: null,
  awaitingYes: false,
  error: null,
  streaming: role === "assistant",
});

/** What one server event does to the reply being streamed. */
export function applyEvent(
  message: ChatMessage,
  name: string,
  data: Record<string, unknown>,
): ChatMessage {
  switch (name) {
    case "text":
      return { ...message, content: message.content + String(data.delta) };
    case "text_reset":
      return { ...message, content: String(data.text) };
    case "tool_start":
      return { ...message, toolCalls: [...message.toolCalls, data as unknown as ToolCall] };
    case "tool_end":
      return {
        ...message,
        toolCalls: message.toolCalls.map((c) => (c.id === data.id ? (data as unknown as ToolCall) : c)),
      };
    case "preview":
      return { ...message, preview: data as unknown as Preview, awaitingYes: true };
    case "order":
      return { ...message, orderId: String(data.order_id) };
    case "error":
      return { ...message, error: String(data.message) };
    case "done":
      return { ...message, streaming: false };
    default:
      return message;
  }
}

export function useChat(onCart: (cart: Cart) => void, onOrder: (order: Order) => void) {
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [busy, setBusy] = useState(false);
  const running = useRef(false);

  useEffect(() => {
    let current = true;
    api
      .history()
      .then((rows) => {
        if (!current || running.current) return;
        setMessages(
          rows.map((row) => ({
            ...blank(row.role, row.content),
            toolCalls: row.tool_calls,
            preview: row.preview,
            orderId: row.order_id,
            awaitingYes: row.awaiting_yes,
            streaming: false,
          })),
        );
      })
      .catch(() => {})
      .finally(() => current && setLoaded(true));
    return () => {
      current = false;
    };
  }, []);

  const run = useCallback(
    async (path: string, body: unknown, userText: string | null): Promise<string> => {
      if (running.current) return "";
      running.current = true;
      setBusy(true);
      let reply = blank("assistant");
      const update = (next: ChatMessage) => {
        reply = next;
        setMessages((all) => all.map((m) => (m.key === next.key ? next : m)));
      };
      setMessages((all) => [
        ...all,
        ...(userText === null ? [] : [blank("user", userText)]),
        reply,
      ]);
      try {
        for await (const { name, data } of stream(path, post(body))) {
          if (name === "cart") onCart(data as unknown as Cart);
          if (name === "order") onOrder(data as unknown as Order);
          // Only the newest question can be answered, and any cart change withdraws it.
          if (name === "preview" || name === "cart") {
            setMessages((all) =>
              all.map((m) => (m.awaitingYes && m.key !== reply.key ? { ...m, awaitingYes: false } : m)),
            );
          }
          update(applyEvent(reply, name, data));
        }
        if (reply.streaming && !reply.error) {
          update({ ...reply, error: "The reply was cut off. Your cart shows what was saved." });
        }
      } catch (error) {
        update({ ...reply, error: messageOf(error) });
      } finally {
        update({ ...reply, streaming: false });
        running.current = false;
        setBusy(false);
      }
      return reply.content;
    },
    [onCart, onOrder],
  );

  return {
    messages,
    loaded,
    busy,
    send: useCallback((text: string) => run("/api/chat", { message: text }, text), [run]),
    review: useCallback(() => run("/api/chat/preview", undefined, null), [run]),
    confirm: useCallback(
      (pendingId: string) => {
        setMessages((all) => all.map((m) => (m.awaitingYes ? { ...m, awaitingYes: false } : m)));
        return run("/api/chat/confirm", { pending_id: pendingId }, "Yes");
      },
      [run],
    ),
    /** The cart changed outside chat, so no preview on screen can be approved any more. */
    withdraw: useCallback(
      () => setMessages((all) => all.map((m) => (m.awaitingYes ? { ...m, awaitingYes: false } : m))),
      [],
    ),
    clear: useCallback(async () => {
      await api.clearHistory();
      setMessages([]);
    }, []),
  };
}

export type ChatController = ReturnType<typeof useChat>;
