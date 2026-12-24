import { ArrowLeft, Search } from "lucide-react";
import { useEffect, useState } from "react";
import { api, type SearchFilters } from "../api";
import { messageOf } from "../format";
import type { Cart, Menu, Meta, SearchResult } from "../types";
import { DishRow } from "./DishRow";

interface Props {
  meta: Meta;
  cart: Cart | null;
  editCart: (request: () => Promise<Cart>) => Promise<boolean>;
}

export function Browse({ meta, cart, editCart }: Props) {
  const [filters, setFilters] = useState<SearchFilters>({ query: "", cuisine: "", maxPrice: "", minSpice: "" });
  const [result, setResult] = useState<SearchResult | null>(null);
  const [menu, setMenu] = useState<Menu | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const set = (changes: Partial<SearchFilters>) => setFilters((old) => ({ ...old, ...changes }));

  useEffect(() => {
    let current = true;
    const timer = setTimeout(() => {
      api.search(filters).then(
        (next) => {
          if (!current) return;
          setResult(next);
          setProblem(null);
        },
        (error) => current && setProblem(messageOf(error)),
      );
    }, 250);
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [filters]);

  const quantityOf = (id: string) => cart?.items.find((item) => item.dish_id === id)?.quantity ?? 0;

  if (menu) {
    return (
      <div className="pane browse">
        <button className="link back" onClick={() => setMenu(null)}>
          <ArrowLeft size={16} aria-hidden /> All restaurants
        </button>
        <h1>{menu.restaurant.name}</h1>
        <p className="hint">
          {menu.restaurant.cuisine}, {menu.restaurant.rating} rated, {menu.restaurant.distance_km} km away.
          {menu.hidden_dish_count > 0 && ` ${menu.hidden_dish_count} dishes that don’t fit your profile are hidden.`}
        </p>
        {!menu.can_order && <p className="warning">{menu.message}</p>}
        <ul className="dishes">
          {menu.dishes.map((dish) => (
            <DishRow
              key={dish.dish_id}
              dish={dish}
              quantity={quantityOf(dish.dish_id)}
              canOrder={menu.can_order}
              editCart={editCart}
            />
          ))}
        </ul>
      </div>
    );
  }

  return (
    <div className="pane browse">
      <form className="filters" role="search" onSubmit={(event) => event.preventDefault()}>
        <label className="search-box">
          <Search size={18} aria-hidden />
          <input
            type="search"
            aria-label="Search dishes and restaurants"
            placeholder="Dish or restaurant"
            value={filters.query}
            onChange={(event) => set({ query: event.target.value })}
          />
        </label>
        <select aria-label="Cuisine" value={filters.cuisine} onChange={(e) => set({ cuisine: e.target.value })}>
          <option value="">Cuisine</option>
          {meta.cuisines.map((cuisine) => (
            <option key={cuisine}>{cuisine}</option>
          ))}
        </select>
        <select aria-label="Price" value={filters.maxPrice} onChange={(e) => set({ maxPrice: e.target.value })}>
          <option value="">Price</option>
          {[150, 200, 300, 500].map((price) => (
            <option key={price} value={price}>
              Under ₹{price}
            </option>
          ))}
        </select>
        <select aria-label="Spice" value={filters.minSpice} onChange={(e) => set({ minSpice: e.target.value })}>
          <option value="">Spice</option>
          <option value="2">Some heat</option>
          <option value="4">Very spicy</option>
        </select>
      </form>
      {problem && (
        <p className="problem" role="alert">
          {problem}
        </p>
      )}
      {result && !result.restaurants.length && (
        <p className="empty-note">Nothing here fits both your filters and your profile. Try loosening a filter.</p>
      )}
      {result?.restaurants.map((restaurant) => (
        <section key={restaurant.restaurant_id} className="restaurant">
          <header>
            <div>
              <h2>{restaurant.name}</h2>
              <p className="hint">
                {restaurant.cuisine}, {restaurant.rating} rated, {restaurant.distance_km} km away
              </p>
            </div>
            <button
              className="link"
              onClick={() =>
                api.menu(restaurant.restaurant_id).then(setMenu, (error) => setProblem(messageOf(error)))
              }
            >
              Full menu
            </button>
          </header>
          <ul className="dishes">
            {restaurant.dishes.slice(0, 3).map((dish) => (
              <DishRow key={dish.dish_id} dish={dish} quantity={quantityOf(dish.dish_id)} editCart={editCart} />
            ))}
          </ul>
        </section>
      ))}
    </div>
  );
}
