"""Price history (candles) from tastytrade's DXLink feed.

tastytrade has no REST endpoint for price history: its charts, and its API,
get candles from DXLink, dxFeed's WebSocket protocol. This module opens one
connection, subscribes to ``Candle`` events for a batch of symbols from a start
time, collects each symbol's history snapshot, and closes.

Protocol, as tastytrade serves it (each step must wait for the server's reply
to the previous one — sending ahead gets "AUTH step missing"):

    GET /api-quote-tokens          → {token, dxlink-url}   (REST, ~24 h token)
    SETUP                          → AUTH_STATE UNAUTHORIZED
    AUTH {token}                   → AUTH_STATE AUTHORIZED
    CHANNEL_REQUEST FEED           → CHANNEL_OPENED
    FEED_SETUP + FEED_SUBSCRIPTION → FEED_DATA ...

A symbol's history arrives as a burst of Candle events; the one carrying the
SNAPSHOT_END (or SNAPSHOT_SNIP) flag ends it. A symbol the feed has no data
for — a renamed ticker such as SQ — sends nothing at all, not an error, so
each batch also stops after ``idle_timeout`` seconds without new data and the
silent symbols are reported missing. Measured: a year of daily bars for 58
symbols in ~0.6 s on one connection, closes matching yfinance to the cent.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

from websockets.sync.client import connect

SNAPSHOT_END, SNAPSHOT_SNIP, REMOVE_EVENT = 0x08, 0x10, 0x02
FIELDS = ["eventType", "eventSymbol", "time", "open", "high", "low", "close",
          "volume", "eventFlags"]
PERIODS = {"1d", "1m", "5m", "10m", "15m", "30m", "1h"}
BATCH = 100              # symbols subscribed at once
KEEPALIVE_EVERY = 30     # seconds; the server drops a connection silent for 60


class DXLinkError(RuntimeError):
    pass


def _is_num(x) -> bool:
    return isinstance(x, (int, float)) and x == x        # NaN != NaN


def fetch_candles(tc, symbols, start: datetime, period: str = "1d", *,
                  regular_hours: bool = True, batch: int = BATCH, idle_timeout: float = 3.0,
                  batch_timeout: float = 60.0, on_symbol=None,
                  stop_flag=None) -> dict[str, list[dict]]:
    """{symbol: [bar, ...]} oldest first, each bar {time (epoch ms), open, high,
    low, close, volume}, from ``start`` to now.

    ``tc`` is a core.tastytrade_client.TastyClient. ``period`` is 1d or an
    intraday interval (1m, 5m, 10m, 15m, 30m, 1h); intraday bars cover the
    regular session only unless ``regular_hours`` is False (dxFeed's
    ``tho=true``). A daily bar's time is midnight UTC of its trading date, so
    read its date in UTC — in Eastern time it lands on the evening before. Only symbols whose snapshot
    completed are returned; one that stays silent for ``idle_timeout`` seconds
    (no data, or an unknown symbol) is left out. ``on_symbol(sym, bars)`` is
    called as each symbol completes; ``stop_flag()`` returning True ends the
    fetch early, keeping what has completed.
    """
    if period not in PERIODS:
        raise ValueError(f"period {period!r}: use one of {sorted(PERIODS)}")
    symbols = list(dict.fromkeys(symbols))
    if not symbols:
        return {}
    qt = tc._get("/api-quote-tokens").get("data", {})
    if not qt.get("token") or not qt.get("dxlink-url"):
        raise DXLinkError("tastytrade returned no streaming token")
    from_ms = int(start.replace(tzinfo=start.tzinfo or timezone.utc).timestamp() * 1000)
    out: dict[str, list[dict]] = {}

    with connect(qt["dxlink-url"], open_timeout=15, max_size=None) as ws:
        last_sent = [time.monotonic()]

        def send(msg):
            ws.send(json.dumps(msg))
            last_sent[0] = time.monotonic()

        def recv(timeout):
            if time.monotonic() - last_sent[0] > KEEPALIVE_EVERY:
                send({"type": "KEEPALIVE", "channel": 0})
            return json.loads(ws.recv(timeout=timeout))

        def wait_for(pred, what, limit=15.0):
            end = time.monotonic() + limit
            while time.monotonic() < end:
                m = recv(max(0.1, end - time.monotonic()))
                if m.get("type") == "ERROR":
                    raise DXLinkError(f"{m.get('error')}: {m.get('message')}")
                if pred(m):
                    return m
            raise DXLinkError(f"timed out waiting for {what}")

        send({"type": "SETUP", "channel": 0, "version": "0.1-lso-tools",
              "keepaliveTimeout": 60, "acceptKeepaliveTimeout": 60})
        wait_for(lambda m: m.get("type") == "AUTH_STATE", "the server's AUTH_STATE")
        send({"type": "AUTH", "channel": 0, "token": qt["token"]})
        wait_for(lambda m: m.get("type") == "AUTH_STATE" and m.get("state") == "AUTHORIZED",
                 "authorization")
        send({"type": "CHANNEL_REQUEST", "channel": 1, "service": "FEED",
              "parameters": {"contract": "AUTO"}})
        wait_for(lambda m: m.get("type") == "CHANNEL_OPENED", "the feed channel")
        send({"type": "FEED_SETUP", "channel": 1, "acceptAggregationPeriod": 0.1,
              "acceptDataFormat": "FULL", "acceptEventFields": {"Candle": FIELDS}})

        for i in range(0, len(symbols), batch):
            if stop_flag and stop_flag():
                break
            chunk = symbols[i:i + batch]
            attrs = period + (",tho=true" if regular_hours and period != "1d" else "")
            subs = [{"type": "Candle", "symbol": f"{s}{{={attrs}}}", "fromTime": from_ms}
                    for s in chunk]
            bars: dict[str, dict] = {s: {} for s in chunk}
            pending = set(chunk)
            send({"type": "FEED_SUBSCRIPTION", "channel": 1, "add": subs})
            began = last_data = time.monotonic()
            while pending:
                now = time.monotonic()
                if (now - last_data > idle_timeout or now - began > batch_timeout
                        or (stop_flag and stop_flag())):
                    break
                try:
                    m = recv(min(1.0, idle_timeout))
                except TimeoutError:
                    continue
                if m.get("type") == "ERROR":
                    raise DXLinkError(f"{m.get('error')}: {m.get('message')}")
                if m.get("type") != "FEED_DATA":
                    continue
                last_data = time.monotonic()
                for ev in m.get("data", []):
                    sym = str(ev.get("eventSymbol", "")).split("{", 1)[0]
                    if sym not in pending:
                        continue
                    flags = ev.get("eventFlags") or 0
                    if not flags & REMOVE_EVENT and _is_num(ev.get("close")) and _is_num(ev.get("time")):
                        bars[sym][ev["time"]] = {
                            "time": int(ev["time"]),
                            "open": ev.get("open"), "high": ev.get("high"),
                            "low": ev.get("low"), "close": ev["close"],
                            "volume": ev.get("volume") if _is_num(ev.get("volume")) else None,
                        }
                    if flags & (SNAPSHOT_END | SNAPSHOT_SNIP):
                        pending.discard(sym)
                        series = sorted(bars[sym].values(), key=lambda b: b["time"])
                        if series:
                            out[sym] = series
                            if on_symbol:
                                on_symbol(sym, series)
            send({"type": "FEED_SUBSCRIPTION", "channel": 1, "remove": subs})
    return out
