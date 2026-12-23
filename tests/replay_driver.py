"""A faithful, local re-implementation of the agent-fun/bars-replay/v1 market model
(sim/bars/engine.ts in the house harness source), used to smoke-test main.py against the
real frozen dev dataset before submission. Not part of the entry itself.

Fill math (single hop per symbol in this dataset):
  buy:  spend = notional * (10000 - fee_bps) // 10000
        M = 1 + spend / D1
        price = open * (10000 + slippage_bps) * M // 10000   (M applied as one exact fraction)
        qty = spend * 10**(qty_scale + price_scale) // (price * 10**quote_scale)
  sell: value = qty * open * 10**quote_scale // 10**(qty_scale + price_scale)
        M = 1 + value / D1
        price = max(1, open * (10000 - slippage_bps) // (10000 * M))
        gross = qty * price * 10**quote_scale // 10**(qty_scale + price_scale)
        proceeds = gross * (10000 - fee_bps) // 10000
max_slippage_bps bounds the all-in move (slippage + impact) from the latest close.
"""

import gzip
import json
import os
import subprocess
import sys

KIT = "/home/hatch/workspace/goals/make-fun/hidden_files/entries-20261223-1602-retry/kit-solana-1h-bar-paper-20261223/u-bryanphan-solana-1h-bar-paper-fa2d5333-kit"
ENTRY = "/home/hatch/workspace/goals/make-fun/hidden_files/entries-20261223-1602-retry/solana-1h-bar-paper-20261223"
BPS = 10_000

SYMBOLS = [
    {"symbol": "FARTCOIN", "mint": "9BB6NFEcjBCtnNLFko2FqVQBq8HHM13kCyYcdQbgpump", "price_scale": 10, "qty_scale": 6},
    {"symbol": "JITOSOL", "mint": "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn", "price_scale": 7, "qty_scale": 9},
    {"symbol": "POPCAT", "mint": "POPCATMINT", "price_scale": 11, "qty_scale": 9},
    {"symbol": "RAY", "mint": "RAYMINT", "price_scale": 9, "qty_scale": 6},
    {"symbol": "SOL", "mint": "So11111111111111111111111111111111111111112", "price_scale": 7, "qty_scale": 9},
    {"symbol": "WETH", "mint": "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs", "price_scale": 6, "qty_scale": 8},
    {"symbol": "WIF", "mint": "WIFMINT", "price_scale": 10, "qty_scale": 6},
]
QUOTE_SCALE = 6
CAPITAL_UNITS = 10_000_000_000  # 10000 USDC
FEE_BPS = 10
SLIPPAGE_BPS = 5
MIN_NOTIONAL = 1_000_000
MAX_OPEN_POSITIONS = 10
MAX_ORDERS_PER_BAR = 16
MAX_WEIGHT_BPS = 2500


def load_bars():
    per_symbol = {}
    for s in SYMBOLS:
        path = os.path.join(KIT, "dataset", "bars", f"{s['symbol']}.ndjson.gz")
        with gzip.open(path, "rt") as f:
            per_symbol[s["symbol"]] = [json.loads(line) for line in f if line.strip()]
    n = len(next(iter(per_symbol.values())))
    for sym, bars in per_symbol.items():
        assert len(bars) == n, f"{sym} has {len(bars)} bars, expected {n}"
    return per_symbol, n


def buy_fill(notional, open_price, depth1, qty_scale, price_scale):
    spend = notional * (BPS - FEE_BPS) // BPS
    fee = notional - spend
    price = (open_price * (BPS + SLIPPAGE_BPS) * (depth1 + spend)) // (BPS * depth1)
    qty = spend * 10 ** (qty_scale + price_scale) // (price * 10 ** QUOTE_SCALE)
    return qty, spend, fee, price


def sell_fill(qty, open_price, depth1, qty_scale, price_scale):
    value = qty * open_price * 10 ** QUOTE_SCALE // 10 ** (qty_scale + price_scale)
    price = max(1, (open_price * (BPS - SLIPPAGE_BPS) * depth1) // (BPS * (depth1 + value)))
    gross = qty * price * 10 ** QUOTE_SCALE // 10 ** (qty_scale + price_scale)
    proceeds = gross * (BPS - FEE_BPS) // BPS
    fee = gross - proceeds
    return proceeds, fee, price


def within_slippage(fill_price, latest_close, max_slippage_bps, side):
    if latest_close is None:
        return False
    if side == "buy":
        return fill_price * BPS <= latest_close * (BPS + max_slippage_bps)
    return fill_price * BPS >= latest_close * (BPS - max_slippage_bps)


def run():
    bars_by_symbol, n = load_bars()
    symbol_specs = {s["symbol"]: s for s in SYMBOLS}

    proc = subprocess.Popen(
        [sys.executable, "-I", "-s", os.path.join(ENTRY, "main.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        env={"PYTHONHASHSEED": "0", "PATH": os.environ.get("PATH", "")},
    )

    def send(msg):
        proc.stdin.write(json.dumps(msg, separators=(",", ":")) + "\n")
        proc.stdin.flush()

    def recv():
        line = proc.stdout.readline()
        if not line:
            err = proc.stderr.read()
            raise RuntimeError(f"bot produced no reply (exited?). stderr:\n{err}")
        return json.loads(line)

    hello = {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "seed": "7",
        "symbols": [{"symbol": s["symbol"], "mint": s["mint"], "price_scale": s["price_scale"], "qty_scale": s["qty_scale"]} for s in SYMBOLS],
        "capital": {"quote": "USDC", "quote_scale": QUOTE_SCALE, "quote_units": str(CAPITAL_UNITS)},
        "bar_interval": "1h",
        "first_close_ms": bars_by_symbol["SOL"][0]["t"],
        "caps": {"max_open_positions": MAX_OPEN_POSITIONS, "max_orders_per_bar": MAX_ORDERS_PER_BAR, "max_weight_bps": MAX_WEIGHT_BPS, "shorts": False, "leverage": False},
        "fees": {"fee_bps": FEE_BPS, "slippage_bps": SLIPPAGE_BPS, "min_notional_quote_units": str(MIN_NOTIONAL)},
        "latency_bars": 1,
    }
    send(hello)

    cash = CAPITAL_UNITS
    positions = {}  # symbol -> {qty, cost}
    latest_close = {}
    trade_count = 0
    equity_curve = [cash]
    fills_log = []

    pending_orders = []  # orders decided on bar k, to fill at bar k+1's open

    for k in range(n):
        # Resolve pending orders at this bar's open (if k > 0; bar 0 has nothing pending)
        fills = []
        for order in pending_orders:
            sym = order["symbol"]
            spec = symbol_specs[sym]
            bar = bars_by_symbol[sym][k]
            open_price = int(bar["o"])
            depth1 = int(bar["o_depth"][0])
            if order["side"] == "buy":
                notional = int(order["notional_quote_units"])
                qty, spend, fee, price = buy_fill(notional, open_price, depth1, spec["qty_scale"], spec["price_scale"])
                if qty <= 0 or not within_slippage(price, latest_close.get(sym), order["max_slippage_bps"], "buy"):
                    fills.append({"client_id": order["client_id"], "status": "rejected", "reason": "max_slippage"})
                    continue
                if spend + fee > cash:
                    fills.append({"client_id": order["client_id"], "status": "rejected", "reason": "insufficient_cash"})
                    continue
                cash -= spend + fee
                pos = positions.setdefault(sym, {"qty": 0, "cost": 0})
                pos["qty"] += qty
                pos["cost"] += spend + fee
                trade_count += 1
                fills.append({"client_id": order["client_id"], "status": "filled", "qty": qty, "price": price})
                fills_log.append(("buy", sym, k, qty, price))
            else:
                qty = int(order["qty"])
                pos = positions.get(sym)
                if pos is None or pos["qty"] < qty:
                    fills.append({"client_id": order["client_id"], "status": "rejected", "reason": "insufficient_position"})
                    continue
                proceeds, fee, price = sell_fill(qty, open_price, depth1, spec["qty_scale"], spec["price_scale"])
                if not within_slippage(price, latest_close.get(sym), order["max_slippage_bps"], "sell"):
                    fills.append({"client_id": order["client_id"], "status": "rejected", "reason": "max_slippage"})
                    continue
                cash += proceeds
                cost_frac = pos["cost"] * qty // pos["qty"]
                pos["qty"] -= qty
                pos["cost"] -= cost_frac
                if pos["qty"] == 0:
                    del positions[sym]
                trade_count += 1
                fills.append({"client_id": order["client_id"], "status": "filled", "qty": qty, "price": price})
                fills_log.append(("sell", sym, k, qty, price))

        bars_this = []
        for s in SYMBOLS:
            bar = bars_by_symbol[s["symbol"]][k]
            latest_close[s["symbol"]] = int(bar["c"])
            bars_this.append({
                "symbol": s["symbol"], "t": bar["t"], "o": bar["o"], "h": bar["h"], "l": bar["l"], "c": bar["c"],
                "v": bar["v"], "o_depth": bar["o_depth"], "c_depth": bar["c_depth"],
            })

        equity = cash
        for sym, pos in positions.items():
            price = latest_close[sym]
            spec = symbol_specs[sym]
            equity += pos["qty"] * price * 10 ** QUOTE_SCALE // 10 ** (spec["qty_scale"] + spec["price_scale"])

        batch = {
            "type": "batch",
            "seq": k + 1,
            "t": bars_this[0]["t"],
            "bars": bars_this,
            "fills": fills,
            "account": {
                "cash_quote_units": str(cash),
                "positions": [{"symbol": sym, "qty": str(p["qty"]), "cost_quote_units": str(p["cost"])} for sym, p in positions.items()],
                "equity_quote_units": str(equity),
            },
        }
        send(batch)
        equity_curve.append(equity)
        reply = recv()
        assert reply["type"] == "reply" and reply["seq"] == k + 1, f"bad reply at bar {k}: {reply}"
        orders = reply["orders"]
        assert len(orders) <= MAX_ORDERS_PER_BAR, f"too many orders at bar {k}: {len(orders)}"
        pending_orders = orders

    # Flatten any remaining pending orders (after_end: never filled) and close out open positions at last close
    final_equity = cash
    for sym, pos in positions.items():
        price = latest_close[sym]
        spec = symbol_specs[sym]
        proceeds, fee, fill_price = sell_fill(pos["qty"], price, int(bars_by_symbol[sym][-1]["c_depth"][0]), spec["qty_scale"], spec["price_scale"])
        final_equity = final_equity - 0  # cash unaffected in this summary calc; use value directly
    # Recompute final equity using mark-to-last-close (matches engine's pre-flatten equity reporting closely enough for a smoke test)
    final_equity = cash
    for sym, pos in positions.items():
        spec = symbol_specs[sym]
        price = latest_close[sym]
        final_equity += pos["qty"] * price * 10 ** QUOTE_SCALE // 10 ** (spec["qty_scale"] + spec["price_scale"])

    done = {"type": "done", "seq": n + 1, "account": {"cash_quote_units": str(cash), "positions": [{"symbol": s, "qty": str(p["qty"]), "cost_quote_units": str(p["cost"])} for s, p in positions.items()], "equity_quote_units": str(final_equity)}}
    send(done)
    proc.stdin.close()
    ret = proc.wait(timeout=30)
    stderr = proc.stderr.read()

    peak = equity_curve[0]
    max_dd = 0.0
    for e in equity_curve:
        if e > peak:
            peak = e
        dd = (peak - e) / peak if peak > 0 else 0
        if dd > max_dd:
            max_dd = dd

    net_pnl = final_equity - CAPITAL_UNITS

    # Buy-and-hold baseline: split equally across symbols at bar 0 open, held to bar n-1 close
    bh_cash_per_symbol = CAPITAL_UNITS // len(SYMBOLS)
    bh_equity = 0
    for s in SYMBOLS:
        sym = s["symbol"]
        b0 = bars_by_symbol[sym][0]
        bn = bars_by_symbol[sym][-1]
        qty, spend, fee, price = buy_fill(bh_cash_per_symbol, int(b0["o"]), int(b0["o_depth"][0]), s["qty_scale"], s["price_scale"])
        proceeds, fee2, fill_price = sell_fill(qty, int(bn["c"]), int(bn["c_depth"][0]), s["qty_scale"], s["price_scale"])
        bh_equity += proceeds
    bh_pnl = bh_equity - CAPITAL_UNITS

    print(f"exit_code={ret}")
    if stderr.strip():
        print(f"stderr:\n{stderr}")
    print(f"bars_replayed={n}")
    print(f"trade_count={trade_count}")
    print(f"max_drawdown={max_dd:.4f}")
    print(f"final_equity_units={final_equity}  (capital={CAPITAL_UNITS})")
    print(f"net_pnl_units={net_pnl}  ({net_pnl / 1_000_000:.4f} USDC)")
    print(f"buy_and_hold_pnl_units={bh_pnl}  ({bh_pnl / 1_000_000:.4f} USDC)")
    print(f"beats_buy_and_hold={net_pnl > bh_pnl}")
    print(f"guardrail_min_trades_8={trade_count >= 8}")
    print(f"guardrail_max_drawdown_25pct={max_dd <= 0.25}")
    print("fills (side, symbol, bar_idx, qty, price):")
    for f in fills_log:
        print("  ", f)


if __name__ == "__main__":
    run()
