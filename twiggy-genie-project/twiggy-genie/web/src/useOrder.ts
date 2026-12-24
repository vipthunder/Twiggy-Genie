import { useEffect, useState } from "react";
import { ApiError, stream } from "./api";
import { messageOf } from "./format";
import type { Order } from "./types";

const RETRY_MS = 2000;

/** Follow one order live. A dropped connection resumes from the last event the server sent. */
export function useOrder(orderId: string) {
  const [order, setOrder] = useState<Order | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [round, setRound] = useState(0);

  useEffect(() => {
    const abort = new AbortController();
    let lastId = "0";

    const follow = async () => {
      while (!abort.signal.aborted) {
        try {
          const events = stream(`/api/orders/${orderId}/stream`, {
            headers: { "Last-Event-ID": lastId },
            signal: abort.signal,
          });
          for await (const event of events) {
            if (event.name === "end") return;
            if (event.name === "status") {
              lastId = event.id;
              setOrder(event.data as unknown as Order);
              setProblem(null);
            }
          }
        } catch (error) {
          if (abort.signal.aborted) return;
          if (error instanceof ApiError && error.status >= 400 && error.status < 500) {
            setProblem(messageOf(error));
            return;
          }
          setProblem("Reconnecting to live updates…");
        }
        await new Promise((resolve) => setTimeout(resolve, RETRY_MS));
      }
    };
    void follow();
    return () => abort.abort();
  }, [orderId, round]);

  return { order, problem, refresh: () => setRound((n) => n + 1) };
}
