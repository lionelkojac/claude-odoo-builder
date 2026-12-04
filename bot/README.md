# Kerger product advisor — query-backed chatbot

A replacement for Odoo's built-in AI Live Chat, which used semantic RAG over a
text dump of the catalogue and kept **hallucinating** — inventing product codes,
names and links, and unable to recall bare numbers (e.g. an IMPA like `796113`).

This bot answers **only from a real Odoo query**. Every turn, Claude calls the
`search_kerger_products` tool, which runs an actual `product.template` lookup
against the live catalogue. The model never has product data except what the
query returns, so it *cannot* invent a code, name, spec or link. Exact-code
lookups (Kerger number, IMPA, ISSA, manufacturer type) work with or without
dots/dashes, and voltage ranges are understood (a 12–30 V product answers a 24 V
request).

## Architecture

```
browser widget ──HTTP──▶ Flask backend ──▶ Claude (tool_runner)
(bot/widget.html)       (bot/server.py)         │
                                                 │ calls tool
                                                 ▼
                                    search_kerger_products
                                    (bot/kerger_query.py)
                                                 │ JSON-RPC
                                                 ▼
                                       Odoo product.template
```

| File | Role |
|------|------|
| `kerger_query.py` | The grounded lookup: builds Odoo domains, returns product dicts (code, name, category, specs, link — **never a price**). Reuses `../tools/odoo_client.py`. |
| `kerger_bot.py`   | The Claude agent: the `@beta_tool search_kerger_products` wrapper, the advisor system prompt, and a stateful `Conversation` class. Also a CLI. |
| `server.py`       | Flask HTTP backend: `/chat`, `/lead`, `/health`, serves the widget. In-memory per-visitor sessions, CORS, per-session locking, per-IP rate limiting. |
| `kerger_lead.py`  | "Send this chat to Kerger": posts the conversation into the livechat **operator inbox** (Discuss) as a threaded `discuss.channel`, so the sales team can follow up by email. No CRM module needed. |
| `widget.html`     | Brand-styled embeddable chat UI. Renders the bot's Markdown links; talks to `/chat` and `/lead` same-origin. |

All secrets (Anthropic API key, Odoo credentials) stay **server-side**. The
browser only ever calls this backend — never Anthropic or Odoo directly.

## Try it locally

Credentials come from the repo `.env` (`ANTHROPIC_API_KEY` + the `ODOO_*`
vars — already present for the other tools).

```bash
# one-shot question
python3 bot/kerger_bot.py "P28s navigation lamp for 24V"

# interactive REPL
python3 bot/kerger_bot.py

# the web backend + widget (http://localhost:8000)
pip install -r bot/requirements.txt
python3 bot/server.py
```

## Model — two-tier auto-routing

Most turns are simple lookups, so they run on a fast/cheap model
(`KERGER_BOT_MODEL`, default **`claude-haiku-4-5`**). Harder turns — competitor
**cross-references** (e.g. "ABB AF95 equivalent"), and **comparison /
multi-constraint** questions — are routed per-turn to a stronger model
(`KERGER_BOT_MODEL_SMART`, default **`claude-sonnet-5`**), where the extra
reasoning pays off. The routing heuristic is `_pick_model()` in `kerger_bot.py`.
Pin a single model (e.g. for tests) by passing `model=...` to `Conversation`.

## What the query tool returns / accepts

`search_kerger_products` returns, per product: Kerger code, name, categories,
`specs` (brand, voltage, wattage, socket, colour, IP, dimensions, ISSA,
manufacturer code), a short factual **`description`** (from the catalogue's AI
description, with any IMPA reference scrubbed out — IMPA stays input-only), and
the shop link. Never a price.

Besides `query` and `code`, it accepts structured **spec filters** —
`socket` (e.g. `E27`, `BA9s`, `P28s`), `ip_rating` (e.g. `IP67`) and `brand`
(e.g. `Wiska`) — ANDed onto the search so a request like "E27 60 W lamp" matches
on the socket field, not just text. Filters work with or without a `query`.

## "Send to Kerger" → livechat operator inbox

CRM isn't installed on this Odoo, so the advisor doesn't create `crm.lead`s.
Instead, the widget's **"Send this chat to Kerger"** button posts the whole
conversation (plus the visitor's name/email/note) into the **livechat operator
inbox** in Discuss — the same place the team already sees live chats. It creates
a `discuss.channel` (type `livechat`, attached to the shop livechat channel),
adds the operator(s) as members so it shows unread in their inbox, and posts one
message per turn (authored by the archived "Product advisor" bot partner, so the
operator gets notified). The team replies to the visitor by email.

Relevant env (all optional):
- `KERGER_LIVECHAT_CHANNEL_ID` — the `im_livechat.channel` id (default `2` = shop)
- `KERGER_ADVISOR_PARTNER_ID` — author partner id (else found by name "Product advisor")
- `CHAT_RATE_LIMIT` / `CHAT_RATE_WINDOW` — /chat limit (default 40 / 300s per IP)
- `LEAD_RATE_LIMIT` / `LEAD_RATE_WINDOW` — /lead limit (default 5 / 3600s per IP)

## Deploy to Railway

The repo root has a `Procfile`, `requirements.txt` and `railway.json`, so the
whole repo deploys as one service (the bot needs `tools/odoo_client.py`).

1. **New Project → Deploy from GitHub repo** → pick this repo, branch
   `claude/setup-zznzsf` (or `main` once merged).
2. **Variables** — add:
   - `ANTHROPIC_API_KEY`
   - `ODOO_URL` = `https://kerger.odoo.com`
   - `ODOO_DB` = `kerger`
   - `ODOO_USER`, `ODOO_PASSWORD` (an API key works)
   - *(optional)* `KERGER_BOT_MODEL`, `ALLOWED_ORIGINS`, `SESSION_TTL_SECONDS`
3. Railway builds with Nixpacks and starts gunicorn (`railway.json` /
   `Procfile`). Health check: `/health`.
4. Open the generated URL — the widget is served at `/`.

`$PORT` is injected by Railway; don't hard-code it.

## Embed on the Kerger website

Simplest, conflict-free option — an iframe pointing at the Railway URL. In Odoo
add an **HTML block** (or a site-wide snippet) with:

```html
<iframe src="https://YOUR-APP.up.railway.app/"
        style="position:fixed;bottom:20px;right:20px;width:400px;height:600px;
               border:0;border-radius:14px;box-shadow:0 12px 40px rgba(11,41,66,.22);
               z-index:9999;background:#fff"
        title="Kerger product advisor"></iframe>
```

Set `ALLOWED_ORIGINS` to the Kerger site origin(s) once embedded (defaults to
`*` for easy testing). A floating open/close launcher button can be layered on
top later; the iframe above is the minimal working embed.

## Notes / next steps

- **Sessions are in-memory**, so they reset on redeploy/restart and don't share
  across multiple instances. Fine for the prototype; move to Redis before
  scaling to more than one worker instance.
- The query tool searches **published** products only (what the customer sees).
- To log conversations for analysis, add persistence in `server.py` (there is
  already `tools/export_chat_history.py` for the old Odoo chat).
