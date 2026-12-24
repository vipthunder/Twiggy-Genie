import type {
  Cart,
  Menu,
  Meta,
  Order,
  Profile,
  ProfileInput,
  SearchResult,
  Suggestions,
  TokenInfo,
  Usual,
} from "./types";

const BASE = (import.meta.env.VITE_API_BASE_URL ?? "").replace(/\/+$/, "");
const TOKEN_KEY = "twiggy.token";

export const mcpUrl = `${BASE || window.location.origin.replace(":5173", ":8000")}/mcp`;

let token = localStorage.getItem(TOKEN_KEY);
let onSignedOut = () => {};

export const session = {
  exists: () => token !== null,
  set(value: string | null) {
    token = value;
    if (value) localStorage.setItem(TOKEN_KEY, value);
    else localStorage.removeItem(TOKEN_KEY);
  },
  onExpired(callback: () => void) {
    onSignedOut = callback;
  },
};

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

function describe(body: unknown, status: number): string {
  const { detail, message } = (body ?? {}) as { detail?: unknown; message?: unknown };
  if (typeof message === "string") return message;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const first = detail[0] as { msg?: string; loc?: unknown[] } | undefined;
    const field = first?.loc?.at(-1);
    const text = first?.msg?.replace(/^Value error, /, "") ?? "Check the form and try again.";
    return typeof field === "string" && field !== "body" ? `${field}: ${text}` : text;
  }
  return status >= 500 ? "Twiggy had a problem. Please try again." : `Request failed (${status}).`;
}

async function send(path: string, init: RequestInit = {}): Promise<Response> {
  const headers = new Headers(init.headers);
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (init.body) headers.set("Content-Type", "application/json");
  let response: Response;
  try {
    response = await fetch(BASE + path, { ...init, headers });
  } catch (cause) {
    if (init.signal?.aborted) throw cause;
    throw new ApiError("Can't reach Twiggy. Check your connection and try again.", 0);
  }
  if (response.ok) return response;
  if (response.status === 401 && token) {
    session.set(null);
    onSignedOut();
  }
  throw new ApiError(describe(await response.json().catch(() => null), response.status), response.status);
}

async function json<T>(method: string, path: string, body?: unknown): Promise<T> {
  const response = await send(path, {
    method,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return (response.status === 204 ? undefined : await response.json()) as T;
}

export interface SearchFilters {
  query: string;
  cuisine: string;
  maxPrice: string;
  minSpice: string;
}

export const api = {
  meta: () => json<Meta>("GET", "/api/meta"),
  signup: (body: ProfileInput & { email: string; password: string; name: string | null }) =>
    json<{ token: string; profile: Profile }>("POST", "/api/auth/signup", body),
  login: (email: string, password: string) =>
    json<{ token: string; profile: Profile }>("POST", "/api/auth/login", { email, password }),
  guest: () =>
    json<{ token: string }>("POST", "/api/eval/token", {
      diet: "veg",
      allergens: ["peanut"],
      city: "Bengaluru",
      budget: 500,
    }),
  logout: () => json<void>("POST", "/api/auth/logout"),
  profile: () => json<Profile>("GET", "/api/profile"),
  saveProfile: (profile: ProfileInput) => json<Profile>("PUT", "/api/profile", profile),
  search(filters: SearchFilters) {
    const params = new URLSearchParams({ limit: "20" });
    if (filters.query.trim()) params.set("query", filters.query.trim());
    if (filters.cuisine) params.set("cuisine", filters.cuisine);
    if (filters.maxPrice) params.set("max_price", filters.maxPrice);
    if (filters.minSpice) params.set("min_spice", filters.minSpice);
    return json<SearchResult>("GET", `/api/restaurants?${params}`);
  },
  menu: (id: string) => json<Menu>("GET", `/api/restaurants/${encodeURIComponent(id)}/menu`),
  suggestions: () => json<Suggestions>("GET", "/api/suggestions"),
  cart: () => json<Cart>("GET", "/api/cart"),
  setQuantity: (dish_id: string, quantity: number) =>
    json<Cart>("PUT", "/api/cart/items", { dish_id, quantity }),
  clearCart: () => json<Cart>("DELETE", "/api/cart"),
  usual: () => json<Usual | null>("GET", "/api/usual"),
  addUsual: () => json<Cart>("POST", "/api/cart/usual"),
  orders: () => json<Order[]>("GET", "/api/orders"),
  order: (id: string) => json<Order>("GET", `/api/orders/${id}`),
  cancel: (id: string) => json<Order>("POST", `/api/orders/${id}/cancel`),
  history: () =>
    json<
      {
        id: number;
        role: "user" | "assistant";
        content: string;
        tool_calls: import("./types").ToolCall[];
        preview: import("./types").Preview | null;
        order_id: string | null;
        awaiting_yes: boolean;
      }[]
    >("GET", "/api/chat/history"),
  clearHistory: () => json<void>("DELETE", "/api/chat/history"),
  tokens: () => json<TokenInfo[]>("GET", "/api/tokens"),
  createToken: (label: string) => json<{ token: string }>("POST", "/api/tokens", { label }),
  revokeToken: (id: string) => json<void>("DELETE", `/api/tokens/${id}`),
};

export interface ServerEvent {
  id: string;
  name: string;
  data: Record<string, unknown>;
}

/** Split a growing SSE buffer into complete events, returning what is left over. */
export function parseEvents(buffer: string): { events: ServerEvent[]; rest: string } {
  const blocks = buffer.replaceAll("\r\n", "\n").split("\n\n");
  const rest = blocks.pop() ?? "";
  const events: ServerEvent[] = [];
  for (const block of blocks) {
    let id = "";
    let name = "message";
    const data: string[] = [];
    for (const line of block.split("\n")) {
      if (line.startsWith("id:")) id = line.slice(3).trim();
      else if (line.startsWith("event:")) name = line.slice(6).trim();
      else if (line.startsWith("data:")) data.push(line.slice(5).trimStart());
    }
    if (data.length) events.push({ id, name, data: JSON.parse(data.join("\n")) });
  }
  return { events, rest };
}

/** EventSource can't send an Authorization header, so streams are read with fetch. */
export async function* stream(
  path: string,
  init: RequestInit = {},
): AsyncGenerator<ServerEvent, void, void> {
  const response = await send(path, init);
  if (!response.body) return;
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) return;
      const parsed = parseEvents(buffer + value);
      buffer = parsed.rest;
      yield* parsed.events;
    }
  } finally {
    await reader.cancel().catch(() => {});
  }
}

export const post = (body?: unknown): RequestInit => ({
  method: "POST",
  body: body === undefined ? undefined : JSON.stringify(body),
});
