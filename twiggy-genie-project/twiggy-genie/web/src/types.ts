export type Diet = "veg" | "jain" | "eggetarian" | "nonveg";

export interface Meta {
  cities: string[];
  diets: Diet[];
  allergens: string[];
  cuisines: string[];
  genie_ready: boolean;
  guest_access: boolean;
  high_value_threshold: number;
}

export interface Profile {
  email: string;
  name: string | null;
  city: string;
  diet: Diet;
  allergens: string[];
  default_budget: number | null;
  address: string | null;
  lat: number | null;
  lng: number | null;
}

export type ProfileInput = Omit<Profile, "email" | "name">;

export interface Dish {
  dish_id: string;
  name: string;
  price: number;
  veg_type: "veg" | "egg" | "nonveg";
  jain_friendly: boolean;
  spice_level: number;
  allergens: string[];
  rating: number;
  eta_minutes: number;
}

export interface Restaurant {
  restaurant_id: string;
  name: string;
  cuisine: string;
  rating: number;
  open_hours: string;
  is_open: boolean;
  distance_km: number;
}

export interface RestaurantMatch extends Restaurant {
  matching_dish_count: number;
  dishes: Dish[];
}

export interface SearchResult {
  message: string | null;
  total_restaurants: number;
  total_dishes: number;
  restaurants: RestaurantMatch[];
}

export interface Menu {
  message: string | null;
  restaurant: Restaurant;
  can_order: boolean;
  dishes: Dish[];
  hidden_dish_count: number;
}

export interface CartLine {
  dish_id: string;
  name: string;
  unit_price: number;
  quantity: number;
  line_total: number;
  veg_type: "veg" | "egg" | "nonveg";
  problem?: string | null;
}

export interface Cart {
  restaurant_name: string | null;
  items: CartLine[];
  total_amount: number;
  eta_minutes: number | null;
  excluded_allergens: string[];
  warnings: string[];
}

export interface Preview extends Cart {
  status: "ready" | "recheck_required" | "refused";
  delivery_address: string | null;
  confirmation_id: string | null;
  recheck_token: string | null;
}

export type OrderStatus =
  | "PLACED"
  | "ACCEPTED"
  | "PREPARING"
  | "OUT_FOR_DELIVERY"
  | "DELIVERED"
  | "CANCELLED";

export interface Order {
  order_id: string;
  status: OrderStatus;
  restaurant_name: string;
  items: { dish_id: string; name: string; unit_price: number; quantity: number }[];
  total_amount: number;
  delivery_address: string;
  eta_minutes: number;
  remaining_minutes: number;
  can_cancel: boolean;
  placed_at: string;
  timeline: { seq: number; status: OrderStatus; at: string }[];
}

export interface Usual {
  restaurant_name: string;
  items: { dish_id: string; name: string; unit_price: number; quantity: number }[];
  times_ordered: number;
  available: boolean;
  problem: string | null;
}

export interface Suggestions {
  label: string;
  dishes: Dish[];
}

export interface TokenInfo {
  id: string;
  label: string | null;
  created_at: string;
  expires_at: string;
}

export interface ToolCall {
  id: number;
  name: string;
  arguments: Record<string, unknown>;
  ok?: boolean;
  result?: Record<string, unknown>;
  ms?: number;
}

export interface ChatMessage {
  key: string;
  role: "user" | "assistant";
  content: string;
  toolCalls: ToolCall[];
  preview: Preview | null;
  orderId: string | null;
  awaitingYes: boolean;
  error: string | null;
  streaming: boolean;
}
