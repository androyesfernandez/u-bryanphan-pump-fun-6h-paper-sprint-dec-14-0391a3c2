"""Pump.fun 6h paper sprint bot.

Two-tier momentum strategy on fresh bonding-curve launches:

* Tier A (conviction): young curves (<=1800 slots) that already pulled
  18-70 SOL of real reserves from at least 6 distinct buyers, with almost
  no selling, no creator dump, no single dominant buyer, price holding
  near its peak and still rising versus ~100 slots ago. Stake up to
  0.45 SOL (capped by the 1%-of-real-reserves max buy).
* Tier B (filler): tiny 0.02 SOL roundtrips on reasonably healthy curves,
  paced so total entries (tier A + tier B filled, plus in-flight buys)
  track a target that grows over the sprint
  (10 + elapsed_slots/3000 from the first batch). At most 2 tier-B
  positions at once and always 2 position slots kept free for tier A.

Every position exits on a hard stop, a trailing stop after a decent run,
a take-profit, stagnation, or a max-hold timeout. A mint is entered at
most once, ever: "entered" is marked as soon as a buy order is sent, so
a rejected order is never retried. Entry candidates are only mints with
a TradeEvent/CreateEvent in the current batch whose CreateEvent was
actually observed (seen_create): a mint first seen via a trade may
predate the window, leaving its buy/sell/creator history incomplete.
Tier-A age is measured from the slot that CreateEvent was received in.
The bot is fully deterministic: no clock, no randomness, and candidates
are processed in sorted order.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot

LAMPORTS_PER_SOL = 1_000_000_000

MAX_POSITIONS = 5
MAX_ORDERS_PER_BATCH = 16

# Tier A entry filters.
TIER_A_MAX_AGE_SLOTS = 1800
TIER_A_MIN_REAL_SOL = 18.0
TIER_A_MAX_REAL_SOL = 70.0
TIER_A_MIN_UNIQUE_BUYERS = 6
TIER_A_MAX_SELL_RATIO = 0.10
TIER_A_MAX_TOP_BUYER_RATIO = 0.45
TIER_A_MIN_PEAK_RATIO = 0.90
TIER_A_MIN_MOMENTUM_100 = 1.03
TIER_A_STAKE_LAMPORTS = 450_000_000  # 0.45 SOL cap
TIER_A_MIN_STAKE_LAMPORTS = 50_000_000  # 0.05 SOL floor
TIER_A_SLIPPAGE_BPS = 300

# Tier B filler filters.
TIER_B_MIN_REAL_SOL = 8.0
TIER_B_MAX_REAL_SOL = 60.0
TIER_B_MIN_UNIQUE_BUYERS = 6
TIER_B_MAX_SELL_RATIO = 0.40
TIER_B_MIN_PEAK_RATIO = 0.85
TIER_B_STAKE_LAMPORTS = 20_000_000  # 0.02 SOL
TIER_B_MIN_STAKE_LAMPORTS = 20_000_000  # filler is exactly 0.02 SOL
TIER_B_SLIPPAGE_BPS = 500
TIER_B_MAX_OPEN = 2
TIER_B_RESERVED_SLOTS = 2  # position slots always kept free for tier A
TIER_B_BASE_ROUNDTRIPS = 10
TIER_B_ROUNDTRIPS_PER_SLOTS = 3000

# Exit rules (shared by both tiers).
SELL_SLIPPAGE_BPS = 4000
TAKE_PROFIT_SELL_SLIPPAGE_BPS = 2500
HARD_STOP_RATIO = 0.92
TRAILING_ARM_RATIO = 1.08
TRAILING_STOP_RATIO = 0.93
TAKE_PROFIT_RATIO = 1.25
STAGNATION_SLOTS = 450
STAGNATION_PEAK_RATIO = 1.15  # exit at 450 slots if peak never reached 1.15x
MAX_HOLD_SLOTS = 750

HISTORY_KEEP_SLOTS = 400
HISTORY_MAX_POINTS = 600
STATS_STALE_SLOTS = 6000
# An intended buy that has not filled (and is no longer pending) after this
# long is treated as rejected: it stops blocking position slots, but the
# mint stays "entered" forever and is never retried.
INTENDED_EXPIRY_SLOTS = 50
INTENDED_EXPIRY_BATCHES = 2


def field(obj, name, default=None):
    """Read `name` from a dict or an object, whichever the SDK hands us."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def call_or(state, name, default, *args):
    fn = getattr(state, name, None)
    if callable(fn):
        try:
            value = fn(*args)
        except Exception:
            return default
        return default if value is None else value
    return default


def curve_price(curve):
    """Spot price in lamports per token from virtual reserves."""
    if curve is None:
        return None
    virtual_token = field(curve, "virtual_token_reserves", 0) or 0
    virtual_quote = field(curve, "virtual_quote_reserves", 0) or 0
    if virtual_token <= 0 or virtual_quote <= 0:
        return None
    return virtual_quote / virtual_token


def sol_amount_lamports(raw):
    """TradeEvent sol_amount arrives as a string; normalize to lamports."""
    if raw is None:
        return 0
    if isinstance(raw, (int, float)):
        return int(raw)
    text = str(raw).strip()
    if not text:
        return 0
    try:
        if "." in text:
            return int(float(text) * LAMPORTS_PER_SOL)
        return int(text)
    except ValueError:
        return 0


class MintStats:
    __slots__ = (
        "creator",
        "first_slot",
        "last_slot",
        "peak_price",
        "history",
        "buy_vol",
        "sell_vol",
        "buyer_vol",
        "creator_sold",
        "complete",
        "seen_create",
        "create_slot",
    )

    def __init__(self, slot):
        self.creator = None
        self.seen_create = False
        self.create_slot = None
        self.first_slot = slot
        self.last_slot = slot
        self.peak_price = 0.0
        self.history = []  # list of (slot, price), oldest first
        self.buy_vol = 0
        self.sell_vol = 0
        self.buyer_vol = {}
        self.creator_sold = False
        self.complete = False

    @property
    def unique_buyers(self):
        return len(self.buyer_vol)

    @property
    def top_buyer_ratio(self):
        if self.buy_vol <= 0 or not self.buyer_vol:
            return 0.0
        return max(self.buyer_vol.values()) / self.buy_vol

    def record_price(self, slot, price):
        if price is None or price <= 0:
            return
        if price > self.peak_price:
            self.peak_price = price
        if self.history and self.history[-1][0] == slot:
            self.history[-1] = (slot, price)
        elif not self.history or self.history[-1][1] != price:
            self.history.append((slot, price))
        cutoff = slot - HISTORY_KEEP_SLOTS
        while self.history and self.history[0][0] < cutoff:
            self.history.pop(0)
        if len(self.history) > HISTORY_MAX_POINTS:
            del self.history[: len(self.history) - HISTORY_MAX_POINTS]

    def reference_price(self, slot, slots_ago=100):
        """Price roughly `slots_ago` slots before `slot`, or None.

        Picks the observed point nearest the target slot. A curve younger
        than the lookback therefore compares against its earliest observed
        price (a fast launch that already pulled 18+ SOL is well above
        that), instead of being rejected for missing history. Only a mint
        whose entire history is a few slots old has no reference yet.
        """
        target = slot - slots_ago
        best = None
        best_slot = None
        best_dist = None
        for hist_slot, hist_price in self.history:
            if hist_slot >= slot:
                break
            dist = abs(hist_slot - target)
            if best_dist is None or dist <= best_dist:
                best = hist_price
                best_slot = hist_slot
                best_dist = dist
        if best is None or best_slot > slot - 10:
            return None
        return best


class Strategy:
    def __init__(self):
        self.stats = {}  # mint -> MintStats, insertion ordered
        self.entered = set()  # mints a buy was ever sent for (no retry)
        self.last_tier = {}  # mint -> tier of the most recent buy order
        self.intended = {}  # mint -> entry info for buys not yet filled
        self.positions_info = {}  # mint -> entry info for open positions
        self.prev_position_mints = set()
        self.roundtrips_done = 0
        self.entries_filled = 0  # tier A+B entries that filled, ever
        self.batch_index = 0
        self.first_batch_slot = None

    # -- state helpers ----------------------------------------------------

    def pending_mints(self, state, side):
        """Mints with a pending order on `side`, per the SDK state."""
        pending = field(state, "pending", None) or {}
        mints = set()
        if isinstance(pending, dict):
            # state.pending maps client_id -> PendingOrder(order={side,
            # mint, ...}, seq, decided_slot); the key is a client_id, not
            # a mint, and side/mint live on value.order.
            for value in pending.values():
                order = field(value, "order", None)
                if order is None:
                    order = value
                value_side = field(order, "side", None)
                if value_side is not None and value_side != side:
                    continue
                value_mint = field(order, "mint", None)
                if value_mint:
                    mints.add(value_mint)
        return mints

    def committed_count(self, state, positions):
        # Open positions plus our own in-flight buys. Counting it ourselves
        # avoids double-blocking on SDK-side reservations (e.g. a position
        # with a pending sell still occupying a slot we already count).
        in_flight = sum(1 for mint in self.intended if mint not in positions)
        return len(positions) + in_flight

    def free_cash(self, state):
        cash = call_or(state, "free_cash_lamports", None)
        if cash is None:
            cash = field(state, "cash", 0) or 0
        return int(cash)

    def tx_fee(self, state):
        return int(call_or(state, "tx_fee_lamports", 5000))

    def max_buy(self, state, mint, curve):
        cap = call_or(state, "max_buy_lamports", None, mint)
        if cap is None:
            real = field(curve, "real_quote_reserves", 0) or 0
            cap = int(real * 0.01)
        return int(cap)

    # -- event ingestion --------------------------------------------------

    def ingest(self, state, batch, slot):
        curves = field(state, "curves", {}) or {}
        touched = []
        touched_set = set()
        for event in batch.get("events", []) or []:
            if not isinstance(event, dict):
                continue
            mint = event.get("mint")
            if not mint:
                continue
            kind = event.get("event") or event.get("type") or event.get("kind") or ""
            stats = self.stats.get(mint)
            if stats is None:
                stats = MintStats(slot)
                self.stats[mint] = stats
            stats.last_slot = slot
            creator = event.get("creator")
            if creator and not stats.creator:
                stats.creator = creator
            if kind == "CreateEvent":
                stats.seen_create = True
                if stats.create_slot is None:
                    stats.create_slot = slot
                if not stats.creator:
                    stats.creator = event.get("user")
            elif kind == "CompleteEvent":
                stats.complete = True
            elif kind == "TradeEvent":
                amount = sol_amount_lamports(event.get("sol_amount"))
                user = event.get("user")
                if event.get("is_buy"):
                    stats.buy_vol += amount
                    if user:
                        stats.buyer_vol[user] = stats.buyer_vol.get(user, 0) + amount
                else:
                    stats.sell_vol += amount
                    known_creator = stats.creator or creator
                    if user and known_creator and user == known_creator:
                        stats.creator_sold = True
            # Only mints that actually traded or were created in this
            # batch are entry candidates (and get peak/history updates).
            if kind in ("TradeEvent", "CreateEvent") and mint not in touched_set:
                touched_set.add(mint)
                touched.append(mint)
        for mint in touched:
            self.stats[mint].record_price(slot, curve_price(curves.get(mint)))
        return touched

    def prune_stats(self, slot, positions):
        stale = [
            mint
            for mint, stats in self.stats.items()
            if mint not in positions
            and mint not in self.intended
            and slot - stats.last_slot > STATS_STALE_SLOTS
        ]
        for mint in stale:
            del self.stats[mint]

    # -- position bookkeeping ---------------------------------------------

    def sync_positions(self, state, positions, slot):
        curves = field(state, "curves", {}) or {}
        current = set(positions.keys())
        # A position that vanished since last batch is a finished
        # roundtrip (its sell filled). This is safer than guessing the
        # exact fill-record format.
        for mint in self.prev_position_mints - current:
            if mint in self.positions_info or mint in self.intended:
                self.roundtrips_done += 1
            self.positions_info.pop(mint, None)
            self.intended.pop(mint, None)
        # An intended buy that never became a position and is no longer
        # pending was rejected (slippage, cash, curve limits). Expire it
        # so it stops blocking position/tier-B slots forever; the mint
        # stays "entered" and is never retried.
        pending_buys = self.pending_mints(state, "buy")
        for mint in list(self.intended):
            if mint in current or mint in pending_buys:
                continue
            info = self.intended[mint]
            if (
                slot - info["entry_slot"] >= INTENDED_EXPIRY_SLOTS
                and self.batch_index - info.get("batch_index", 0)
                >= INTENDED_EXPIRY_BATCHES
            ):
                del self.intended[mint]
        for mint in sorted(current):
            if mint in self.positions_info:
                continue
            intended = self.intended.pop(mint, None)
            tier = (
                intended["tier"]
                if intended is not None
                else self.last_tier.get(mint, "A")
            )
            # A newly-seen position is a filled entry (tier A or B);
            # count it toward the total-entries pacing target. The mint
            # was already marked entered when the buy was sent.
            self.entries_filled += 1
            self.entered.add(mint)
            # Entry price from the actual fill (cost / tokens), not the
            # pre-trade signal price: stops, trailing and TP are all
            # ratios of what we really paid.
            position = positions[mint]
            token_amount = field(position, "token_amount", 0) or 0
            cost = field(position, "cost_lamports", 0) or 0
            if token_amount > 0 and cost > 0:
                entry_price = cost / token_amount
            elif intended is not None:
                entry_price = intended["entry_price"]
            else:
                entry_price = curve_price(curves.get(mint)) or 0.0
            price_now = curve_price(curves.get(mint)) or 0.0
            self.positions_info[mint] = {
                "entry_price": entry_price,
                "peak": max(entry_price, price_now),
                "entry_slot": slot,
                "tier": tier,
            }
        # Track the post-entry peak for the trailing stop.
        for mint, info in self.positions_info.items():
            price = curve_price(curves.get(mint))
            if price is not None and price > info["peak"]:
                info["peak"] = price
            stats = self.stats.get(mint)
            if stats is not None:
                stats.record_price(slot, price)
        self.prev_position_mints = current

    def tier_b_open_count(self, positions):
        count = 0
        for mint, info in self.positions_info.items():
            if mint in positions and info["tier"] == "B":
                count += 1
        for mint, info in self.intended.items():
            if mint not in positions and info["tier"] == "B":
                count += 1
        return count

    # -- exits --------------------------------------------------------------

    def exit_orders(self, state, positions, slot):
        curves = field(state, "curves", {}) or {}
        pending_sells = self.pending_mints(state, "sell")
        orders = []
        for mint in sorted(positions.keys()):
            if len(orders) >= MAX_ORDERS_PER_BATCH:
                break
            info = self.positions_info.get(mint)
            if info is None:
                continue
            token_amount = field(positions[mint], "token_amount", 0) or 0
            if token_amount <= 0:
                continue
            if mint in pending_sells:
                continue
            entry_price = info["entry_price"]
            hold = slot - info["entry_slot"]
            price = curve_price(curves.get(mint))
            should_sell = False
            slippage = SELL_SLIPPAGE_BPS
            if hold >= MAX_HOLD_SLOTS:
                should_sell = True
            elif price is not None and entry_price > 0:
                if price <= HARD_STOP_RATIO * entry_price:
                    should_sell = True
                elif (
                    info["peak"] >= TRAILING_ARM_RATIO * entry_price
                    and price <= TRAILING_STOP_RATIO * info["peak"]
                ):
                    should_sell = True
                elif price >= TAKE_PROFIT_RATIO * entry_price:
                    should_sell = True
                    slippage = TAKE_PROFIT_SELL_SLIPPAGE_BPS
                elif (
                    hold >= STAGNATION_SLOTS
                    and info["peak"] < STAGNATION_PEAK_RATIO * entry_price
                ):
                    # Never really ran: free the slot at 450 slots instead
                    # of tying it up until the 750-slot max hold.
                    should_sell = True
            if should_sell:
                orders.append(
                    {
                        "side": "sell",
                        "mint": mint,
                        "token_amount": int(token_amount),
                        "max_slippage_bps": slippage,
                    }
                )
        return orders

    # -- entries ------------------------------------------------------------

    def tier_a_candidate(self, state, mint, curve, stats, slot, price):
        if not stats.seen_create or stats.create_slot is None:
            return None
        age = slot - int(stats.create_slot)
        if age < 0 or age > TIER_A_MAX_AGE_SLOTS:
            return None
        real_sol = (field(curve, "real_quote_reserves", 0) or 0) / LAMPORTS_PER_SOL
        if real_sol < TIER_A_MIN_REAL_SOL or real_sol > TIER_A_MAX_REAL_SOL:
            return None
        if stats.unique_buyers < TIER_A_MIN_UNIQUE_BUYERS:
            return None
        if stats.buy_vol <= 0 or stats.sell_vol > TIER_A_MAX_SELL_RATIO * stats.buy_vol:
            return None
        if stats.creator_sold:
            return None
        if stats.top_buyer_ratio > TIER_A_MAX_TOP_BUYER_RATIO:
            return None
        if stats.peak_price <= 0 or price < TIER_A_MIN_PEAK_RATIO * stats.peak_price:
            return None
        reference = stats.reference_price(slot, 100)
        if reference is None or reference <= 0:
            return None
        if price < TIER_A_MIN_MOMENTUM_100 * reference:
            return None
        stake = min(self.max_buy(state, mint, curve), TIER_A_STAKE_LAMPORTS)
        if stake < TIER_A_MIN_STAKE_LAMPORTS:
            return None
        return stake

    def tier_b_candidate(self, state, mint, curve, stats, slot, price):
        if not stats.seen_create:
            return None
        real_sol = (field(curve, "real_quote_reserves", 0) or 0) / LAMPORTS_PER_SOL
        if real_sol < TIER_B_MIN_REAL_SOL or real_sol > TIER_B_MAX_REAL_SOL:
            return None
        if stats.unique_buyers < TIER_B_MIN_UNIQUE_BUYERS:
            return None
        if stats.buy_vol <= 0 or stats.sell_vol > TIER_B_MAX_SELL_RATIO * stats.buy_vol:
            return None
        if stats.creator_sold:
            return None
        if stats.peak_price <= 0 or price < TIER_B_MIN_PEAK_RATIO * stats.peak_price:
            return None
        stake = min(self.max_buy(state, mint, curve), TIER_B_STAKE_LAMPORTS)
        if stake < TIER_B_MIN_STAKE_LAMPORTS:
            return None
        return stake

    def entry_orders(self, state, positions, slot, order_budget, touched):
        curves = field(state, "curves", {}) or {}
        committed = self.committed_count(state, positions)
        cash = self.free_cash(state)
        fee = self.tx_fee(state)
        elapsed = (
            max(0, slot - self.first_batch_slot)
            if self.first_batch_slot is not None
            else 0
        )
        # Pacing targets TOTAL entries: every filled buy (tier A + B)
        # plus in-flight buys. Filler only tops up while that total is
        # below the target; tier-A entries consume the same budget.
        desired_entries = (
            TIER_B_BASE_ROUNDTRIPS + elapsed // TIER_B_ROUNDTRIPS_PER_SLOTS
        )
        total_entries = self.entries_filled + sum(
            1 for mint in self.intended if mint not in positions
        )
        pending_buys = self.pending_mints(state, "buy")

        # Refresh peak/history for mints touched in this batch (open
        # positions are refreshed in sync_positions).
        for mint in touched:
            stats = self.stats.get(mint)
            curve = curves.get(mint)
            if stats is not None and curve is not None:
                stats.record_price(slot, curve_price(curve))

        tier_a = []
        tier_b = []
        for mint in touched:
            stats = self.stats.get(mint)
            if stats is None:
                continue
            if mint in self.entered or mint in positions or mint in self.intended:
                continue
            if mint in pending_buys:
                continue
            curve = curves.get(mint)
            if curve is None or stats.complete:
                continue
            if field(curve, "complete", False):
                continue
            price = curve_price(curve)
            if price is None:
                continue
            stake_a = self.tier_a_candidate(state, mint, curve, stats, slot, price)
            if stake_a is not None:
                tier_a.append((mint, stake_a, price, stats))
                continue
            stake_b = self.tier_b_candidate(state, mint, curve, stats, slot, price)
            if stake_b is not None:
                tier_b.append((mint, stake_b, price, stats))

        # Best first: most distinct buyers, then most buy volume, then
        # mint address as a deterministic tie-break.
        quality = lambda item: (-item[3].unique_buyers, -item[3].buy_vol, item[0])
        tier_a.sort(key=quality)
        tier_b.sort(key=quality)

        orders = []
        for mint, stake, price, _stats in tier_a:
            if len(orders) >= order_budget or committed >= MAX_POSITIONS:
                break
            if cash < stake + fee:
                continue
            orders.append(
                {
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": int(stake),
                    "max_slippage_bps": TIER_A_SLIPPAGE_BPS,
                }
            )
            # "Entered" the moment the buy is sent: filled or rejected,
            # this mint is never tried again.
            self.entered.add(mint)
            self.last_tier[mint] = "A"
            self.intended[mint] = {
                "entry_price": price,
                "peak": price,
                "entry_slot": slot,
                "batch_index": self.batch_index,
                "tier": "A",
            }
            committed += 1
            total_entries += 1  # in-flight tier-A buy counts for pacing
            cash -= stake + fee

        tier_b_open = self.tier_b_open_count(positions)
        for mint, stake, price, _stats in tier_b:
            if len(orders) >= order_budget:
                break
            # Always keep slots free for a tier-A setup, cap concurrent
            # filler positions, and pace tier-B entries over the sprint.
            if committed >= MAX_POSITIONS - TIER_B_RESERVED_SLOTS:
                break
            if tier_b_open >= TIER_B_MAX_OPEN:
                break
            if total_entries >= desired_entries:
                break
            if cash < stake + fee:
                continue
            orders.append(
                {
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": int(stake),
                    "max_slippage_bps": TIER_B_SLIPPAGE_BPS,
                }
            )
            self.entered.add(mint)
            self.last_tier[mint] = "B"
            self.intended[mint] = {
                "entry_price": price,
                "peak": price,
                "entry_slot": slot,
                "batch_index": self.batch_index,
                "tier": "B",
            }
            committed += 1
            tier_b_open += 1
            total_entries += 1
            cash -= stake + fee
        return orders

    # -- main callback ------------------------------------------------------

    def on_batch(self, state, batch):
        slot = int(field(state, "slot", 0) or 0)
        self.batch_index += 1
        if self.first_batch_slot is None and slot > 0:
            self.first_batch_slot = slot
        positions = field(state, "positions", {}) or {}
        touched = self.ingest(state, batch or {}, slot)
        self.sync_positions(state, positions, slot)
        orders = self.exit_orders(state, positions, slot)
        budget = MAX_ORDERS_PER_BATCH - len(orders)
        if budget > 0:
            orders.extend(
                self.entry_orders(state, positions, slot, budget, touched)
            )
        self.prune_stats(slot, positions)
        return orders[:MAX_ORDERS_PER_BATCH]


STRATEGY = Strategy()


def on_batch(state, batch):
    return STRATEGY.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
