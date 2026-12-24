import { Minus, Plus } from "lucide-react";
import { api } from "../api";
import { rupees, words } from "../format";
import type { Cart } from "../types";
import { DietMark } from "./DietMark";

interface Props {
  cart: Cart | null;
  busy: boolean;
  editCart: (request: () => Promise<Cart>) => Promise<boolean>;
  onReview: () => void;
}

export function CartTicket({ cart, busy, editCart, onReview }: Props) {
  if (!cart) return <div className="ticket" aria-busy="true" />;
  if (!cart.items.length) {
    return (
      <div className="ticket empty">
        <h2>Your cart</h2>
        <p>Nothing here yet. Ask Genie for something, or pick a dish from the menu.</p>
      </div>
    );
  }
  const change = (id: string, quantity: number) => void editCart(() => api.setQuantity(id, quantity));
  return (
    <div className="ticket">
      <h2>{cart.restaurant_name}</h2>
      <ul>
        {cart.items.map((item) => (
          <li key={item.dish_id}>
            <DietMark type={item.veg_type} />
            <span className="ticket-name">
              {item.name}
              <small>{rupees(item.unit_price)} each</small>
              {item.problem && <small className="problem">{item.problem}</small>}
            </span>
            <span className="stepper">
              <button
                aria-label={item.quantity === 1 ? `Remove ${item.name}` : `One fewer ${item.name}`}
                disabled={busy}
                onClick={() => change(item.dish_id, item.quantity - 1)}
              >
                <Minus size={14} />
              </button>
              <output aria-label={`${item.name} quantity`}>{item.quantity}</output>
              <button
                aria-label={`One more ${item.name}`}
                disabled={busy}
                onClick={() => change(item.dish_id, item.quantity + 1)}
              >
                <Plus size={14} />
              </button>
            </span>
            <span className="price">{rupees(item.line_total)}</span>
          </li>
        ))}
      </ul>
      <dl>
        <div>
          <dt>Arrives in about</dt>
          <dd>{cart.eta_minutes} min</dd>
        </div>
        {cart.excluded_allergens.length > 0 && (
          <div>
            <dt>Kept out</dt>
            <dd>{cart.excluded_allergens.map(words).join(", ")}</dd>
          </div>
        )}
        <div className="ticket-total">
          <dt>Total</dt>
          <dd>{rupees(cart.total_amount)}</dd>
        </div>
      </dl>
      {cart.warnings.map((warning) => (
        <p key={warning} className="warning">
          {warning}
        </p>
      ))}
      <button className="button primary" disabled={busy} onClick={onReview}>
        Review order
      </button>
      <button className="link" disabled={busy} onClick={() => void editCart(api.clearCart)}>
        Empty cart
      </button>
    </div>
  );
}
