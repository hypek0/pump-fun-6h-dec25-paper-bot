# Flow-based momentum trading with capped entries, probe buys, and protected exits.
"""Deterministic paper trader for the pumpfun-replay/v2 harness."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

WINDOW = 45
MIN_AGE = 250
MIN_NET_SOL = 2.0
MIN_BUYS = 9
MIN_BUYERS = 9
MIN_UP = 0.08
MAX_UP = 0.8
MIN_RQ_SOL = 6.0
MAX_RQ_SOL = 60.0
STAKE_SOL = 0.10
INITIAL_SOL = 0.10
ADD_SOL = 0.01
STOP = 0.04
TRAIL = 0.25
TRAIL_ARM = 0.11
TP = 0.5
MAX_HOLD = 600
COOLDOWN = 600
MAX_ENTRIES_PER_COIN = 1
BUY_SLIPPAGE_BPS = 2000
SELL_SLIPPAGE_BPS = 10000
LAMPORTS = 1_000_000_000

TAPES = {}
CREATE_SLOTS = {}
HELD = {}
ENTRIES = {}
LAST_EXIT = {}
SELLING = set()
ENTERED = set()
PROBES = set()
FIRST_SLOT = None


def _sol(value):
    return int(value) / LAMPORTS


def _window(mint, slot):
    return [trade for trade in TAPES.get(mint, ()) if slot - WINDOW < trade[0] <= slot]


def _flow(trades):
    return sum((trade[2] if trade[1] else -trade[2]) for trade in trades)


def _liquidation(curve, token_amount):
    vt = int(curve.virtual_token_reserves)
    vq = int(curve.virtual_quote_reserves)
    if vt <= 0:
        return 0.0
    return (vq * int(token_amount) / (vt + int(token_amount))) * 0.9875


def _cap(state, mint):
    return max(0, int(state.max_buy_lamports(mint)))


def _order_room(orders, max_orders):
    return len(orders) < max_orders


def on_batch(state, batch):
    global FIRST_SLOT
    orders = []
    max_orders = int(state.hello["caps"]["max_orders_per_batch"])
    cap_positions = int(state.hello["caps"]["max_open_positions"])
    slot = int(state.slot)
    if FIRST_SLOT is None:
        FIRST_SLOT = slot

    for fill in batch["fills"]:
        if fill.side == "sell" if hasattr(fill, "side") else fill.get("side") == "sell":
            mint = fill.mint if hasattr(fill, "mint") else fill.get("mint")
            SELLING.discard(mint)

    touched = []
    touched_set = set()
    for event in batch["events"]:
        kind = event.event if hasattr(event, "event") else event.get("event")
        mint = event.mint if hasattr(event, "mint") else event.get("mint")
        if kind == "CreateEvent" or kind == "create":
            created = event.slot if hasattr(event, "slot") else event.get("slot")
            CREATE_SLOTS[mint] = int(created)
        elif kind == "TradeEvent" or kind == "trade":
            eslot = int(event.slot if hasattr(event, "slot") else event.get("slot"))
            is_buy = event.is_buy if hasattr(event, "is_buy") else event.get("is_buy")
            sol_amount = event.sol_amount if hasattr(event, "sol_amount") else event.get("sol_amount")
            user = event.user if hasattr(event, "user") else event.get("user")
            vt = event.virtual_token_reserves if hasattr(event, "virtual_token_reserves") else event.get("virtual_token_reserves")
            vq = event.virtual_quote_reserves if hasattr(event, "virtual_quote_reserves") else event.get("virtual_quote_reserves")
            price = int(vq) / int(vt) if int(vt) > 0 else 0.0
            tape = TAPES.setdefault(mint, [])
            tape.append((eslot, bool(is_buy), _sol(sol_amount), user, price))
            if len(tape) > 600:
                del tape[:len(tape) - 450]
            if mint not in touched_set:
                touched_set.add(mint)
                touched.append(mint)

    pending_mints = set()
    for pending in state.pending.values():
        order = pending.order if hasattr(pending, "order") else pending.get("order", {})
        pmint = order.mint if hasattr(order, "mint") else order.get("mint")
        if pmint:
            pending_mints.add(pmint)

    free_cash = int(state.free_cash_lamports())
    for mint in list(state.positions.keys()):
        holding = state.positions[mint]
        if mint in pending_mints or mint in SELLING:
            continue
        curve = state.curves.get(mint)
        cost = int(holding.cost_lamports)
        if curve is None or bool(curve.complete) or cost <= 0:
            continue
        ratio = _liquidation(curve, holding.token_amount) / cost
        record = HELD.setdefault(mint, {"entry": slot, "peak": 1.0})
        record["peak"] = max(float(record["peak"]), ratio)
        age = slot - int(record["entry"])
        sell = (ratio <= 1.0 - STOP or ratio >= 1.0 + TP or
                (record["peak"] >= 1.0 + TRAIL_ARM and ratio <= record["peak"] * (1.0 - TRAIL)) or
                age >= MAX_HOLD or (mint in PROBES and age >= 150))
        if sell and _order_room(orders, max_orders):
            orders.append({"side": "sell", "mint": mint, "token_amount": int(holding.token_amount),
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            SELLING.add(mint)
            LAST_EXIT[mint] = slot
            HELD.pop(mint, None)
            continue
        if not sell and _order_room(orders, max_orders):
            cost_sol = cost / LAMPORTS
            age = slot - int(record["entry"])
            amount_sol = min(ADD_SOL, _cap(state, mint) / LAMPORTS, STAKE_SOL - cost_sol)
            tape = _window(mint, slot)
            amount = int(amount_sol * LAMPORTS)
            if (cost_sol < STAKE_SOL and age >= 3 and amount >= int(ADD_SOL * LAMPORTS) and
                    _flow(tape) > 0 and ratio >= 0.97 and free_cash >= amount + int(state.tx_fee_lamports()) and
                    state.committed_position_count() <= cap_positions):
                orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                free_cash -= amount + int(state.tx_fee_lamports())

    for mint in list(HELD.keys()):
        if mint not in state.positions and mint not in pending_mints:
            HELD.pop(mint, None)

    def available(mint):
        if mint in state.positions or mint in pending_mints or mint in SELLING:
            return False
        if ENTRIES.get(mint, 0) >= MAX_ENTRIES_PER_COIN:
            return False
        if slot - LAST_EXIT.get(mint, -10**12) < COOLDOWN:
            return False
        return True

    occupied = int(state.committed_position_count())
    new_buys = 0
    candidates = []
    for mint in touched:
        created = CREATE_SLOTS.get(mint)
        curve = state.curves.get(mint)
        if not available(mint) or created is None or slot - created < MIN_AGE or curve is None or bool(curve.complete):
            continue
        rq = _sol(curve.real_quote_reserves)
        if not MIN_RQ_SOL <= rq <= MAX_RQ_SOL:
            continue
        tape = _window(mint, slot)
        buys = [trade for trade in tape if trade[1]]
        net = _flow(tape)
        if len(buys) < MIN_BUYS or len({trade[3] for trade in buys}) < MIN_BUYERS or net < MIN_NET_SOL or not tape:
            continue
        start_price = tape[0][4]
        now_price = tape[-1][4]
        up = now_price / start_price - 1.0 if start_price > 0 else -1.0
        if not MIN_UP <= up <= MAX_UP or not tape[-1][1]:
            continue
        candidates.append((-(net * (1.0 + min(up, 0.5))), mint, net))
    candidates.sort(key=lambda item: (item[0], item[1]))
    for _, mint, _ in candidates:
        if occupied + new_buys >= cap_positions or not _order_room(orders, max_orders):
            break
        amount = min(int(INITIAL_SOL * LAMPORTS), _cap(state, mint))
        if amount < int(0.02 * LAMPORTS) or free_cash < amount + int(state.tx_fee_lamports()):
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free_cash -= amount + int(state.tx_fee_lamports())
        new_buys += 1
        HELD[mint] = {"entry": slot, "peak": 1.0}
        ENTRIES[mint] = ENTRIES.get(mint, 0) + 1
        ENTERED.add(mint)

    elapsed = slot - FIRST_SLOT
    want = 0 if elapsed <= 3000 else min(26, int(26 * elapsed / 45000) + 1)
    if (len(ENTERED) < want and occupied + new_buys < cap_positions and
            _order_room(orders, max_orders)):
        probes = []
        for mint in touched:
            created = CREATE_SLOTS.get(mint)
            curve = state.curves.get(mint)
            if (not available(mint) or created is None or slot - created < MIN_AGE or curve is None or
                    bool(curve.complete)):
                continue
            rq = _sol(curve.real_quote_reserves)
            tape = _window(mint, slot)
            buys = sum(1 for trade in tape if trade[1])
            net = _flow(tape)
            if 3.0 <= rq <= 80.0 and buys >= 3 and net >= -0.5:
                probes.append((-net, mint))
        probes.sort(key=lambda item: (item[0], item[1]))
        for _, mint in probes:
            if occupied + new_buys >= cap_positions or not _order_room(orders, max_orders):
                break
            amount = min(int(0.03 * LAMPORTS), _cap(state, mint))
            if amount < int(0.02 * LAMPORTS) or free_cash < amount + int(state.tx_fee_lamports()):
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free_cash -= amount + int(state.tx_fee_lamports())
            new_buys += 1
            HELD[mint] = {"entry": slot, "peak": 1.0}
            ENTRIES[mint] = ENTRIES.get(mint, 0) + 1
            ENTERED.add(mint)
            PROBES.add(mint)
            break
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
