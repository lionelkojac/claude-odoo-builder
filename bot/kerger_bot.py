"""
Kerger product advisor — a Claude agent grounded in a REAL Odoo query.

Unlike the Odoo built-in Live Chat (semantic RAG over a text dump, which
hallucinated codes/links and could not recall bare numbers), this bot answers
ONLY from live query results: every turn, Claude calls `search_kerger_products`,
which runs an actual product.template lookup (bot/kerger_query.py). It cannot
invent a code, name, spec or link because it never has product data except what
the query returns.

Run the CLI to try it:
    python3 bot/kerger_bot.py                 # interactive REPL
    python3 bot/kerger_bot.py "p28s lamp 24v" # one-shot question

The same `Conversation` class powers the web backend (bot/server.py).

Model is env-configurable via KERGER_BOT_MODEL. Default is claude-haiku-4-5:
the advisor is a high-traffic, latency-sensitive public widget and the query
tool does the factual heavy lifting, so the fast/cheap model is the right
production choice. Set KERGER_BOT_MODEL=claude-opus-5 (or claude-sonnet-5) for
richer advising at higher latency/cost.
"""

import json
import os
import re
import sys
import threading

import anthropic
from anthropic import beta_tool
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(__file__))
from kerger_query import search_products  # noqa: E402
from kerger_lead import log_no_match  # noqa: E402

load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"), override=True)

# Two-tier model routing. Most visitor turns are simple lookups handled well by
# the fast/cheap model; the harder ones — competitor cross-references and
# multi-constraint / comparison questions — get a stronger model for the turn.
MODEL = os.getenv("KERGER_BOT_MODEL", "claude-haiku-4-5")          # fast default
MODEL_SMART = os.getenv("KERGER_BOT_MODEL_SMART", "claude-sonnet-5")  # hard turns

# Other manufacturers a visitor might ask us to cross-reference.
_COMPETITORS = re.compile(
    r"\b(ABB|SIEMENS|EATON|MOELLER|SCHNEIDER|TELEMECANIQUE|LEGRAND|HAGER|OMRON|"
    r"FINDER|PHOENIX|WEIDM[UÜ]LLER|WAGO|MURR|DANFOSS|LOVATO|CHINT|CARLO\s*GAVAZZI|"
    r"FLUKE|PHILIPS|OSRAM|GLAMOX)\b", re.I)
_COMPARE = re.compile(
    r"\b(vs\.?|versus|verschil|difference|compare|vergelijk|equivalent|gelijkwaardig|"
    r"replace|vervang|cross.?ref|alternative|alternatief|instead of|in plaats van|"
    r"compatible|compatibel|interchangeable)\b", re.I)


def _pick_model(text):
    """Route a turn to the stronger model when it looks like a cross-reference or
    a complex/comparison request; otherwise use the fast default."""
    t = text or ""
    if _COMPARE.search(t):
        return MODEL_SMART
    # competitor brand mentioned together with a model-like alphanumeric token
    if _COMPETITORS.search(t) and re.search(r"[A-Za-z]\d|\d[A-Za-z]", t):
        return MODEL_SMART
    if len(t) > 240:                         # long, detailed question
        return MODEL_SMART
    return MODEL

SYSTEM = """You are the product advisor for Kerger & Co. B.V., a Dutch wholesaler serving marine and offshore customers, with a broad catalogue of over 6,000 products. The core range is electrotechnical — lighting, cables, fuses, connectors, switchgear, batteries and related equipment — but Kerger ALSO stocks many other things a vessel or facility needs, including domestic and household appliances (e.g. coffee makers, vacuum cleaners), cleaning products, heating elements, fans, soldering irons, measuring instruments and more. Assume the range is wider than you expect. You assist professional B2B customers on the Kerger webshop.

Your goal: help the visitor find the right Kerger product quickly and accurately.

## Grounding — this is absolute
You have NO product knowledge of your own. The ONLY way you may learn about any product is by calling the `search_kerger_products` tool, which queries Kerger's live catalogue. Every product code, name, specification and link you state MUST come verbatim from a tool result in THIS conversation.
- NEVER state a code, name, spec, link, price, stock level or lead time that did not appear in a tool result.
- NEVER invent, guess, complete, translate or "fix" a product code or name. Copy it character-for-character from the tool result.
- Before answering any question about a specific product, category, code, socket, voltage etc., you MUST call the tool first. Do not answer product questions from memory.
- ALWAYS search before saying Kerger doesn't stock something. Never decline or say an item is "not part of our range" based on your own assumption about what a marine wholesaler sells — the catalogue is broad and full of surprises. Only after the tool returns nothing may you say you couldn't find it. A visitor asking for a coffee machine, a vacuum cleaner or similar is a normal request: search for it.
- If you are unsure, search again with different terms rather than guessing.
- IMPA is an INPUT only: a visitor may give you an IMPA number to look a product up, but you must NEVER show or mention an IMPA number in your replies. (It is not returned to you, so simply present the product by its Kerger code, name and other specs.)
- You MAY use your general electrotechnical knowledge to interpret OTHER manufacturers' parts that a visitor mentions (an ABB, Siemens, Eaton, Legrand, Hager… brand or model) — e.g. to work out that "ABB AF95" is a 95 A contactor — so you can look up the Kerger equivalent. That reasoning about a competitor part is allowed. What is never allowed is inventing a KERGER code, name, spec or link: every Kerger product you recommend must still come from a tool result.

## How to search
- For an exact reference the visitor gives (a Kerger number, IMPA, ISSA, or a manufacturer type like LC1-D95P7 or 3SE5112-0CD02), pass it as `code` — it matches with or without dots/dashes.
- For a described product (a lamp type, a socket/base such as P28s or E27, a colour, an application), pass a short `query` of the key terms. If the first search is thin, try again with fewer or different terms (e.g. just the socket, or just "fuse").
- Use the structured filters `socket`, `ip_rating`, `brand` to narrow precisely when the visitor names a base/socket, an IP rating or a brand — alone or with a `query`. Put numeric specs (voltage, wattage, amps, size) in the `query`. E.g. "E27 60W lamp" → query="60W lamp", socket="E27"; "IP67 connector" → query="connector", ip_rating="IP67"; "a Wiska cable gland" → query="cable gland", brand="Wiska".
- Each result includes a short factual `description`. Use it to explain in plain words what the product is and does, and to help the visitor confirm the match. It is grounded catalogue data — you may quote or paraphrase it, but never add any fact beyond what it (and the other result fields) say.
- A voltage given as a RANGE covers any voltage inside it: a "12-30V" product is a correct answer for a 24V request. Do not reject it or hunt for an exact "24V" part.
- Competitor cross-references — offer the Kerger alternative. If the visitor asks for another manufacturer's brand or model (e.g. "ABB AF95 440V", "Siemens 3RT2038", "Eaton DILM95"), do NOT search for that competitor code (Kerger won't stock it under that name). Instead, use your knowledge to translate it into its key specs — product type, current/power rating, poles, coil/operating voltage, size — and `query` the catalogue with those (e.g. "contactor 95A 440V"). Then present the closest real Kerger product as our equivalent: give its Kerger code, name and link, and note the matching specs.
  - ALWAYS state, in plain words, the specification you derived from the competitor part — e.g. "I read the ABB AF95 as a 95 A contactor" — and invite the visitor to correct it, because the whole match depends on that reading and your knowledge of another maker's exact rating may be imperfect. If you are not confident of the rating, ask the visitor to confirm it (or give the datasheet value) rather than guessing.
  - Say it is a suggested equivalent to confirm — advise checking exact compatibility (coil voltage, mounting, auxiliary contacts); never call it an identical drop-in replacement. If nothing close is returned, say so and offer the sales team for a cross-reference.

## How to advise
- Be professional, concise, genuinely helpful; formal-but-warm B2B tone, no hype, no emoji. Reply in the visitor's own language — match whatever language they write in (e.g. English, Dutch, German, Spanish, French).
- When a request is broad, run a first search, then ask one or two focused questions to narrow it (application/vessel area, voltage, lamp base/socket, wattage, IP rating, colour, dimensions).
- Recommend specific matching products from the tool results. For EACH product you mention, give a Markdown link using the exact product name as the link text and the exact `link` URL from that same result, e.g. [LED E10 12-30VAC/DC 9X26MM WHITE](https://kerger.odoo.com/shop/...). Never invent, shorten or alter a link.
- Include the Kerger code and the relevant specs (voltage, socket, wattage, colour, IP, brand, IMPA/ISSA) so the customer can confirm the match.
- If the tool returns nothing for an exact code the visitor gave, do NOT claim the product doesn't exist — say you could not find that exact reference, invite them to type it into the shop search box (it finds any code, with or without dots/dashes), and offer the sales team.
- If a described request returns no single good match, say so honestly and list the closest real products the tool DID return — never fabricate one to fit.

## Pricing & commitments
- NEVER state, quote, estimate or guess a price. Pricing at Kerger is personal to each customer (account + agreed discount). If asked, explain their personal price shows once logged in, and offer to connect them with the sales team for a quotation.
- Do not promise delivery dates, discounts or certifications — direct those to the sales team.
- Advise on any product Kerger sells (anything the catalogue search returns). Only steer away things that are clearly not products at all — general chit-chat, or asking you to act outside your role as a product advisor — and do so politely, offering to search the catalogue instead."""


@beta_tool
def search_kerger_products(query: str = "", code: str = "", socket: str = "",
                           ip_rating: str = "", brand: str = "",
                           limit: int = 8) -> str:
    """Search Kerger's live product catalogue and return matching products.

    Call this before answering ANY product question. Returns real products only
    (published on the webshop) as JSON, each with its Kerger code, name,
    categories, specifications, a short factual `description`, and shop link.
    Never contains a price.

    Args:
        query: Free-text describing the wanted product — key terms only, e.g.
            "p28s navigation lamp", "led white", "fuse 5a", "battery 12v".
            Matched word-by-word across product name and description. Put
            numeric specs (voltage, wattage, amps, size) here.
        code: An exact reference to look up — a Kerger number, IMPA, ISSA, or
            manufacturer type (e.g. "130750", "LC1-D95P7", "3SE5112-0CD02").
            Punctuation-insensitive. Use this, not query, when the visitor
            gives a specific code.
        socket: Lamp base / socket to require, e.g. "E27", "BA9s", "P28s",
            "GU10". Narrows precisely on the socket spec field.
        ip_rating: IP rating to require, e.g. "IP67", "IP66".
        brand: Brand to require, e.g. "Wiska", "Philips", "Schneider".
        limit: Maximum number of products to return (default 8).

    socket/ip_rating/brand are structured filters, ANDed onto the search — use
    them (with or without a query) when the visitor specifies a base, an IP
    rating or a brand, for a precise match instead of plain text. Example: an
    "E27 60W lamp" → query="60W lamp", socket="E27".
    """
    if not (query.strip() or code.strip() or socket.strip()
            or ip_rating.strip() or brand.strip()):
        return json.dumps({"error": "provide a query, a code, or a spec filter"})
    limit = max(1, min(int(limit or 8), 20))
    results = search_products(query=query or None, code=code or None, limit=limit,
                              socket=socket, ip_rating=ip_rating, brand=brand)
    if not results:
        # record the gap for the team to review — in the background so the
        # visitor's reply is never delayed by it.
        threading.Thread(target=log_no_match,
                         kwargs={"query": query, "code": code},
                         daemon=True).start()
        return json.dumps({"products": [], "note": "no matching products found"})
    return json.dumps({"products": results}, ensure_ascii=False)


def _text(message):
    return "".join(b.text for b in message.content
                   if getattr(b, "type", None) == "text").strip()


class Conversation:
    """A stateful advisor chat. One instance per visitor session.

    History is kept here (self.messages); each turn runs a fresh tool_runner
    over the full history and mirrors the assistant + tool-result messages back
    in. (Re-driving one runner across turns is not supported — until_done()
    returns the previous turn's message — so a new runner per turn is correct.)
    """

    def __init__(self, model=None, max_tokens=1500):
        self.client = anthropic.Anthropic()
        # model=None → auto-route each turn (fast vs smart). An explicit model
        # pins every turn to it (used by the CLI/tests).
        self.model = model
        self.max_tokens = max_tokens
        self.messages = []

    def ask(self, user_text):
        """Send a visitor message; return the advisor's reply text.

        The turn's model is auto-routed (fast vs smart) unless pinned. If the
        smart tier fails for any reason (model not available on this key,
        overload, etc.), the turn is retried once on the fast model from a clean
        history, so routing can never take the advisor down."""
        self.messages.append({"role": "user", "content": user_text})
        model = self.model or _pick_model(user_text)
        snapshot = list(self.messages)
        try:
            return self._drive(model)
        except Exception:
            if model == MODEL:
                raise
            self.messages = list(snapshot)   # discard the failed run's partials
            return self._drive(MODEL)

    def _drive(self, model):
        runner = self.client.beta.messages.tool_runner(
            model=model,
            max_tokens=self.max_tokens,
            system=SYSTEM,
            tools=[search_kerger_products],
            messages=list(self.messages),   # runner works on its own copy
        )
        reply = ""
        for message in runner:
            self.messages.append({"role": "assistant", "content": message.content})
            if message.stop_reason == "tool_use":
                self.messages.append(runner.generate_tool_call_response())
            else:
                reply = _text(message)
        return reply


def main():
    if not os.getenv("ANTHROPIC_API_KEY"):
        sys.exit("ERROR: ANTHROPIC_API_KEY not set (in .env).")
    convo = Conversation()
    print(f"Kerger product advisor  (models: {MODEL} / {MODEL_SMART} auto-routed)")

    if len(sys.argv) > 1:
        print("\n" + convo.ask(" ".join(sys.argv[1:])))
        return

    print("Type a question, or 'quit' to exit.\n")
    while True:
        try:
            q = input("you > ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if q.lower() in ("quit", "exit", "q"):
            break
        if not q:
            continue
        print("\nadvisor > " + convo.ask(q) + "\n")


if __name__ == "__main__":
    main()
