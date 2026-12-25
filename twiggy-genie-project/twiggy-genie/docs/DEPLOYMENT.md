# Deployment

The backend goes to Railway because it holds long-lived streams open. The database is Neon Postgres, and the frontend is on Vercel. Nothing here has been deployed yet. The Docker image was built and run locally against Postgres.

You need the project in a Git repository that Railway and Vercel can read.

## 1. Database on Neon

1. Create a project in the region closest to your backend.
2. Copy the **pooled** connection string. It looks like `postgresql://user:pass@ep-...-pooler.region.aws.neon.tech/neondb?sslmode=require`.

You don't need to create tables. The backend migrates and loads the dataset each time it starts, and repeating that is safe.

## 2. Backend on Railway

1. Create a project from the repository. Leave the root directory as the repository root; `railway.json` selects the `Dockerfile` and the `/health` check.
2. Add these variables:

| Variable | Value |
|---|---|
| `DATABASE_URL` | The Neon string |
| `GEMINI_API_KEY` | From Google AI Studio |
| `GEMINI_REQUESTS_PER_MINUTE` | Your key's limit. The default, 15, is the free tier |
| `GROQ_API_KEY` | Optional fallback |
| `CORS_ORIGINS` | Your Vercel URL, added in step 3 |
| `PUBLIC_BASE_URL` | This service's `https://` URL |
| `MCP_REQUEST_STATE_KEY` | Any long random string, such as the output of `openssl rand -hex 32` |

3. Under networking, generate a public domain, then set `PUBLIC_BASE_URL` to it.
4. Keep one replica, and turn off sleeping so the first request isn't slow.

Check it:

```bash
curl https://YOUR-BACKEND/health
curl -X POST https://YOUR-BACKEND/api/eval/token \
  -H 'Content-Type: application/json' \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":300}'
```

## 3. Frontend on Vercel

1. Import the repository and set the root directory to `web`. Vercel detects Vite.
2. Add `VITE_API_BASE_URL` with the backend URL and no trailing slash. It is read at build time, so redeploy after changing it.
3. Deploy, then set `CORS_ORIGINS` on Railway to the Vercel URL, also with no trailing slash.
4. To let preview deployments call the API, set `CORS_ORIGIN_REGEX` to a pattern for your own project, such as `https://twiggy-genie-[a-z0-9-]+\.vercel\.app`.

## 4. Check the live site

1. Connect MCP Inspector to `https://YOUR-BACKEND/mcp` with a token from step 2 and list the tools. You should see eight.
2. Sign up on the site, ask for a dish, ask "what's in my cart?", then say "yes". Tracking should update by itself.
3. Run the evals with your key and copy the numbers into the README:

```bash
source backend/.venv/bin/activate
python -m evals.run
```

## If something fails

| Symptom | Cause |
|---|---|
| `421` from `/mcp` | The hostname isn't known. Set `PUBLIC_BASE_URL`, or add the host to `MCP_ALLOWED_HOSTS`. |
| `401` from `/mcp` | The token is missing, revoked, or from another database. |
| Browser reports a CORS error | `CORS_ORIGINS` doesn't match the site's address exactly. |
| Chat says no model is set up | No model key is set on the backend, or it hasn't restarted since. |
| Chat can't reach the model | The key is wrong or out of quota. The backend log has the provider's status code. |
| Chat sometimes pauses for up to a minute | Every provider is at its limit per minute. Add a fallback key, or raise `GEMINI_REQUESTS_PER_MINUTE` if your plan allows more. |

## Other hosts

Any host that runs a Docker container, keeps streams open for five minutes, and provides `PORT` will work. On Render, use a Docker web service on a plan that doesn't sleep; its hostname is detected automatically. Vercel functions aren't a good fit for the backend because tracking holds connections open.

## After judging

Set `ENABLE_EVAL_TOKEN=false`. This also removes guest sign-in from the web app.
