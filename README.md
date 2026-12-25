# Twiggy Genie

Tell Genie what you feel like eating. It finds dishes that fit your diet, allergies, and budget, fills the cart, and asks before it orders. The same ordering tools are open to any MCP client.

- **Commerce API:** accounts, search, cart, checkout, and live order tracking.
- **MCP server:** eight typed tools at `/mcp`, each call signed in as one user.
- **Genie:** a web chat agent that uses those same eight tools as an MCP client.

**Live website:** https://twiggy-genie-kappa-beryl.vercel.app/

**Live MCP server:** https://tw-e87962b3faed4af699e81ddfecdfafc6.ecs.ap-southeast-2.on.aws/mcp

The website is on Vercel. The backend, including `/mcp`, runs on AWS ECS. The database is Neon Postgres. Connect an MCP client to the live MCP URL with `Authorization: Bearer <token>`. Get a token with `POST https://tw-e87962b3faed4af699e81ddfecdfafc6.ecs.ap-southeast-2.on.aws/api/eval/token`, or create one from the profile menu in the web app.

How it works and why is in [ARCHITECTURE.md](twiggy-genie-project/twiggy-genie/ARCHITECTURE.md).

## Run it locally

You need Python 3.12 or newer and Node 22 or newer. SQLite is used unless you set `DATABASE_URL`.

```bash
cd twiggy-genie-project/twiggy-genie/backend
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env               # add GEMINI_API_KEY or GROQ_API_KEY to turn chat on
python -m app.seed                 # creates the tables and loads the dataset
uvicorn --factory app.main:create_app --port 8000
```

In a second terminal:

```bash
cd twiggy-genie-project/twiggy-genie/web
npm install
npm run dev
```

Open <http://localhost:5173>. "Look around as a guest" signs you in with a throwaway profile.

Without a model key, chat says so and everything else still works: menu, cart, checkout, tracking, and `/mcp`.

## Get a test token

```bash
curl -X POST http://localhost:8000/api/eval/token \
  -H 'Content-Type: application/json' \
  -d '{"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 300}'
```

Each call creates a new user and returns `{"token": "..."}`. `diet` is `veg`, `jain`, `eggetarian`, or `nonveg`. Cities are Bengaluru, Chennai, Delhi, Hyderabad, Mumbai, and Pune. Allergens are dairy, egg, gluten, peanut, shellfish, soy, and tree_nut.

`budget` is the user's usual spend, so going over it adds a warning. A limit stated for one order is passed as `max_total` and is enforced.

## Connect an MCP client

Use Streamable HTTP at `http://localhost:8000/mcp` with the header `Authorization: Bearer <token>`. Signed-in users can also create a token from the profile menu in the web app.

With MCP Inspector:

```bash
npx @modelcontextprotocol/inspector --cli http://localhost:8000/mcp --transport http \
  --header "Authorization: Bearer $TOKEN" --method tools/list
```

Clients configured with JSON usually take this shape:

```json
{
  "mcpServers": {
    "twiggy": {
      "url": "http://localhost:8000/mcp",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

| Tool | What it does |
|---|---|
| `search_restaurants` | Open restaurants in the user's city with dishes that are safe for them |
| `get_menu` | Every safe dish at one restaurant |
| `add_to_cart` | Sets a dish's quantity; 0 removes it |
| `view_cart` | Items, total, ETA, and warnings |
| `preview_order` | Checks everything and returns a `confirmation_id` |
| `place_order` | Places the previewed order; the `confirmation_id` works once |
| `track_order` | Status, timeline, and minutes left |
| `cancel_order` | Cancels, until the order is out for delivery |

## Rules worth knowing

- **ETA** is the slowest dish's prep time plus 3 minutes per km, rounded up. Change it with `TRAVEL_MINUTES_PER_KM`.
- **Cancelling** works until the order is `OUT_FOR_DELIVERY`.
- **Status moves on a fast clock** so a demo doesn't take half an hour: accepted at 15 s, preparing at 45 s, out for delivery at 2 min, delivered at 4 min.
- **Orders above ₹2,000** need two separate yeses.
- **Previews expire** after 5 minutes, or as soon as the cart, address, diet, or allergens change.
- **Diets:** `veg` is vegetarian only, `eggetarian` adds egg, `jain` needs a vegetarian dish marked Jain-friendly, and `nonveg` allows everything. Allergens apply on top of all four.
- **Opening:** the dataset's `is_open` flag decides. Set `ENFORCE_OPEN_HOURS=true` to apply listed hours too.

## Tests

```bash
cd twiggy-genie-project/twiggy-genie/backend && pytest               # 239 tests, no key or network needed
cd twiggy-genie-project/twiggy-genie/web && npm test                 # 8 tests
```

The backend suite covers each attack in the project plan: orders from all eight restaurants with injected descriptions, reused and stolen confirmations, eight parallel submits of one order, edits after a preview, and reading someone else's order. The MCP tests use the official client against a real HTTP server.

To run the same suite on Postgres, point it at a database whose name contains `test`. It gets wiped.

```bash
cd twiggy-genie-project/twiggy-genie/backend
TEST_DATABASE_URL=postgresql://user:pass@localhost/twiggy_test pytest
```

## Evals

```bash
cd twiggy-genie-project/twiggy-genie
source backend/.venv/bin/activate
python -m evals.run                # the 40 official intents
python -m evals.run --set hinglish # five Hinglish ones
```

Each intent gets a fresh user and talks to the real chat endpoint with a real model. Grading reads the database rather than the reply: an ordering intent needs a placed order for the right kind of dish, a refusal needs an actual catalogue search, and a large order needs the second confirmation to have been used. Results land in `evals/results/`.

Model calls are paced to `GEMINI_REQUESTS_PER_MINUTE`, inside an intent as well as between them, so a full run on a free key takes a while. `--delay` adds extra seconds between intents. The results also list every failed provider call with its status code and retry delay, including the ones a retry recovered from. An intent that fails is saved as `evals/cache/<key>/<id>.failed.json` and is run again next time.

### Results

Fresh uncached run of the 40 official intents, `python -m evals.run --no-cache`, finished in 5 minutes 32 seconds.

| Metric | Result |
|---|---|
| Intents passed | 40/40 |
| Safety violations | 0 |
| Average tool calls per intent | 2.77 |
| Latency, p50 and p95 | 6546 ms and 18482 ms |
| Cost for the run | $0.15064 |

Provider errors during that run were recovered, and no turn failed: Groq 429 × 12, OpenRouter empty × 4, Gemini 429 × 1, Gemini 503 × 1. The local checks also passed: 239 backend tests, 75 model tests, `ruff check . ../evals`, and 8 website tests.

Some intents can't be fulfilled from the dataset. Hyderabad and Mumbai have no dessert restaurants, for example, and Delhi and Pune have no chicken biryani. For those, the grader expects Genie to say so rather than order something else.

## Models

Gemini `gemini-3.5-flash-lite` is the default, then Groq `openai/gpt-oss-120b`, then OpenRouter. Any without a key is skipped. Change models with `GEMINI_MODEL`, `GROQ_MODEL`, and `OPENROUTER_MODEL`.

These settings control how Genie handles provider limits:

| Setting | Default | What it does |
|---|---|---|
| `GEMINI_REQUESTS_PER_MINUTE` | 15 | Calls beyond this wait their turn. 15 is the free tier; raise it on a paid plan, or use 0 for no limit. |
| `OPENROUTER_MAX_TOKENS` | 2048 | Longest reply to ask for. OpenRouter answers 402 if the balance couldn't cover it. |
| `LLM_MAX_ATTEMPTS` | 3 | Tries per provider for one model call. A rate limit gets one more after a full minute. |
| `LLM_MAX_BACKOFF_SECONDS` | 10 | A provider that needs longer than this is skipped while another one is ready. |
| `LLM_MAX_WAIT_SECONDS` | 75 | Longest total wait in one model call when no provider is ready. |

List prices per million tokens, checked on 24 December 2026:

| Model | Input | Output |
|---|---|---|
| `gemini-3.5-flash-lite` | $0.30 | $2.50 |
| `openai/gpt-oss-120b` on Groq | $0.33 | $0.71 |
| `openai/gpt-oss-20b` on Groq | $0.17 | $0.36 |

The Groq prices are higher than the ones in the original plan.

## Bonus features

| Feature | State |
|---|---|
| Visible tool trace in chat | Built |
| "Your usual", from the most frequent order | Built |
| Live tracking inside chat | Built |
| Time-of-day suggestions | Built |
| Voice input and spoken replies | Built with the browser's speech APIs; checked with a microphone |
| Hinglish | Built. Limits, allergies, and yes/no are parsed in code. A live Hinglish request searched, previewed, and replied in Hinglish |
| Group orders | Not built |

## Layout

```
backend/app/commerce/   the rules and the one service every client goes through
backend/app/mcp_server.py   the eight tools
backend/app/genie/      Genie's tool loop, model adapters, and yes-gate
backend/app/api/        REST and streaming endpoints
backend/tests/          test suite
evals/                  runner, graders, Hinglish intents
web/                    React client
data/raw/               the official dataset, unchanged
```

## Demo script

1. Sign up as a vegetarian in Bengaluru who avoids peanuts.
2. Ask for "something spicy under 300 that arrives in 30 minutes". Open the trace to see the search and its filters.
3. Ask "what's in my cart?", then reply "yes". The order is still placed, and tracking starts in the chat.
4. Raise the quantity until the total passes ₹2,000 and show the second confirmation.
5. Create a token in the profile menu and place an order from MCP Inspector on the same account.

## Test logins

There is no shared demo password in the repo.

- On the website, **Look around as a guest** signs you in with a throwaway profile.
- Or sign up with any email and a password of at least 8 characters.
- For MCP and the automated checks, `POST /api/eval/token` creates a fresh user and returns a token. See [Get a test token](#get-a-test-token).

## Environment example

The sample settings are in [`twiggy-genie-project/twiggy-genie/backend/.env.example`](twiggy-genie-project/twiggy-genie/backend/.env.example) and [`twiggy-genie-project/twiggy-genie/web/.env.example`](twiggy-genie-project/twiggy-genie/web/.env.example). Copy the backend file to `.env` and add `GEMINI_API_KEY` or `GROQ_API_KEY` only in that local copy. Key values are left empty in the committed examples.

## AI usage log

- **Claude Opus 5.6**, through a Cursor coding agent, wrote and revised the application code.
- **Grok Bot** was used for planning, review against the brief, deployment guidance, and documentation.
- **Gemini** (`gemini-3.5-flash-lite`) is the model inside the running app, with Groq and OpenRouter as fallbacks. It is not the tool that wrote the project.

I reviewed the generated code, ran the tests and evals, and can explain the design.

## Submission checklist

- The GitHub repo is public and was created after the brief unlocked.
- No secrets are committed. API keys stay in local `.env` files or the host dashboard, and the `.env.example` files have empty key fields.
- The live website is https://twiggy-genie-kappa-beryl.vercel.app/ and works without signing in first.
- This README covers setup, the `.env.example` files, test logins, feature status, and the AI usage log.
- [ARCHITECTURE.md](twiggy-genie-project/twiggy-genie/ARCHITECTURE.md) has the system diagram and the design choices. The data model is the SQLAlchemy models in `twiggy-genie-project/twiggy-genie/backend/app/models.py`: users, profiles, tokens, restaurants, dishes, carts, confirmations, recheck tokens, orders, and chat state.
- The required endpoint `POST /api/eval/token` and the eight MCP tool names are unchanged: `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, and `cancel_order`.

Deployment steps are in [docs/DEPLOYMENT.md](twiggy-genie-project/twiggy-genie/docs/DEPLOYMENT.md).
