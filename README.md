# Deploying Luna Diamond Properties — live setup

Three pieces, three places they live:

| Piece | What it is | Where it runs |
|---|---|---|
| **Backend API** | `main.py` — the deal-finder logic + database + webhooks | Render (web service) |
| **Scheduled scan** | Hits `/api/scan` on a timer | Render (cron job, same blueprint) |
| **Dashboard** | `luna-diamond-dashboard.html` | Any static host (Render Static Site, Netlify, Vercel, or even opened as a Claude artifact) |
| **Voice agent** | Bland/Retell/Vapi, using `luna-diamond-voice-agent.md` | Whichever platform you pick |

## 1. Deploy the backend

1. Push the `backend/` folder (this README, `main.py`, `requirements.txt`, `render.yaml`) to a GitHub repo.
2. In Render: **New → Blueprint**, point it at the repo. `render.yaml` will set up the web service, the Postgres database, and the hourly cron job together.
3. Render will ask you to fill in the `sync: false` env vars — that's:
   - `RENTCAST_API_KEY`
   - `AIRDNA_API_KEY`
   - `VOICE_AGENT_TRIGGER_URL` (from whichever voice platform you set up)
   - `DASHBOARD_ORIGIN` (fill this in after step 2, once you know your dashboard's URL)
4. On the cron job service, set `SCAN_URL` to your web service's URL once Render assigns it (e.g. `https://luna-diamond-api.onrender.com`).
5. Confirm it's alive: visit `https://<your-api>.onrender.com/api/health` — should return `{"status": "ok"}`.

## 2. Host the dashboard

Simplest path: Render Static Site (or Netlify/Vercel — any static host works, it's one HTML file).

1. New Static Site in Render, pointed at wherever `luna-diamond-dashboard.html` lives (its own repo or folder is fine).
2. Once it's live, open it and go to the **Connection** panel → paste in your backend URL from step 1 (e.g. `https://luna-diamond-api.onrender.com`). No trailing slash.
3. Go back to the backend's env vars and set `DASHBOARD_ORIGIN` to your dashboard's URL, then redeploy the API — this is what allows the dashboard's browser requests through CORS.

Once connected, the dashboard drops sample data automatically and starts reading/writing the live database — the ledger tally, deal feed, and call log all reflect real scans from here on.

## 3. Wire up the voice agent's webhook

In your Bland/Retell/Vapi agent config, set the post-call webhook to:

```
POST https://<your-api>.onrender.com/api/webhooks/call-outcome
Body: { "deal_id": <the id you passed in at call time>, "outcome": "hot_lead" | "warm_lead" | "voicemail_left" | "cold_no" }
```

The `deal_id` comes through in the payload your backend already sends when it calls `VOICE_AGENT_TRIGGER_URL` (see `trigger_voice_agent()` in `main.py`) — pass it through as a call variable so the platform can hand it back.

## Notes

- **Free tier caveat:** Render's free web services spin down after inactivity and take ~30–60s to wake on the next request — fine for a personal tool, but the first scan after idle time will be slow. Upgrade to a paid instance if that's a problem.
- **Costs to expect:** Render web service + Postgres (free tier covers early testing, ~$7–14/mo once you outgrow it), plus RentCast/AirDNA subscription costs, plus per-minute voice agent platform costs.
- **Local testing first:** run `uvicorn main:app --reload` locally and point the dashboard's Connection field at `http://localhost:8000` before deploying, to confirm the wiring works end to end.
