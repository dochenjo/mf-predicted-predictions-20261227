"""Calibrated Edge: live prediction-market paper bot for predicted-predictions-week-01.

Strategy (built for MPPM gamma=10, 365 periods/year, over an 8-split race week)
------------------------------------------------------------------------------
Gamma=10 punishes variance roughly five times harder than it rewards mean
return, and one bad UTC day dominates the whole score.  So this bot does the
opposite of a lottery ticket:

* It buys the *favourite* side of many independent, liquid binary contracts
  that resolve inside the race window (the favourite/longshot calibration
  edge: extreme prices are systematically a little under-confident, so a
  0.90 favourite wins slightly more often than 90% of the time).
* Every position is small (<=1% of equity, fractional-Kelly capped), the book
  is diversified across events, themes and resolution days (<=18% of equity
  resolving on any one UTC day), and total exposure is capped at 40%.
* Winners are sold into strength at >=0.975 instead of being held for the
  last two cents against a total-loss tail, and broken theses (mid <=0.68
  after entry) are cut rather than ridden to zero.
* A fill-rescue tier relaxes the filters late in the race if accepted orders
  are still short of the >=10 window-fill gate, using tiny positions.

Prices come from Polymarket's public Gamma + CLOB APIs (predicted.gg serves
no quotes); tradability is verified against predicted.gg's own instrument
list.  Orders are cash-paid market buys/sells on predicted.gg paper markets,
each tagged ``mf1.<commit8>.<n>``.  Standard library only.

Environment:
  CT_API_KEY        predicted.gg agent key (required unless --self-test)
  RACE_COMMIT8      first 8 hex chars of the submitted commit SHA (required)
  PREDICTED_API_URL base URL (default https://api.predicted.gg; CT_API_URL ok)
  RACE_END          ISO deadline (default 2027-01-02T23:47:00Z)
  POLL_INTERVAL_SEC seconds between cycles (default 300)
  DRY_RUN=1         print intended orders, place nothing
  ONCE=1            run a single cycle and exit
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

ASSET_CLASS = "prediction"
USER_AGENT = "dochen-calibrated-edge/1.0"
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")

# --- strategy constants -------------------------------------------------------
CALIBRATION_K = 1.08          # logit expansion: favourites under-confident
FAV_ASK_MIN, FAV_ASK_MAX = 0.80, 0.965
RELAXED_ASK_MIN, RELAXED_ASK_MAX = 0.70, 0.975
MAX_SPREAD = 0.02
RELAXED_MAX_SPREAD = 0.04
MIN_VOLUME_24H = 10_000.0
RELAXED_MIN_VOLUME = 3_000.0
MIN_LIQUIDITY = 20_000.0
MIN_HOURS_TO_END = 3.0        # avoid in-play / already-decided stale books
MAX_POSITION_FRAC = 0.01      # 1% of equity per contract, hard cap
MIN_POSITION_FRAC = 0.004
RESCUE_POSITION_FRAC = 0.004
MAX_EXPOSURE_FRAC = 0.40      # total cost exposure cap
MAX_DAY_FRAC = 0.18           # cap resolving on any single UTC day
MAX_POSITIONS = 32
TARGET_POSITIONS = 24
MAX_NEW_PER_CYCLE = 10
KELLY_FRACTION = 0.15
TAKE_PROFIT_BID = 0.975
STOP_MID = 0.68
FILL_GATE = 10
FILL_TARGET = 14              # accepted-order buffer above the gate
THEME_CAP = 3
THEMES = (
    "cuba", "iran", "israel", "bitcoin", "btc", "ethereum", "trump", "musk",
    "russia", "ukraine", "china", "taiwan", "fed", "election", "nba", "nfl",
    "epl", "ucl", "tennis", "golf", "ufc", "ai-model", "openai", "google",
)
EXCLUDE_SLUG_PARTS = ("updown", "up-or-down", "5m-", "15m-", "hourly")


# --- small helpers ------------------------------------------------------------
def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def log(msg: str) -> None:
    print(f"[{utcnow().isoformat(timespec='seconds')}] {msg}", flush=True)


def parse_time(raw: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def as_list(raw: Any) -> list:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            out = json.loads(raw)
            return out if isinstance(out, list) else []
        except json.JSONDecodeError:
            return []
    return []


def calibrated(p: float) -> float:
    """Favourite/longshot calibration: expand the logit a little.

    A market at 0.90 is treated as ~0.915, at 0.80 as ~0.822, at 0.95 as
    ~0.960.  Deliberately modest: the edge only has to clear the spread.
    """
    p = min(0.995, max(0.005, p))
    logit = math.log(p / (1.0 - p)) * CALIBRATION_K
    return 1.0 / (1.0 + math.exp(-logit))


def kelly_cost_frac(q: float, ask: float) -> float:
    """Full-Kelly fraction of bankroll to *spend* buying at ``ask``.

    Binary payoff: spend f, receive f/ask if it wins.  f* = (q-ask)/(1-ask).
    """
    if ask >= 1.0 or q <= ask:
        return 0.0
    return (q - ask) / (1.0 - ask)


def theme_of(text: str) -> str:
    low = text.lower()
    for theme in THEMES:
        if theme in low:
            return theme
    return ""


def contract_symbol(slug: str, side: str, token: str) -> str:
    """predicted.gg symbol for one side of a Polymarket market.

    The instrument list carries no Polymarket token id, so the symbol is
    rebuilt from the slug the same way the venue names it, then verified
    against the live instrument list before any order is planned.
    """
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode()).hexdigest()[:8].upper()
        name = f"{name[: room - 9].rstrip('_')}_{digest}"
    return name + suffix


# --- HTTP (retrying; tolerates proxies that truncate the final chunk) ---------
def _curl_json(url: str, api_key: str, payload: Any) -> Any:
    """Fallback transport via curl, config (incl. key) passed on stdin.

    Some egress proxies truncate large chunked responses to urllib while
    curl reads them whole.  Used only after urllib retries are exhausted;
    the key never appears in argv or logs.
    """
    if not shutil.which("curl"):
        raise RuntimeError("curl not available")
    lines = [f'url = "{url}"', "silent", "show-error", "max-time = 30",
             f'header = "User-Agent: {USER_AGENT}"',
             'header = "Accept: application/json"']
    if api_key:
        lines.append(f'header = "Authorization: Bearer {api_key}"')
    stdin = "\n".join(lines) + "\n"
    if payload is not None:
        stdin += 'header = "Content-Type: application/json"\n'
        stdin += f"data = {json.dumps(json.dumps(payload))}\n"
    proc = subprocess.run(["curl", "-K", "-"], input=stdin,
                          capture_output=True, text=True, timeout=45)
    if proc.returncode != 0:
        raise RuntimeError(f"curl rc={proc.returncode}: {proc.stderr[:200]}")
    return json.loads(proc.stdout)


def http_json(url: str, api_key: str = "", payload: Any = None,
              retries: int = 3) -> Any:
    data = None if payload is None else json.dumps(payload).encode()
    last: Exception | None = None
    for attempt in range(retries):
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT,
                   "Connection": "close"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            with urlopen(Request(url, data=data, headers=headers),
                         timeout=30) as resp:
                body = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
            return json.loads(body.decode())
        except http.client.IncompleteRead as exc:
            # Some egress proxies drop the terminating chunk after the full
            # body; the partial payload is then complete JSON.
            try:
                return json.loads(exc.partial.decode())
            except Exception:
                last = exc
        except HTTPError as exc:
            body = exc.read().decode(errors="replace")
            if exc.code < 500:
                raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc
            last = RuntimeError(f"HTTP {exc.code} {url}: {body[:200]}")
        except (URLError, OSError, json.JSONDecodeError) as exc:
            last = exc
        time.sleep(1.0 + attempt)
    try:
        return _curl_json(url, api_key, payload)
    except Exception as exc:
        raise RuntimeError(f"GET/POST {url} failed: {last}; curl: {exc}")


# --- market data --------------------------------------------------------------
@dataclass
class Quote:
    symbol: str
    slug: str
    event: str
    side: str                 # YES / NO (the side this symbol pays on)
    bid: float
    ask: float
    volume: float
    liquidity: float
    ends_at: datetime
    min_qty: float = 5.0

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread(self) -> float:
        return self.ask - self.bid

    @property
    def theme(self) -> str:
        return theme_of(self.slug) or theme_of(self.event)


@dataclass
class Candidate:
    quote: Quote
    q: float                  # calibrated win probability
    edge: float               # q - ask
    score: float
    relaxed: bool = False
    tier: str = "strict"      # strict (resolves in-window) / carry / relaxed


def fetch_gamma_markets(fetch: Callable[..., Any] = http_json) -> list[dict]:
    """Most-traded active Polymarket markets, paged until volume dries up."""
    markets: list[dict] = []
    for offset in range(0, 2000, 100):
        page = fetch(
            f"{GAMMA}/markets?active=true&closed=false"
            f"&order=volume24hr&ascending=false&limit=100&offset={offset}")
        if not isinstance(page, list) or not page:
            break
        markets.extend(page)
        if float(page[-1].get("volume24hr") or 0) < RELAXED_MIN_VOLUME:
            break
    return markets


def fetch_books(tokens: list[str],
                fetch: Callable[..., Any] = http_json) -> dict[str, tuple[float, float]]:
    books: dict[str, tuple[float, float]] = {}
    for i in range(0, len(tokens), 100):
        chunk = tokens[i:i + 100]
        docs = fetch(f"{CLOB}/books", payload=[{"token_id": t} for t in chunk])
        for doc in docs if isinstance(docs, list) else []:
            bids = [float(x["price"]) for x in doc.get("bids") or []]
            asks = [float(x["price"]) for x in doc.get("asks") or []]
            if bids and asks:
                books[str(doc["asset_id"])] = (max(bids), min(asks))
    return books


def fetch_instruments(base: str, api_key: str,
                      fetch: Callable[..., Any] = http_json) -> dict[str, float]:
    """Tradable prediction symbols -> min_qty, from predicted.gg itself."""
    out: dict[str, float] = {}
    cursor = ""
    for _ in range(50):                       # hard page cap, never infinite
        path = "/v1/instruments?asset_class=prediction&resolution_status=open&limit=500"
        if cursor:
            path += f"&cursor={quote(cursor, safe='')}"
        page = fetch(base.rstrip("/") + path, api_key=api_key)
        for item in page.get("items", []):
            if item.get("tradable") and not item.get("close_only"):
                try:
                    out[str(item["symbol"])] = float(item.get("min_qty") or 5)
                except (TypeError, ValueError):
                    out[str(item["symbol"])] = 5.0
        cursor = page.get("next_cursor") if page.get("has_more") else ""
        if not cursor:
            break
    return out


def build_quotes(markets: list[dict], books: dict[str, tuple[float, float]],
                 instruments: dict[str, float], now: datetime,
                 deadline: datetime) -> tuple[list[Quote], dict[str, int]]:
    """Favourite-side quotes for markets that could plausibly be traded."""
    funnel = {"markets": len(markets), "window": 0, "listed": 0, "quoted": 0}
    quotes: list[Quote] = []
    for m in markets:
        slug = str(m.get("slug") or "")
        if not slug or any(part in slug for part in EXCLUDE_SLUG_PARTS):
            continue
        if m.get("closed") or not m.get("active", True):
            continue
        if not m.get("acceptingOrders", True) or m.get("umaResolutionStatus"):
            continue
        ends_at = parse_time(m.get("endDate") or "")
        if ends_at is None:
            continue
        if ends_at < now + timedelta(hours=MIN_HOURS_TO_END):
            continue
        if ends_at > deadline + timedelta(days=60):
            continue
        volume = float(m.get("volume24hr") or 0)
        if volume < RELAXED_MIN_VOLUME:
            continue
        funnel["window"] += 1
        tokens = [str(t) for t in as_list(m.get("clobTokenIds"))]
        prices = [float(p) for p in as_list(m.get("outcomePrices"))] \
            if as_list(m.get("outcomePrices")) else []
        if len(tokens) != 2 or len(prices) != 2:
            continue
        fav = 0 if prices[0] >= prices[1] else 1
        if not (0.60 <= prices[fav] <= 0.99):
            continue
        side = "YES" if fav == 0 else "NO"
        symbol = contract_symbol(slug, side, tokens[fav])
        if instruments and symbol not in instruments:
            continue
        funnel["listed"] += 1
        book = books.get(tokens[fav])
        if not book:
            continue
        bid, ask = book
        if not (0.0 < bid < ask < 1.0):
            continue
        funnel["quoted"] += 1
        events = m.get("events") or [{}]
        quotes.append(Quote(
            symbol=symbol, slug=slug,
            event=str((events[0] or {}).get("slug") or slug),
            side=side, bid=bid, ask=ask, volume=volume,
            liquidity=float(m.get("liquidity") or 0), ends_at=ends_at,
            min_qty=instruments.get(symbol, 5.0),
        ))
    return quotes, funnel


def tokens_needed(markets: list[dict], now: datetime,
                  deadline: datetime) -> list[str]:
    """Favourite tokens worth a CLOB book lookup (cheap pre-filter)."""
    tokens: list[str] = []
    for m in markets:
        ends_at = parse_time(m.get("endDate") or "")
        if ends_at is None or ends_at < now + timedelta(hours=MIN_HOURS_TO_END):
            continue
        if ends_at > deadline + timedelta(days=60):
            continue
        if float(m.get("volume24hr") or 0) < RELAXED_MIN_VOLUME:
            continue
        toks = [str(t) for t in as_list(m.get("clobTokenIds"))]
        prices = as_list(m.get("outcomePrices"))
        if len(toks) != 2 or len(prices) != 2:
            continue
        fav = 0 if float(prices[0]) >= float(prices[1]) else 1
        if 0.60 <= float(prices[fav]) <= 0.99:
            tokens.append(toks[fav])
    return tokens


def rank_candidates(quotes: list[Quote], deadline: datetime,
                    relaxed: bool = False) -> list[Candidate]:
    """Strict in-window favourites, plus a smaller 'carry' tier.

    The listed universe is small (a few dozen contracts), so after the
    in-window favourites the bot also holds modest positions in liquid
    favourites resolving shortly after the deadline: their marks drift
    toward the calibrated probability with low daily variance, and they
    diversify a book that would otherwise be one resolution day.
    """
    ask_lo = RELAXED_ASK_MIN if relaxed else FAV_ASK_MIN
    ask_hi = RELAXED_ASK_MAX if relaxed else FAV_ASK_MAX
    max_spread = RELAXED_MAX_SPREAD if relaxed else MAX_SPREAD
    min_vol = RELAXED_MIN_VOLUME if relaxed else MIN_VOLUME_24H
    out: list[Candidate] = []
    for qt in quotes:
        carry = (not relaxed and qt.ends_at > deadline)
        if carry and qt.ends_at > deadline + timedelta(days=60):
            continue
        if relaxed and qt.ends_at > deadline + timedelta(days=2):
            continue
        if not (ask_lo <= qt.ask <= ask_hi):
            continue
        if qt.spread > max_spread:
            continue
        if qt.volume < (RELAXED_MIN_VOLUME if carry else min_vol):
            continue
        if not relaxed and qt.liquidity < (10_000.0 if carry
                                           else MIN_LIQUIDITY):
            continue
        q = calibrated(qt.mid)
        edge = q - qt.ask
        if edge < max(0.006 if carry else 0.004, 0.5 * qt.spread):
            continue
        hours = max(1.0, (qt.ends_at - utcnow()).total_seconds() / 3600.0)
        # Edge per unit of binary variance, sooner resolution preferred
        # (capital recycles and the payoff lands inside the window), with a
        # mild liquidity tilt.  All three fight the gamma=10 variance tax.
        score = (edge / math.sqrt(max(1e-6, qt.mid * (1.0 - qt.mid)))
                 * (1.0 / (1.0 + hours / 72.0))
                 * (1.0 + 0.15 * math.log10(max(1.0, qt.volume) / 1e4)))
        tier = "relaxed" if relaxed else ("carry" if carry else "strict")
        if carry:
            score *= 0.5                  # in-window resolution wins ties
        out.append(Candidate(qt, q, edge, score, relaxed, tier))
    out.sort(key=lambda c: c.score, reverse=True)
    return out


# --- planning -----------------------------------------------------------------
@dataclass
class Position:
    symbol: str
    qty: float
    qty_text: str


@dataclass
class PlannedOrder:
    symbol: str
    side: str                     # buy / sell
    notional: float = 0.0         # buys
    qty_text: str = ""            # sells (exact held quantity)
    reason: str = ""
    price: float = 0.0
    target_notional: float = 0.0  # full intended size; buys scale in


@dataclass
class BotState:
    seq: int = 0
    accepted: int = 0
    entries: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "BotState":
        try:
            raw = json.loads(path.read_text())
            return cls(int(raw.get("seq") or 0), int(raw.get("accepted") or 0),
                       dict(raw.get("entries") or {}))
        except Exception:
            return cls(seq=int(time.time()))

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(
            {"seq": self.seq, "accepted": self.accepted,
             "entries": self.entries}, indent=1))


def plan_orders(equity: float, positions: list[Position],
                quotes: list[Quote], candidates: list[Candidate],
                state: BotState, now: datetime,
                deadline: datetime) -> list[PlannedOrder]:
    by_symbol = {q.symbol: q for q in quotes}
    held = {p.symbol: p for p in positions if p.qty > 0}
    orders: list[PlannedOrder] = []

    # 1) Exits first: bank near-certain winners, cut broken theses.
    exiting: set[str] = set()
    for sym, pos in held.items():
        qt = by_symbol.get(sym)
        if qt is None:
            continue
        if qt.bid >= TAKE_PROFIT_BID:
            orders.append(PlannedOrder(sym, "sell", qty_text=pos.qty_text,
                                       reason=f"take-profit bid={qt.bid:.3f}",
                                       price=qt.bid))
            exiting.add(sym)
        elif qt.mid <= STOP_MID:
            orders.append(PlannedOrder(sym, "sell", qty_text=pos.qty_text,
                                       reason=f"stop mid={qt.mid:.3f}",
                                       price=qt.mid))
            exiting.add(sym)

    # 2) Exposure bookkeeping for what stays held.
    exposure = 0.0
    day_exposure: dict[str, float] = {}
    event_count: dict[str, int] = {}
    theme_count: dict[str, int] = {}
    for sym, pos in held.items():
        if sym in exiting:
            continue
        qt = by_symbol.get(sym)
        value = pos.qty * (qt.mid if qt else 0.9)
        exposure += value
        meta = state.entries.get(sym, {})
        day = str(meta.get("ends_at") or (qt.ends_at.date().isoformat()
                                          if qt else ""))
        if day:
            day_exposure[day] = day_exposure.get(day, 0.0) + value
        event = str(meta.get("event") or (qt.event if qt else sym))
        event_count[event] = event_count.get(event, 0) + 1
        theme = theme_of(sym) or (qt.theme if qt else "")
        if theme:
            theme_count[theme] = theme_count.get(theme, 0) + 1

    live_positions = len([s for s in held if s not in exiting])
    rescue = (state.accepted + len(orders) < FILL_TARGET
              and now > deadline - timedelta(hours=36))
    if now > deadline - timedelta(hours=12) and not rescue:
        return orders                     # late race: exits only
    if live_positions >= MAX_POSITIONS and not rescue:
        return orders

    # 3) Entries, best score first, every cap enforced before sizing.
    #    Positions scale in: ~55% of target first, the rest as a top-up on a
    #    later cycle if the contract still qualifies.  That halves the cost
    #    of a price that moves against the thesis right after entry and, in
    #    a listed universe this small, is also how the book honestly reaches
    #    the >=10 window-fill gate without oversizing any single name.
    new_buys = 0
    for cand in candidates:
        if new_buys >= MAX_NEW_PER_CYCLE:
            break
        qt = cand.quote
        top_up = qt.symbol in held and qt.symbol not in exiting
        if top_up:
            meta = state.entries.get(qt.symbol, {})
            target = float(meta.get("target_notional") or 0)
            tranches = int(meta.get("tranches") or 1)
            held_value = held[qt.symbol].qty * qt.mid
            if target <= 0 or tranches >= 3 or held_value >= 0.9 * target:
                continue
            notional = round(min(target - held_value,
                                 equity * MAX_POSITION_FRAC), 2)
            if notional < equity * 0.002:
                continue
            if exposure + notional > equity * MAX_EXPOSURE_FRAC:
                continue
            day = qt.ends_at.date().isoformat()
            if (qt.ends_at <= deadline
                    and day_exposure.get(day, 0.0) + notional
                    > equity * MAX_DAY_FRAC):
                continue
            orders.append(PlannedOrder(
                qt.symbol, "buy", notional=notional,
                reason=f"top-up tranche {tranches + 1} ask={qt.ask:.3f} "
                       f"edge={cand.edge:.3f} {cand.tier}",
                price=qt.ask, target_notional=target))
            exposure += notional
            new_buys += 1
            continue
        if event_count.get(qt.event, 0) >= 1:
            continue                      # one contract per event, ever
        if qt.theme and theme_count.get(qt.theme, 0) >= THEME_CAP:
            continue
        day = qt.ends_at.date().isoformat()
        frac = min(MAX_POSITION_FRAC,
                   KELLY_FRACTION * kelly_cost_frac(cand.q, qt.ask))
        if cand.tier == "carry":
            frac = min(frac, 0.006)
        if cand.relaxed:
            frac = min(frac, RESCUE_POSITION_FRAC * 2)
        if rescue and cand.relaxed:
            frac = RESCUE_POSITION_FRAC
        frac = max(MIN_POSITION_FRAC, frac) if not cand.relaxed else frac
        notional = equity * frac
        notional = max(notional, qt.min_qty * qt.ask * 1.05)
        if exposure + notional > equity * MAX_EXPOSURE_FRAC:
            continue
        if (qt.ends_at <= deadline
                and day_exposure.get(day, 0.0) + notional
                > equity * MAX_DAY_FRAC):
            continue
        if live_positions + new_buys >= MAX_POSITIONS and not rescue:
            break
        target_notional = notional
        notional = round(max(notional * 0.55, equity * 0.003), 2)
        orders.append(PlannedOrder(
            qt.symbol, "buy", notional=notional,
            target_notional=round(target_notional, 2),
            reason=(f"fav ask={qt.ask:.3f} q={cand.q:.3f} edge={cand.edge:.3f} "
                    f"vol={qt.volume:.0f} ends={qt.ends_at.date()} "
                    f"{cand.tier}"),
            price=qt.ask))
        exposure += notional
        day_exposure[day] = day_exposure.get(day, 0.0) + notional
        event_count[qt.event] = event_count.get(qt.event, 0) + 1
        if qt.theme:
            theme_count[qt.theme] = theme_count.get(qt.theme, 0) + 1
        new_buys += 1
        if (live_positions + new_buys >= TARGET_POSITIONS
                and state.accepted + len(orders) >= FILL_TARGET
                and not rescue):
            break
    return orders


# --- live cycle ---------------------------------------------------------------
def run_cycle(base: str, api_key: str, commit8: str, deadline: datetime,
              state: BotState, state_path: Path, dry_run: bool,
              instruments_cache: dict[str, Any]) -> None:
    now = utcnow()
    account = http_json(base.rstrip("/") + "/v1/account", api_key=api_key)
    equity = float(account.get("equity") or 0)
    if equity <= 0:
        raise RuntimeError("account equity unavailable")
    pos_doc = http_json(base.rstrip("/") + "/v1/positions", api_key=api_key)
    positions = [Position(str(p["symbol"]), float(p.get("qty") or 0),
                          str(p.get("qty") or "0"))
                 for p in pos_doc.get("items", [])]

    if time.time() - instruments_cache.get("at", 0) > 6 * 3600:
        try:
            instruments_cache["map"] = fetch_instruments(base, api_key)
            instruments_cache["at"] = time.time()
            log(f"instruments: {len(instruments_cache['map'])} tradable "
                f"prediction symbols")
        except Exception as exc:
            # The listed universe is small and specific; trading a symbol
            # that is not on it just earns refusals.  Skip the cycle.
            log(f"instruments fetch failed ({exc}); skipping cycle")
            return
    instruments: dict[str, float] = instruments_cache.get("map", {})
    if not instruments:
        log("no tradable prediction instruments listed; skipping cycle")
        return

    markets = fetch_gamma_markets()
    books = fetch_books(tokens_needed(markets, now, deadline))
    quotes, funnel = build_quotes(markets, books, instruments, now, deadline)
    strict = rank_candidates(quotes, deadline, relaxed=False)
    relaxed = rank_candidates(quotes, deadline, relaxed=True)
    seen = {c.quote.symbol for c in strict}
    candidates = strict + [c for c in relaxed if c.quote.symbol not in seen]
    log(f"equity={equity:.2f} positions={len(positions)} "
        f"accepted={state.accepted} funnel={funnel} "
        f"strict={len(strict)} relaxed={len(relaxed)}")

    orders = plan_orders(equity, positions, quotes, candidates, state,
                         now, deadline)
    if not orders:
        log("no orders this cycle")
        return
    quote_by_symbol = {q.symbol: q for q in quotes}
    for order in orders:
        state.seq += 1
        client_id = f"mf1.{commit8}.{state.seq}"
        payload: dict[str, Any] = {
            "client_order_id": client_id,
            "symbol": order.symbol,
            "asset_class": ASSET_CLASS,
            "side": order.side,
            "type": "market",
            "time_in_force": "gtc",
        }
        if order.side == "buy":
            payload["notional"] = f"{order.notional:.2f}"
        else:
            payload["qty"] = order.qty_text
        if dry_run:
            log(f"DRY {order.side} {order.symbol} "
                f"{payload.get('notional') or payload.get('qty')} "
                f"id={client_id} ({order.reason})")
            continue
        try:
            accepted = http_json(base.rstrip("/") + "/v1/orders",
                                 api_key=api_key, payload=payload)
        except Exception as exc:
            log(f"order refused {order.symbol}: {exc}")
            continue
        state.accepted += 1
        if order.side == "buy":
            qt = quote_by_symbol.get(order.symbol)
            prev = state.entries.get(order.symbol, {})
            state.entries[order.symbol] = {
                "entry_ask": order.price,
                "ends_at": qt.ends_at.date().isoformat() if qt else "",
                "event": qt.event if qt else order.symbol,
                "at": now.isoformat(),
                "target_notional": order.target_notional
                or prev.get("target_notional", 0),
                "tranches": int(prev.get("tranches") or 0) + 1,
            }
        else:
            state.entries.pop(order.symbol, None)
        receipt = accepted.get("receipt") or {}
        log(f"{order.side} {order.symbol} "
            f"{payload.get('notional') or payload.get('qty')} "
            f"id={client_id} order={receipt.get('order_id')} ({order.reason})")
    if not dry_run:
        state.save(state_path)


# --- mocked self-test (no network, no key) ------------------------------------
def self_test() -> int:
    now = datetime(2026, 12, 28, tzinfo=timezone.utc)
    deadline = datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc)
    assert calibrated(0.5) == 0.5
    assert 0.90 < calibrated(0.90) < 0.93
    assert calibrated(0.80) > calibrated(0.70) > 0.70
    assert kelly_cost_frac(0.915, 0.905) > 0
    assert kelly_cost_frac(0.90, 0.905) == 0.0

    markets, books, instruments = [], {}, {}
    themes = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot",
              "golf", "hotel", "india", "juliet", "kilo", "lima", "mike",
              "november", "oscar", "papa", "quebec", "romeo", "sierra",
              "tango", "uniform", "victor", "whiskey", "xray", "yankee",
              "zulu", "amber", "birch", "cedar", "dune", "ember", "flint",
              "grove", "harbor", "iris", "jade", "keel", "larch", "mesa",
              "north"]
    for i, name in enumerate(themes):
        slug = f"will-{name}-win-the-cup"
        token_yes, token_no = f"tok{i}y", f"tok{i}n"
        ask = 0.84 + (i % 10) * 0.01
        markets.append({
            "slug": slug, "active": True, "closed": False,
            "acceptingOrders": True, "umaResolutionStatus": None,
            "endDate": (now + timedelta(days=1 + i % 5)).isoformat(),
            "volume24hr": 50_000 + i * 1000, "liquidity": 80_000,
            "clobTokenIds": json.dumps([token_yes, token_no]),
            "outcomePrices": json.dumps([str(ask - 0.005),
                                         str(1 - ask + 0.005)]),
            "events": [{"slug": f"event-{name}"}],
        })
        books[token_yes] = (ask - 0.01, ask)
        books[token_no] = (1 - ask, 1 - ask + 0.01)
        instruments[contract_symbol(slug, "YES", token_yes)] = 5.0
    # A correlated duplicate event and an overpriced favourite must be skipped.
    markets.append(dict(markets[0], slug="will-alpha-win-by-two",
                        clobTokenIds=json.dumps(["tokdup", "tokdupn"])))
    books["tokdup"] = (0.88, 0.89)
    instruments[contract_symbol("will-alpha-win-by-two", "YES", "tokdup")] = 5.0

    quotes, funnel = build_quotes(markets, books, instruments, now, deadline)
    assert funnel["quoted"] >= 40, funnel
    candidates = rank_candidates(quotes, deadline)
    assert len(candidates) >= 24, len(candidates)
    state = BotState(seq=1_700_000_000)
    orders = plan_orders(100_000.0, [], quotes, candidates, state, now,
                         deadline)
    buys = [o for o in orders if o.side == "buy"]
    assert len(buys) >= 10, f"only {len(buys)} buys planned"
    assert all(o.notional <= 100_000 * MAX_POSITION_FRAC + 1 for o in buys)
    assert sum(o.notional for o in buys) <= 100_000 * MAX_EXPOSURE_FRAC + 1
    events = [next(q.event for q in quotes if q.symbol == o.symbol)
              for o in buys]
    assert len(events) == len(set(events)), "duplicate event planned"

    # Exit rules: bank a 0.982 bid, cut a 0.60 mid.
    held_q = quotes[0]
    exit_quotes = [Quote(held_q.symbol, held_q.slug, held_q.event, "YES",
                         0.982, 0.986, 50_000, 80_000, held_q.ends_at),
                   Quote("BROKEN_YES.POLYMARKET", "broken", "ev-broken",
                         "YES", 0.59, 0.61, 50_000, 80_000, held_q.ends_at)]
    exits = plan_orders(100_000.0,
                        [Position(held_q.symbol, 100.0, "100"),
                         Position("BROKEN_YES.POLYMARKET", 50.0, "50")],
                        exit_quotes, [], BotState(seq=1), now, deadline)
    sells = [o for o in exits if o.side == "sell"]
    assert len(sells) == 2 and all(o.qty_text for o in sells), sells

    # Scale-in: a held half-tranche still qualifying gets one top-up.
    top_state = BotState(seq=7, accepted=1, entries={
        candidates[0].quote.symbol: {
            "target_notional": 1000.0, "tranches": 1,
            "event": candidates[0].quote.event,
            "ends_at": candidates[0].quote.ends_at.date().isoformat()}})
    held_qty = 550.0 / candidates[0].quote.mid
    top_orders = plan_orders(
        100_000.0,
        [Position(candidates[0].quote.symbol, held_qty, str(held_qty))],
        quotes, candidates, top_state, now, deadline)
    top_ups = [o for o in top_orders
               if o.symbol == candidates[0].quote.symbol and o.side == "buy"]
    assert len(top_ups) == 1 and 300 < top_ups[0].notional < 600, top_ups

    # Tag format the race tape expects.
    assert re.fullmatch(r"mf1\.[0-9a-f]{8}\.\d+", "mf1.deadbeef.1700000001")
    print(f"self-test OK: funnel={funnel} candidates={len(candidates)} "
          f"buys={len(buys)} total_notional={sum(o.notional for o in buys):.2f} "
          f"max_notional={max(o.notional for o in buys):.2f} exits={len(sells)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()

    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not api_key:
        raise SystemExit("CT_API_KEY is required")
    if not COMMIT8_RE.match(commit8):
        raise SystemExit("RACE_COMMIT8 must be 8 hex chars of the submitted SHA")
    base = (os.environ.get("PREDICTED_API_URL", "").strip()
            or os.environ.get("CT_API_URL", "").strip()
            or "https://api.predicted.gg")
    deadline = parse_time(os.environ.get("RACE_END", "")
                          or "2027-01-02T23:47:00Z")
    assert deadline is not None
    dry_run = args.dry_run or os.environ.get("DRY_RUN") == "1"
    once = args.once or os.environ.get("ONCE") == "1"
    poll = max(60, int(os.environ.get("POLL_INTERVAL_SEC", "300")))
    state_path = Path(__file__).with_name("state.json")
    state = BotState.load(state_path)
    if state.seq < int(time.time()):
        state.seq = int(time.time())   # never reuse a client_order_id
    cache: dict[str, Any] = {}
    log(f"Calibrated Edge starting dry_run={dry_run} once={once} "
        f"commit8={commit8} deadline={deadline.isoformat()}")
    while True:
        try:
            run_cycle(base, api_key, commit8, deadline, state, state_path,
                      dry_run, cache)
        except Exception as exc:
            log(f"cycle error: {exc}")
        if once:
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main())
