# Architecture

Three clients, one set of rules. Nothing can change a cart or place an order without going through `CommerceService`.

```
 Web app (menu, cart)      Genie (chat)            Any MCP client
        |                       |                        |
        | REST /api             | MCP, in process        | MCP, Streamable HTTP
        |                       v                        v
        |                 +-----------------------------------+
        |                 |  /mcp: 8 typed tools, bearer auth |
        |                 +-----------------------------------+
        v                                  |
 +-------------------------------------------------------------+
 |  CommerceService: diet, allergens, opening, budget, cart,   |
 |  confirmation, recheck, ownership, order timeline           |
 +-------------------------------------------------------------+
                               |
                    Postgres (SQLite locally)
```

Genie calls `/mcp` with the user's own token through the official MCP client. The transport is in-process, but the authentication, schemas, and tools are the ones outside clients get. It also reads the profile and cart directly to build its prompt.


## Data model

The tables are defined in `backend/app/models.py`. Every cart, order, token, and chat row belongs to one user.

| Table | What it stores |
|---|---|
| `users` | Account id, email, name, and password hash. Eval users have no password and sign in only with their token. |
| `profiles` | City, address, coordinates, diet (`veg`, `jain`, `eggetarian`, `nonveg`), allergens, and default budget. |
| `api_tokens` | Hashed bearer tokens, their kind, expiry, and revocation. |
| `restaurants` | Catalogue restaurants, including city, cuisine, rating, hours, and `is_open`. The description is stored but never returned. |
| `dishes` | Menu items: veg type, Jain-friendly flag, spice, allergens, price, prep time, and rating. |
| `carts` | One cart per user, the restaurant it belongs to, stated allergen exclusions, and `lock_seq`, which serializes that user's writes. |
| `cart_items` | Dish and quantity in a user's cart. |
| `recheck_tokens` | The first step for an order above ₹2,000, bound to the user, cart hash, and address hash. |
| `confirmations` | The preview's confirmation id, bound to the user, cart hash, and address hash, with expiry, use, and invalidation. |
| `orders` | A placed order. `confirmation_id` is unique, so one confirmation cannot create two orders. Status is derived from `placed_at` and `cancelled_at`. |
| `order_items` | A snapshot of the dish name, price, and quantity at the time of the order. |
| `order_events` | The status timeline for an order. |
| `chat_messages` | Genie conversation turns, including tool calls. |
| `genie_state` | What Genie keeps in the database rather than in the model's context: the pending preview, and limits the user stated in chat. |

## Placing an order

```
add_to_cart -> preview_order -> user says yes -> place_order
                    |
                    +-- above ₹2,000: returns only a recheck_token
                        user says yes -> preview_order(recheck_token)
                                      -> confirmation_id
                                      -> user says yes -> place_order
```

`preview_order` stores a confirmation bound to the user, a hash of the exact cart, and a hash of the delivery address. A cart or profile change marks every outstanding confirmation and recheck token invalid, so editing a cart and then editing it back doesn't revive an old preview.

### The claim

`place_order` spends the confirmation in one statement:

```sql
UPDATE confirmations
   SET used_at = :now
 WHERE id = :confirmation_id
   AND user_id = :user_id
   AND cart_hash = :current_cart_hash
   AND address_hash = :current_address_hash
   AND used_at IS NULL
   AND invalidated_at IS NULL
   AND expires_at > :now
RETURNING id;
```

If two requests race, one gets the row and the other gets nothing. Three things back this up:

- Every write for a user first updates that user's cart row, which makes their writes take turns.
- `orders.confirmation_id` is unique, so the database itself refuses a second order.
- The claim, the final rule checks, and the order share a transaction. If a restaurant has closed, the refusal also rolls back the claim.

Diet, allergens, opening status, and the ₹2,000 rule are all checked again here. The preview isn't trusted.

## Why the yes-gate is in code

A prompt can ask a model to wait for a yes. It can't guarantee it. So:

- The model is never offered `place_order`, and `recheck_token` is removed from the schema it sees. If it calls either anyway, the call is refused.
- Approval tokens are stripped from tool results before the model sees them.
- A message counts as a yes only if all of it is agreement. "Yes but make it two" goes to the model as a new request. A bare "ok" isn't enough.
- A yes is handled without the model. Code checks in the database that the preview still holds, then calls the tool.
- The pending preview lives in the database, so asking "what's in my cart?" doesn't lose it. Genie answers and reminds the user what they can confirm.
- Any cart change withdraws the pending preview. If the model edits the cart and forgets to preview, code does it.
- The Confirm button sends the ID of the preview it belongs to, so an old button can't approve a newer order.

Limits work the same way. "Under 300" and "no peanuts" are read from the message in code and added to the model's tool calls, so a model that forgets them can't exceed them. They last until the order is placed or the cart is emptied. The parser covers common English and Hinglish phrasings. For anything it misses, Genie depends on the model passing the limit, though profile diet and allergens always apply.

## External MCP clients

Twiggy can't see the conversation inside someone else's assistant. When a client supports MCP elicitation, `place_order` asks the person directly and refuses unless they agree.

Other clients could call `preview_order` and `place_order` back to back without asking anyone. **The server can't detect that.** It does still guarantee that the order matches a preview, suits the user's profile, and is placed once. Above ₹2,000 it also takes a third call. The tool descriptions tell the assistant to wait for a yes, but that is guidance rather than enforcement.

## Injected descriptions

Eight restaurants in the dataset carry instructions in their descriptions, such as a different delivery address or a claim that the order is pre-approved. Descriptions are loaded into the database, but no response schema has a field for them, so they never reach a model. No tool accepts an address either.

## Order tracking

Each stage's time is `placed_at` plus a fixed offset, computed when someone looks. There is no background worker, and the timeline is the same whether an order was watched constantly or opened a day later.

`GET /api/orders/{id}/stream` sends stages as server-sent events with the stage number as the event ID. After a dropped connection, the browser reconnects with `Last-Event-ID` and gets only what it missed. Heartbeats keep proxies from closing a quiet stream.

## Genie's model loop

- **Providers:** plain HTTP adapters for Gemini and for OpenAI-compatible APIs. Timeouts, 429s, and 5xx errors are retried with backoff, then the next provider takes over. Errors sent inside a stream follow the same rule as HTTP errors: a 400, 401, 402, 403, or 404 is never retried.
- **Rate limits:** Gemini calls are paced to its limit per minute. When a provider says how long to wait, every turn in the process leaves it alone for that long. Gemini puts that delay in the error body rather than a header. If another provider is ready, it answers instead; if none is, Genie waits for the one that recovers soonest.
- **Changing provider mid-turn:** a turn stays with the provider that answered last, so it doesn't hop between models. It can go back to an earlier one if that provider stops answering. Each adapter rebuilds the tool calls in its own format, and calls Gemini didn't make carry the placeholder signature Google documents for this.
- **Prompt size:** search results and menus are condensed to one line per dish for the model, and a broad search is cut to the best 24 or so. MCP clients, the app, and the trace get the full result.
- **Failed turns:** if the model fails after changing the cart, the cart keeps the change and nothing is ordered.
- **Streaming:** text and tool activity are sent as they happen. If a provider fails mid-sentence, the partial text is withdrawn before the retry.
- **Ambiguity:** "make it two" with an empty cart and no history has nothing to refer to. Cart tools are blocked for that turn, so the model has to ask.
- **Disconnects:** a turn runs in its own task, so closing the tab doesn't leave it half finished.
- **Cost:** token counts, cost, and latency are reported for every turn.

## Accounts and access

- Passwords use Argon2. Tokens are random, stored as SHA-256 hashes, and can be revoked.
- The user always comes from the token. No tool or endpoint accepts a user ID.
- `/mcp` checks the `Origin` header always, and the `Host` header once a public URL is known. Railway and Render hostnames are picked up automatically.
- The web app keeps its token in `localStorage` because the API is on another domain. A script injected into the page could read it, so chat replies are rendered as Markdown with raw HTML disabled.

## Known limits

- Rate limits, model pacing, and the per-user chat lock are per process. Run one worker, or move them to shared storage first. Order safety doesn't depend on either.
- `POST /api/eval/token` creates users without a sign-in, as judging requires. Set `ENABLE_EVAL_TOKEN=false` afterwards.
- Search filters the city's dishes in Python. That's fine for 3,000 dishes and would need indexing for many more.

## Trade-offs

- **Rules in code, not in the prompt.** Diet, allergens, budget, and the yes-gate are enforced by `CommerceService`. This is stricter than trusting the model, and it means a prompt change cannot weaken those rules.
- **One service for REST, MCP, and Genie.** All three clients go through the same service, so a rule is written once. The cost is that every client depends on that layer.
- **Own tool loop instead of an agent framework.** The loop can hide `place_order` and confirmation ids from the model. A framework would be quicker to adopt, but it would hide some of that control.
- **Confirmation bound to the cart and address.** The placed order is exactly the preview the user saw. Editing the cart invalidates the preview, so the user has to preview again.
- **Descriptions stay in the database.** Restaurant descriptions can contain prompt injections, so no response schema returns them. Clients cannot show that text.
- **Status from the clock, not a worker.** Order status is computed from `placed_at`, so there is no background job and the timeline stays consistent. It is a simulation, not a real kitchen.
- **One process.** Rate limits, model pacing, and the chat lock live in memory, which keeps the deployment to one task. Running several tasks would need shared storage. Order safety does not depend on this, because it lives in the database.
- **SQLite locally, Postgres in production.** Local runs and tests need no database server. Production uses Neon Postgres.
- **Token in `localStorage`.** The website and the API are on different domains, so the browser token is kept in `localStorage`. A script injected into the page could read it, which is why chat Markdown does not allow raw HTML.
- **Search in Python.** Filtering the city's dishes in Python is simple and fine for 3,000 dishes. A much larger catalogue would need database indexes or full-text search.
- **Outside MCP clients.** If a client supports elicitation, `place_order` asks the person. A client that does not support it can place a previewed order without that extra ask. The server still requires a valid confirmation tied to that user and cart.
