import { useState } from "react";
import { api } from "../api";
import { STATUS_LABEL, messageOf, rupees } from "../format";
import type { Order, OrderStatus } from "../types";
import { useOrder } from "../useOrder";

const STAGES: OrderStatus[] = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"];
const TIME = new Intl.DateTimeFormat("en-IN", { hour: "numeric", minute: "2-digit", second: "2-digit" });

export function OrderCard({ orderId }: { orderId: string }) {
  const { order, problem, refresh } = useOrder(orderId);
  const [refusal, setRefusal] = useState<string | null>(null);
  if (!order) return <p className="hint">{problem ?? "Loading your order…"}</p>;

  const cancel = async () => {
    setRefusal(null);
    try {
      await api.cancel(orderId);
    } catch (error) {
      setRefusal(messageOf(error));
    }
    refresh();
  };
  return (
    <section className="order" aria-label={`Order ${orderId}`}>
      <header>
        <div>
          <h3 aria-live="polite">{STATUS_LABEL[order.status]}</h3>
          <p>
            {order.restaurant_name}, {rupees(order.total_amount)}
          </p>
        </div>
        {order.remaining_minutes > 0 && (
          <p className="eta">
            <strong>{order.remaining_minutes}</strong> min
          </p>
        )}
      </header>
      <Timeline order={order} />
      <footer>
        <span>{orderId}</span>
        {order.can_cancel && (
          <button className="link" onClick={() => void cancel()}>
            Cancel order
          </button>
        )}
      </footer>
      {(refusal ?? problem) && (
        <p className="problem" role="alert">
          {refusal ?? problem}
        </p>
      )}
    </section>
  );
}

function Timeline({ order }: { order: Order }) {
  const reached = new Map(order.timeline.map((entry) => [entry.status, entry.at]));
  const cancelledAt = reached.get("CANCELLED");
  const shown = cancelledAt ? [...STAGES.filter((s) => reached.has(s)), "CANCELLED" as const] : STAGES;
  return (
    <ol className="timeline">
      {shown.map((status) => {
        const at = reached.get(status);
        return (
          <li key={status} data-reached={Boolean(at)} data-cancelled={status === "CANCELLED"}>
            <span>{STATUS_LABEL[status]}</span>
            {at && <time dateTime={at}>{TIME.format(new Date(at))}</time>}
          </li>
        );
      })}
    </ol>
  );
}
