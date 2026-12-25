# Deployment

The website is live on Vercel, the backend (including `/mcp`) runs on AWS ECS, and the database is Neon Postgres.

- **Live website:** https://twiggy-genie-kappa-beryl.vercel.app/
- **Live backend:** https://tw-e87962b3faed4af699e81ddfecdfafc6.ecs.ap-southeast-2.on.aws
- **Live MCP server:** https://tw-e87962b3faed4af699e81ddfecdfafc6.ecs.ap-southeast-2.on.aws/mcp

The backend is a Docker image built from the `Dockerfile` in `twiggy-genie-project/twiggy-genie`. That image is stored in Amazon ECR and run by ECS Express Mode in `ap-southeast-2`. The frontend is the Vite app in `twiggy-genie-project/twiggy-genie/web`.

## 1. Database on Neon

1. Create a project in the region closest to the backend.
2. Copy the **pooled** connection string. It looks like `postgresql://user:pass@ep-...-pooler.region.aws.neon.tech/neondb?sslmode=require`.

You don't need to create tables. The container runs `python -m app.seed` on start, which migrates and loads the dataset. Repeating that is safe.

## 2. Backend on AWS ECS

1. Build the image from `twiggy-genie-project/twiggy-genie`, the folder that contains the `Dockerfile`, `backend/`, and `data/`.
2. Push the image to Amazon ECR.
3. Create an ECS Express Mode service from that image, in `ap-southeast-2`.
4. Set these environment variables on the ECS service. A local `backend/.env` file is not used by AWS.

| Variable | Value |
|---|---|
| `DATABASE_URL` | The Neon pooled connection string |
| `GEMINI_API_KEY` | From Google AI Studio |
| `GEMINI_REQUESTS_PER_MINUTE` | Your key's limit. The default, 15, is the free tier |
| `GROQ_API_KEY` | Optional fallback |
| `OPENROUTER_API_KEY` | Optional fallback |
| `CORS_ORIGINS` | The Vercel site URL, with no trailing slash |
| `PUBLIC_BASE_URL` | This service's public `https://` URL |
| `MCP_ALLOWED_HOSTS` | Optional. Extra hostnames allowed to reach `/mcp` |
| `MCP_REQUEST_STATE_KEY` | Any long random string, such as the output of `openssl rand -hex 32` |
| `ENABLE_EVAL_TOKEN` | `true` while judging is open |

AWS hostnames are not detected automatically. Set `PUBLIC_BASE_URL` to the ECS public URL. A trailing slash does not matter, because only the hostname is used. If both `PUBLIC_BASE_URL` and `MCP_ALLOWED_HOSTS` are empty, `/mcp` accepts any Host header.

The container listens on `PORT`, and uses port 8000 if `PORT` is not set. Keep one task. The service should stay running so the first request is not slow.

Check it:

```bash
curl https://tw-e87962b3faed4af699e81ddfecdfafc6.ecs.ap-southeast-2.on.aws/health
curl -X POST https://tw-e87962b3faed4af699e81ddfecdfafc6.ecs.ap-southeast-2.on.aws/api/eval/token \
  -H 'Content-Type: application/json' \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":300}'
```

On Windows PowerShell, use `curl.exe` instead of `curl`.

## 3. Frontend on Vercel

1. Import the repository and set the root directory to `twiggy-genie-project/twiggy-genie/web`. Vercel detects Vite. `web/vercel.json` marks the framework and adds security headers.
2. Add `VITE_API_BASE_URL` with the backend URL and no trailing slash:

   `https://tw-e87962b3faed4af699e81ddfecdfafc6.ecs.ap-southeast-2.on.aws`

   It is read at build time, so redeploy after changing it.
3. Deploy, then set `CORS_ORIGINS` on the ECS service to the Vercel URL, also with no trailing slash:

   `https://twiggy-genie-kappa-beryl.vercel.app`
4. To let preview deployments call the API, set `CORS_ORIGIN_REGEX` to a pattern for this project, such as `https://twiggy-genie-[a-z0-9-]+\.vercel\.app`.

## 4. Check the live site

1. Connect MCP Inspector to `https://tw-e87962b3faed4af699e81ddfecdfafc6.ecs.ap-southeast-2.on.aws/mcp` with a token from step 2 and list the tools. You should see eight.
2. Sign up on the site, ask for a dish, ask "what's in my cart?", then say "yes". Tracking should update by itself.
3. Run the evals with your key and copy the numbers into the README:

```bash
cd twiggy-genie-project/twiggy-genie
source backend/.venv/bin/activate
python -m evals.run --no-cache
```

The latest fresh run passed 40/40, with 0 violations.

## If something fails

| Symptom | Cause |
|---|---|
| `421` from `/mcp` | The hostname isn't known. Set `PUBLIC_BASE_URL` to the ECS public URL, or add the host to `MCP_ALLOWED_HOSTS`. |
| `401` from `/mcp` | The token is missing, revoked, or from another database. |
| Browser reports a CORS error | `CORS_ORIGINS` on ECS doesn't match the site's address exactly. |
| The site loads but cannot reach the API | `VITE_API_BASE_URL` is missing or was changed without a redeploy. |
| Chat says no model is set up | No model key is set on the ECS service, or the service hasn't restarted since. |
| Chat can't reach the model | The key is wrong or out of quota. The backend log has the provider's status code. |
| Chat sometimes pauses for up to a minute | Every provider is at its limit per minute. Add a fallback key, or raise `GEMINI_REQUESTS_PER_MINUTE` if your plan allows more. |

## Other hosts

Any host that runs a Docker container, keeps streams open for five minutes, and provides `PORT` will work. On Render, use a Docker web service on a plan that doesn't sleep; its hostname is detected automatically. Vercel functions aren't a good fit for the backend because tracking holds connections open.

## After judging

Set `ENABLE_EVAL_TOKEN=false` on the ECS service. This also removes guest sign-in from the web app.
