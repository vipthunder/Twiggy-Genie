import type { Diet, OrderStatus, ToolCall } from "./types";

export const rupees = (amount: number) => `₹${amount.toLocaleString("en-IN")}`;

export const words = (value: string) => value.replaceAll("_", " ");

export const capitalize = (value: string) => value.charAt(0).toUpperCase() + value.slice(1);

export const DIET_LABEL: Record<Diet, string> = {
  veg: "Vegetarian",
  jain: "Jain",
  eggetarian: "Eggetarian",
  nonveg: "Everything",
};

export const STATUS_LABEL: Record<OrderStatus, string> = {
  PLACED: "Order placed",
  ACCEPTED: "Accepted by the kitchen",
  PREPARING: "Being prepared",
  OUT_FOR_DELIVERY: "Out for delivery",
  DELIVERED: "Delivered",
  CANCELLED: "Cancelled",
};

export const messageOf = (error: unknown) =>
  error instanceof Error ? error.message : "Something went wrong. Please try again.";

const plural = (count: number, noun: string) => `${count} ${noun}${count === 1 ? "" : "s"}`;

interface LooseResult {
  message?: string;
  total_dishes?: number;
  total_restaurants?: number;
  restaurant?: { name?: string };
  dishes?: unknown[];
  items?: { dish_id?: string; name: string; quantity: number }[];
  total_amount?: number;
  status?: string;
  order_id?: string;
}

/** One plain-language line per tool call: what Genie did, and what came back. */
export function describeTool(call: ToolCall): { action: string; outcome: string } {
  const args = call.arguments;
  const result = (call.result ?? {}) as LooseResult;
  const refused = call.ok === false ? (result.message ?? "Refused") : null;
  const running = call.ok === undefined;
  const outcome = (text: string) => (running ? "" : (refused ?? text));

  switch (call.name) {
    case "search_restaurants": {
      const filters = [
        args.cuisine,
        args.veg ? "veg only" : null,
        args.max_price ? `under ${rupees(Number(args.max_price))}` : null,
        args.min_spice ? `spice ${args.min_spice} or more` : null,
        args.max_spice !== undefined && args.max_spice !== null ? `spice up to ${args.max_spice}` : null,
        args.max_eta_minutes ? `within ${args.max_eta_minutes} min` : null,
        Array.isArray(args.exclude_allergens) && args.exclude_allergens.length
          ? `no ${args.exclude_allergens.map(String).map(words).join(", ")}`
          : null,
      ].filter(Boolean);
      const subject = args.query ? `Searched for “${args.query}”` : "Searched restaurants";
      return {
        action: filters.length ? `${subject}: ${filters.join(", ")}` : subject,
        outcome: outcome(
          result.total_dishes
            ? `${plural(result.total_dishes, "dish").replace("dishs", "dishes")} at ${plural(result.total_restaurants ?? 0, "restaurant")}`
            : (result.message ?? "Nothing matched"),
        ),
      };
    }
    case "get_menu":
      return {
        action: `Read the menu${result.restaurant?.name ? ` at ${result.restaurant.name}` : ""}`,
        outcome: outcome(`${result.dishes?.length ?? 0} safe dishes`),
      };
    case "add_to_cart": {
      const quantity = Number(args.quantity ?? 1);
      const name = result.items?.find((item) => item.dish_id === args.dish_id)?.name ?? args.dish_id;
      return {
        action: quantity === 0 ? "Removed a dish from the cart" : `Put ${quantity} × ${name} in the cart`,
        outcome: outcome(
          result.items?.length
            ? `${result.items.map((i) => `${i.quantity} × ${i.name}`).join(", ")}, ${rupees(result.total_amount ?? 0)}`
            : "Cart is empty",
        ),
      };
    }
    case "view_cart":
      return {
        action: "Checked the cart",
        outcome: outcome(
          result.items?.length
            ? `${plural(result.items.length, "item")}, ${rupees(result.total_amount ?? 0)}`
            : "Cart is empty",
        ),
      };
    case "preview_order":
      return {
        action: args.recheck_token ? "Ran the final check on a large order" : "Previewed the order",
        outcome: outcome(
          result.status === "recheck_required"
            ? `${rupees(result.total_amount ?? 0)} needs a second yes`
            : `${rupees(result.total_amount ?? 0)}, waiting for your yes`,
        ),
      };
    case "place_order":
      return { action: "Placed the order you approved", outcome: outcome(result.order_id ?? "") };
    case "track_order":
      return {
        action: "Checked the order",
        outcome: outcome(result.status ? words(result.status).toLowerCase() : ""),
      };
    case "cancel_order":
      return { action: "Cancelled the order", outcome: outcome(result.order_id ?? "") };
    default:
      return { action: words(call.name), outcome: outcome("Done") };
  }
}
