"""ALGO2 market maker - competition4 = competition3 + ONE change (experiment 2):
the heavy side backs off 1c per 5,000 shares held instead of per 10,000.

competition3 notes:

Experiment 1 (one change only): after cancelling orders that fell behind the
best price, wait until RIT confirms they are gone (max 0.5 s), re-read the
position, and re-quote that side in the SAME loop. competition1 left the side
empty until the next loop. Pricing, sizes, inventory back-off: unchanged.

Original competition1 notes:

Copies the style of the top trader seen in the order book (king):
  1. Last 10 s -> cancel everything, flatten with MARKET orders, stop.
  2. BUY orders sit AT the best bid, SELL orders AT the best ask (we join the
     queue there instead of quoting 2c away from the mid).
  3. Each side stacks 5,000-share orders at that one price until the room is
     used: open buys <= 25,000 - position, open sells <= 25,000 + position,
     so the position limit can never be breached.
  4. Inventory control: the side that would add to the position steps back
     1c for every 10,000 shares held; the room cap shrinks it as well.
  5. An order is kept while it is at most 1c behind the best price;
     otherwise it is cancelled and re-placed at the new best price.
"""

import csv
import json
import os
import time
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

URL = "http://localhost:9999/v1"
API_KEY = "fu"
TICKER = "ALGO"

# Case rules
MAX_ORDER = 5_000          # shares per order
MAX_POSITION = 25_000      # gross/net limit
TARGET_GROSS = 15_000      # minimum gross fills to report against
CASE_SECONDS = 300
FLATTEN_SECONDS = 10       # start closing out when this many seconds remain
RUN_EVERY_ROUND = True     # after a round ends, wait for the next one automatically
WAIT_CHECK_SECONDS = 0.5   # how often to check whether RIT has started

# Strategy settings (all prices in cents)
LEVEL_SIZE = 5_000         # shares per order (max order size)
MIN_ORDER = 1_000          # don't bother sending smaller leftovers
JOIN_TOLERANCE_CENTS = 1   # keep an order if it is at most 1c behind the best price
BACKOFF_PER = 5_000        # EXPERIMENT 2: heavy side steps back 1c per 5,000 shares (was 10,000)
POLL_SECONDS = 0.2
REQUEST_TIMEOUT = 5        # seconds to wait for RIT to answer one request
START_RATE_GUESS = 10      # orders/sec assumed until the speed bump is discovered (case range: 1-10)

# Data recording (does not affect trading)
RECORD_DATA = True         # save CSV files for each round
RECORD_EVERY = 1.0         # seconds between market snapshots
DATA_FOLDER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "algo2_data")


class RateLimited(Exception):
    """RIT said 'too many requests'; args[0] is how long to wait."""


def api(method, path, **params):
    query = "?" + urlencode(params) if params else ""
    request = Request(URL + path + query, method=method,
                      headers={"X-API-Key": API_KEY.strip()})
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            return json.load(response)
    except HTTPError as exc:
        body = exc.read(500).decode("utf-8", errors="replace")
        if exc.code == 429:
            wait = 0.5
            try:
                wait = float(json.loads(body).get("wait", wait))
            except (ValueError, AttributeError):
                try:
                    wait = float(exc.headers.get("Retry-After", wait))
                except (TypeError, ValueError):
                    pass
            raise RateLimited(wait) from exc
        raise RuntimeError(f"{method} {path}{query}: HTTP {exc.code} {body}") from exc
    except URLError as exc:
        raise RuntimeError(f"{method} {path}{query}: {exc.reason}") from exc
    except (TimeoutError, OSError, ValueError) as exc:     # read timeout, dropped connection, bad JSON
        raise RuntimeError(f"{method} {path}{query}: {type(exc).__name__} {exc}") from exc


def call(method, path, **params):
    """Send a request as fast as RIT allows: on 429, wait exactly as long as
    RIT asks, then retry. This finds the real order-rate limit automatically."""
    while True:
        try:
            return api(method, path, **params)
        except RateLimited as exc:
            time.sleep(exc.args[0])


def cents(price):
    return round(float(price) * 100)


def get_case():
    return call("GET", "/case")


def get_security():
    return call("GET", "/securities", ticker=TICKER)[0]


def get_order(order_id):
    return call("GET", f"/orders/{order_id}")


def open_algo_orders():
    return [o for o in call("GET", "/orders", status="OPEN") if o["ticker"] == TICKER]


class SpeedBump:
    """Dynamic speed bump (course method): discover the orders/sec limit by
    hitting it once, then wait 1/limit - transaction_time between orders."""

    def __init__(self):
        self.limit = START_RATE_GUESS     # current estimate, orders per second
        self.found = False
        self.last_post = 0.0
        self.recent = []                  # times of accepted orders in the last second

    def wait(self):
        gap = 1.0 / self.limit - (time.monotonic() - self.last_post)
        if gap > 0:
            time.sleep(gap)

    def accepted(self):
        now = time.monotonic()
        self.last_post = now
        self.recent = [t for t in self.recent if now - t < 1.0] + [now]

    def hit_limit(self, wait):
        now = time.monotonic()
        seen = len([t for t in self.recent if now - t < 1.0])
        new_limit = max(1, min(self.limit - 1, seen) if self.found else seen)
        if new_limit != self.limit or not self.found:
            print(f"Speed bump: about {new_limit} orders/sec "
                  f"(RIT asked to wait {wait:.2f}s)", flush=True)
        self.limit, self.found = new_limit, True
        time.sleep(wait)


BUMP = SpeedBump()


def post_order(paced=True, **params):
    """Send one order, paced by the speed bump. Raises RateLimited after
    recording it, so the caller can re-read the market before retrying."""
    if paced:
        BUMP.wait()
    try:
        order = api("POST", "/orders", ticker=TICKER, **params)
    except RateLimited as exc:
        BUMP.hit_limit(exc.args[0])
        raise
    BUMP.accepted()
    return order


def update_fill(fills, order_id):
    """Record how much of one of our orders filled. RIT sometimes answers
    404 ORDER_NOT_FOUND for an order that just closed; that only affects the
    gross-volume counter, so it is skipped quietly instead of costing a loop."""
    try:
        fills[order_id] = int(get_order(order_id)["quantity_filled"])
    except RuntimeError as exc:
        if "404" not in str(exc):
            raise


def log_error(tick, exc):
    msg = f"{datetime.now():%H:%M:%S} tick {tick}: {type(exc).__name__}: {exc}"
    print("Error (still trading): " + msg, flush=True)
    try:
        os.makedirs(DATA_FOLDER, exist_ok=True)
        with open(os.path.join(DATA_FOLDER, "errors.log"), "a") as f:
            f.write(msg + "\n")
    except OSError:
        pass


def cancel_all_algo():
    """Cancel every working ALGO order in one request."""
    call("POST", "/commands/cancel", ticker=TICKER)


def submit(fills, action, quantity, price_cents=None):
    params = dict(ticker=TICKER, action=action, quantity=quantity, type="MARKET")
    if price_cents is not None:
        params.update(type="LIMIT", price=f"{price_cents / 100:.2f}")
    params.pop("ticker")
    while True:
        try:
            order = post_order(**params)
            break
        except RateLimited:
            continue
    fills[order["order_id"]] = int(order.get("quantity_filled", 0))
    return order["order_id"]


def submit_passive(fills, action, own_other=None):
    """Send one LIMIT quote priced from the book as it is right now.

    The book is read again just before sending, and again after every
    rate-limit wait, so the order can never cross the other side and turn
    into an active (taker) fill.  own_other is the price of our own quote on
    the other side (if any); this quote stays at least 1c away from it.
    Returns (order_id, price, qty, inventory);
    order_id is None when this side has no room under the position limit."""
    while True:
        security = get_security()
        inventory = int(security["position"])
        bid, ask = make_quotes(security, inventory)
        if action == "BUY":
            price, qty = bid, min(MAX_ORDER, MAX_POSITION - inventory)
        else:
            price, qty = ask, min(MAX_ORDER, MAX_POSITION + inventory)
        if own_other is not None:
            price = min(price, own_other - 1) if action == "BUY" else max(price, own_other + 1)
        if qty <= 0:
            return None, price, 0, inventory
        try:
            order = api("POST", "/orders", ticker=TICKER, type="LIMIT", action=action,
                        quantity=qty, price=f"{price / 100:.2f}")
        except RateLimited as exc:
            time.sleep(exc.args[0])       # wait, then re-read the book and re-price
            continue
        fills[order["order_id"]] = int(order.get("quantity_filled", 0))
        return order["order_id"], price, qty, inventory


def cancel_and_confirm(fills, order_ids, timeout=2.0):
    """Cancel the given orders and wait until none of them is still OPEN."""
    if not order_ids:
        return
    call("POST", "/commands/cancel", ids=",".join(map(str, order_ids)))
    deadline = time.monotonic() + timeout
    remaining = list(order_ids)
    while remaining and time.monotonic() < deadline:
        still_open = []
        for order_id in remaining:
            order = get_order(order_id)
            fills[order_id] = int(order["quantity_filled"])
            if order["status"] == "OPEN":
                still_open.append(order_id)
        remaining = still_open
        if remaining:
            time.sleep(0.1)
    if remaining:
        print(f"Warning: orders {remaining} still open after cancel", flush=True)


def make_quotes(security, inventory):
    """Bid/ask prices in cents: LAST +/- spread, skewed against inventory,
    and kept passive so they rest in the book and earn the rebate."""
    last = cents(security["last"])
    skew = -int(inventory / 5_000) * SKEW_CENTS_PER_5000   # long -> lower, short -> higher
    bid = last + skew - HALF_SPREAD_CENTS
    ask = last + skew + HALF_SPREAD_CENTS
    best_bid, best_ask = cents(security["bid"]), cents(security["ask"])
    if best_ask > 0:
        bid = min(bid, best_ask - 1)     # never cross the best ask
    if best_bid > 0:
        ask = max(ask, best_bid + 1)     # never cross the best bid
    return bid, ask


def flatten(fills):
    """Last 10 seconds: cancel quotes, then MARKET orders (<= 5,000) to zero."""
    while True:
        try:
            cancel_all_algo()
            break
        except RuntimeError as exc:
            log_error("flatten", exc)
            time.sleep(0.3)
    while True:
        try:
            inventory = int(get_security()["position"])
            if inventory == 0 or get_case()["status"] != "ACTIVE":
                return
            action = "SELL" if inventory > 0 else "BUY"
            order_id = submit(fills, action, min(MAX_ORDER, abs(inventory)))
            time.sleep(0.2)
            update_fill(fills, order_id)
        except RuntimeError as exc:
            log_error("flatten", exc)
            time.sleep(0.3)


def wait_for_start():
    """Check RIT every 0.5 s until the case is ACTIVE. Keeps waiting while RIT
    is closed or between rounds; stops only if the API key is rejected."""
    print("Waiting for the ALGO2 case to start in RIT...", flush=True)
    while True:
        try:
            case = api("GET", "/case")
            if case["status"] == "ACTIVE" and case["tick"] < CASE_SECONDS - FLATTEN_SECONDS:
                print(f"RIT started (tick {case['tick']}). Trading.", flush=True)
                return
        except RateLimited as exc:
            time.sleep(exc.args[0])
            continue
        except RuntimeError as exc:
            if "HTTP 401" in str(exc):
                raise RuntimeError("API key rejected: check API_KEY.") from exc
            # RIT not open yet or not connected: keep waiting
        time.sleep(WAIT_CHECK_SECONDS)


def wait_for_round_end():
    while True:
        try:
            if api("GET", "/case")["status"] != "ACTIVE":
                return
        except (RuntimeError, RateLimited):
            return
        time.sleep(WAIT_CHECK_SECONDS)


class Recorder:
    """Saves market data for later analysis. Never stops trading: any error
    here is ignored. Files go to DATA_FOLDER, one set per round:
      *_snapshots.csv  every second: price, best bid/ask, book depth with
                       trader ids, your position and P&L
      *_tape.csv       every trade in the market (time and sales)
      *_history.csv    per-tick open/high/low/close
      *_my_orders.csv  every order you sent and how much filled
    """

    def __init__(self):
        self.on = RECORD_DATA
        self.last_snap = 0.0
        self.last_tape_id = 0
        if not self.on:
            return
        try:
            os.makedirs(DATA_FOLDER, exist_ok=True)
            self.prefix = os.path.join(DATA_FOLDER, datetime.now().strftime("round_%Y%m%d_%H%M%S"))
            self.snap_file = open(self.prefix + "_snapshots.csv", "w", newline="")
            self.snap = csv.writer(self.snap_file)
            self.snap.writerow(["time", "tick", "last", "bid", "bid_size", "ask", "ask_size",
                                "volume", "position", "realized", "unrealized", "nlv",
                                "bid_depth5", "ask_depth5", "bids_top5", "asks_top5"])
            self.tape_file = open(self.prefix + "_tape.csv", "w", newline="")
            self.tape = csv.writer(self.tape_file)
            self.tape.writerow(["id", "period", "tick", "price", "quantity"])
            print(f"Recording data to {self.prefix}_*.csv", flush=True)
        except OSError as exc:
            print(f"Data recording off: {exc}", flush=True)
            self.on = False

    @staticmethod
    def _levels(side):
        return "|".join(f"{o['price']}:{int(o['quantity'] - o.get('quantity_filled', 0))}:"
                        f"{o.get('trader_id', '')}" for o in side)

    def _read_tape(self):
        trades = api("GET", "/securities/tas", ticker=TICKER, after=self.last_tape_id)
        for t in sorted(trades, key=lambda t: t["id"]):
            if t["id"] > self.last_tape_id:
                self.tape.writerow([t["id"], t.get("period"), t["tick"], t["price"], t["quantity"]])
                self.last_tape_id = t["id"]

    def snapshot(self):
        if not self.on or time.monotonic() - self.last_snap < RECORD_EVERY:
            return
        self.last_snap = time.monotonic()
        try:
            case = api("GET", "/case")
            sec = api("GET", "/securities", ticker=TICKER)[0]
            book = api("GET", "/securities/book", ticker=TICKER, limit=5)
            nlv = api("GET", "/trader").get("nlv", "")
            bids, asks = book.get("bids", [])[:5], book.get("asks", [])[:5]
            depth = lambda side: sum(int(o["quantity"] - o.get("quantity_filled", 0)) for o in side)
            self.snap.writerow([
                datetime.now().strftime("%H:%M:%S.%f")[:-3], case["tick"], sec.get("last"),
                sec.get("bid"), sec.get("bid_size"), sec.get("ask"), sec.get("ask_size"),
                sec.get("volume"), sec.get("position"), sec.get("realized"),
                sec.get("unrealized"), nlv, depth(bids), depth(asks),
                self._levels(bids), self._levels(asks)])
            self._read_tape()
            self.snap_file.flush()
            self.tape_file.flush()
        except Exception:
            pass                                  # recording must never stop trading

    def finish(self, fills):
        if not self.on:
            return
        try:
            self._read_tape()
        except Exception:
            pass
        try:
            history = api("GET", "/securities/history", ticker=TICKER)
            with open(self.prefix + "_history.csv", "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["tick", "open", "high", "low", "close"])
                for h in sorted(history, key=lambda h: h["tick"]):
                    w.writerow([h["tick"], h["open"], h["high"], h["low"], h["close"]])
        except Exception:
            pass
        try:
            mine = {}
            for status in ("OPEN", "TRANSACTED", "CANCELLED"):
                for o in api("GET", "/orders", status=status):
                    if o["order_id"] in fills:
                        mine[o["order_id"]] = o
            with open(self.prefix + "_my_orders.csv", "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["order_id", "tick", "type", "action", "price", "quantity",
                            "quantity_filled", "vwap", "status"])
                for o in sorted(mine.values(), key=lambda o: o["order_id"]):
                    w.writerow([o["order_id"], o.get("tick"), o.get("type"), o.get("action"),
                                o.get("price"), o.get("quantity"), o.get("quantity_filled"),
                                o.get("vwap"), o.get("status")])
        except Exception:
            pass
        for f in (getattr(self, "snap_file", None), getattr(self, "tape_file", None)):
            try:
                f.close()
            except Exception:
                pass
        print(f"Data saved: {self.prefix}_*.csv", flush=True)


def join_price(side, best_bid, best_ask, inventory):
    """Join the best bid / best ask. The side that would add to inventory backs
    off 1c for every BACKOFF_PER shares held, so we stop piling up one way."""
    back = abs(inventory) // BACKOFF_PER
    if side == "BUY":
        p = best_bid - (back if inventory > 0 else 0)
        return min(p, best_ask - 1)
    p = best_ask + (back if inventory < 0 else 0)
    return max(p, best_bid + 1)


def remaining(order):
    return int(order["quantity"]) - int(order.get("quantity_filled", 0))


def run():
    if open_algo_orders():
        cancel_all_algo()                     # leftovers from a restart: start clean

    fills = {}            # order_id -> shares filled (our orders only)
    live = set()          # our order ids seen OPEN last loop
    last_report = None
    recorder = Recorder()

    tick = 0
    try:
        while True:
          try:
            recorder.snapshot()                       # data only; no effect on trading
            case = get_case()
            tick = case["tick"]
            loop_start = time.monotonic()
            if case["status"] != "ACTIVE":
                break
            if CASE_SECONDS - case["tick"] <= FLATTEN_SECONDS:
                flatten(fills)
                break

            security = get_security()
            inventory = int(security["position"])
            best_bid, best_ask = cents(security["bid"]), cents(security["ask"])
            if best_bid <= 0 or best_ask <= 0:
                time.sleep(POLL_SECONDS)
                continue

            mine = [o for o in open_algo_orders() if o["order_id"] in fills]
            for o in mine:
                fills[o["order_id"]] = int(o.get("quantity_filled", 0))
            now_open = {o["order_id"] for o in mine}
            for order_id in live - now_open:          # filled or cancelled since last loop
                update_fill(fills, order_id)
            live = now_open

            quoted = []
            try:
                for side in ("BUY", "SELL"):
                    room = MAX_POSITION - inventory if side == "BUY" else MAX_POSITION + inventory
                    target = join_price(side, best_bid, best_ask, inventory)
                    current = [o for o in mine if o["action"] == side]

                    # Cancel orders that fell behind the best price (or sit in front
                    # of the target after a back-off), plus extras above the room.
                    def behind(o):
                        p = cents(o["price"])
                        gap = target - p if side == "BUY" else p - target
                        return gap > JOIN_TOLERANCE_CENTS or gap < 0
                    stale = [o for o in current if behind(o)]
                    keep = [o for o in current if o not in stale]
                    while keep and sum(remaining(o) for o in keep) > room:
                        stale.append(keep.pop())
                    if stale:
                        stale_ids = {o["order_id"] for o in stale}
                        call("POST", "/commands/cancel", ids=",".join(map(str, stale_ids)))
                        quoted.append(f"{side} moved")
                        # EXPERIMENT 1 (fast): check ONCE right after the cancel.
                        # Gone -> re-quote now; still there -> next loop (as competition1).
                        still = [o for o in open_algo_orders() if o["order_id"] in fills]
                        if stale_ids & {o["order_id"] for o in still}:
                            continue
                        mine = still
                        inventory = int(get_security()["position"])
                        room = MAX_POSITION - inventory if side == "BUY" else MAX_POSITION + inventory
                        target = join_price(side, best_bid, best_ask, inventory)
                        keep = [o for o in mine if o["action"] == side and not behind(o)]
                        if sum(remaining(o) for o in keep) > room:
                            continue          # still over room: let next loop trim it

                    # Stack 5,000-share orders at the target until the side's room is full.
                    open_qty = sum(remaining(o) for o in keep)
                    price = target
                    while True:
                        qty = min(LEVEL_SIZE, room - open_qty)
                        if qty < MIN_ORDER:
                            break
                        if CASE_SECONDS - (tick + time.monotonic() - loop_start) <= FLATTEN_SECONDS:
                            break                 # flatten time: stop quoting, go flatten
                        # Speed bump first, THEN re-read the book, so the order never crosses.
                        BUMP.wait()
                        fresh = get_security()
                        fb, fa = cents(fresh["bid"]), cents(fresh["ask"])
                        if (side == "BUY" and fa > 0 and price >= fa) or \
                           (side == "SELL" and fb > 0 and price <= fb):
                            break                 # market moved onto our price; re-plan next loop
                        order = post_order(paced=False, type="LIMIT", action=side,
                                           quantity=qty, price=f"{price / 100:.2f}")
                        fills[order["order_id"]] = int(order.get("quantity_filled", 0))
                        live.add(order["order_id"])
                        open_qty += qty
                    quoted.append(f"{side} {price / 100:.2f} x {open_qty:,}")
            except RateLimited:
                pass                             # speed bump hit: re-read the market next loop

            gross = sum(fills.values())
            report = (gross // 5_000, inventory)
            if report != last_report:
                print(f"Tick {case['tick']:>3} | Gross {gross:,} | Position {inventory:+,} | "
                      f"v4 Bid/Ask {best_bid / 100:.2f}/{best_ask / 100:.2f} | Speed {BUMP.limit}/s | " + " | ".join(quoted), flush=True)
                last_report = report
            time.sleep(POLL_SECONDS)
          except (RuntimeError, KeyError, ValueError, TypeError) as exc:
            log_error(tick, exc)                  # one bad request must not stop the round
            time.sleep(0.3)
    finally:
        try:
            cancel_all_algo()
            time.sleep(0.3)
            inventory = int(get_security()["position"])
            gross = sum(fills.values())
            print(f"Final gross fills: {gross:,} | Position: {inventory:+,}")
            if inventory:
                print("Position is not flat: check ALGO in RIT.")
        except RuntimeError as exc:
            print(f"Could not verify final state: {exc}")
        recorder.finish(fills)


def main():
    if not API_KEY.strip() or API_KEY == "YOUR API KEY HERE":
        print("Set API_KEY at the top of the file before running.")
        return 1
    try:
        while True:
            wait_for_start()
            try:
                run()
            except RuntimeError as exc:
                if "API key" in str(exc):
                    raise
                log_error("start", exc)
            if not RUN_EVERY_ROUND:
                return 0
            wait_for_round_end()
            print("Round finished. Press Ctrl+C to quit.\n", flush=True)
    except (RuntimeError, KeyboardInterrupt) as exc:
        print(f"Stopped: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
