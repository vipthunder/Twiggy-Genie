import { Flame } from "lucide-react";
import { useState } from "react";
import { api } from "../api";
import { rupees, words } from "../format";
import type { Cart, Dish } from "../types";
import { DietMark } from "./DietMark";

interface Props {
  dish: Dish;
  quantity: number;
  canOrder?: boolean;
  editCart: (request: () => Promise<Cart>) => Promise<boolean>;
}

export function DishRow({ dish, quantity, canOrder = true, editCart }: Props) {
  const [busy, setBusy] = useState(false);
  const add = async () => {
    setBusy(true);
    await editCart(() => api.setQuantity(dish.dish_id, quantity + 1));
    setBusy(false);
  };
  return (
    <li className="dish">
      <DietMark type={dish.veg_type} />
      <div>
        <h3>{dish.name}</h3>
        <p>
          {dish.spice_level > 0 && (
            <span className="spice" role="img" aria-label={`Spice ${dish.spice_level} of 5`}>
              {Array.from({ length: dish.spice_level }, (_, i) => (
                <Flame key={i} size={13} />
              ))}
            </span>
          )}
          <span>{dish.rating} rated</span>
          <span>{dish.eta_minutes} min</span>
          {dish.allergens.length > 0 && <span>Has {dish.allergens.map(words).join(", ")}</span>}
        </p>
      </div>
      <span className="price">{rupees(dish.price)}</span>
      <button className="button small" disabled={busy || !canOrder} onClick={() => void add()} aria-label={`Add ${dish.name}`}>
        {quantity ? `Add (${quantity})` : "Add"}
      </button>
    </li>
  );
}
