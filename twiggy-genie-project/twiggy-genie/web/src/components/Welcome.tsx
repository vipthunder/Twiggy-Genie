import { useEffect, useState } from "react";
import { api } from "../api";
import { rupees } from "../format";
import type { Cart, Profile, Suggestions, Usual } from "../types";
import { DishRow } from "./DishRow";

interface Props {
  profile: Profile;
  genieReady: boolean;
  onAsk: (text: string) => void;
  editCart: (request: () => Promise<Cart>) => Promise<boolean>;
  refresh: number;
}

const PROMPTS = ["Something spicy under ₹300", "A light lunch", "Kuch meetha, 200 ke andar"];

export function Welcome({ profile, genieReady, onAsk, editCart, refresh }: Props) {
  const [usual, setUsual] = useState<Usual | null>(null);
  const [ideas, setIdeas] = useState<Suggestions | null>(null);

  useEffect(() => {
    api.usual().then(setUsual, () => {});
    api.suggestions().then(setIdeas, () => {});
  }, [refresh, profile]);

  return (
    <div className="welcome">
      <h1>{profile.name ? `What are you in the mood for, ${profile.name.split(" ")[0]}?` : "What are you in the mood for?"}</h1>
      {genieReady && (
        <div className="prompts">
          {PROMPTS.map((prompt) => (
            <button key={prompt} className="button quiet" onClick={() => onAsk(prompt)}>
              {prompt}
            </button>
          ))}
        </div>
      )}
      {usual && (
        <section className="usual">
          <div>
            <h2>Your usual</h2>
            <p>
              {usual.items.map((item) => `${item.quantity} × ${item.name}`).join(", ")} from{" "}
              {usual.restaurant_name}
            </p>
            <p className="hint">
              {usual.available
                ? `Ordered ${usual.times_ordered} ${usual.times_ordered === 1 ? "time" : "times"}, ${rupees(
                    usual.items.reduce((sum, i) => sum + i.unit_price * i.quantity, 0),
                  )}`
                : usual.problem}
            </p>
          </div>
          <button className="button" disabled={!usual.available} onClick={() => void editCart(api.addUsual)}>
            Add to cart
          </button>
        </section>
      )}
      {ideas && ideas.dishes.length > 0 && (
        <section>
          <h2>{ideas.label}</h2>
          <ul className="dishes">
            {ideas.dishes.map((dish) => (
              <DishRow key={dish.dish_id} dish={dish} quantity={0} editCart={editCart} />
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}
