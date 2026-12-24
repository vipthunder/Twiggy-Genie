import { useEffect, useState } from "react";
import { api } from "../api";
import { STATUS_LABEL, messageOf, rupees } from "../format";
import type { Order } from "../types";
import { OrderCard } from "./OrderCard";

const DATE = new Intl.DateTimeFormat("en-IN", { dateStyle: "medium", timeStyle: "short" });

export function Orders({ onBrowse }: { onBrowse: () => void }) {
  const [orders, setOrders] = useState<Order[] | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  useEffect(() => {
    api.orders().then(setOrders, (error) => setProblem(messageOf(error)));
  }, []);

  return (
    <div className="pane browse">
      <h1>Orders</h1>
      {problem && (
        <p className="problem" role="alert">
          {problem}
        </p>
      )}
      {orders?.length === 0 && (
        <p className="empty-note">
          You haven’t ordered yet.{" "}
          <button className="link" onClick={onBrowse}>
            Browse the menu
          </button>
        </p>
      )}
      {orders?.map((order) =>
        ["DELIVERED", "CANCELLED"].includes(order.status) ? (
          <article key={order.order_id} className="past-order">
            <div>
              <h2>{order.restaurant_name}</h2>
              <p>{order.items.map((item) => `${item.quantity} × ${item.name}`).join(", ")}</p>
              <p className="hint">
                {STATUS_LABEL[order.status]}, {DATE.format(new Date(order.placed_at))}
              </p>
            </div>
            <span className="price">{rupees(order.total_amount)}</span>
          </article>
        ) : (
          <OrderCard key={order.order_id} orderId={order.order_id} />
        ),
      )}
    </div>
  );
}
