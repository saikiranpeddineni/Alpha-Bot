"""Reconcile Alpaca flat fills for a session date against local alphadesk.db.

Dry-run by default: reports exact missing order/fill-progress entries and FIFO
vs DB trade P&L divergence using flat (nested=False) pagination. Pass --apply
to insert missing order and broker_fill_progress rows after writing a timestamped
SQLite backup alongside the database. Does not invent synthetic trades rows.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv

load_dotenv(BACKEND_DIR / ".env" if (BACKEND_DIR / ".env").exists() else REPO_ROOT / ".env")


def fetch_flat_fills_for_date(session_date: str) -> list:
    from alpaca.common.enums import Sort
    from alpaca.trading.client import TradingClient
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest
    from app.config import Settings

    s = Settings()
    tc = TradingClient(s.alpaca_api_key, s.alpaca_api_secret, paper=True)
    day_start = datetime.fromisoformat(session_date).replace(tzinfo=UTC)
    after = day_start - timedelta(hours=12)

    all_orders: list = []
    until = None
    for _ in range(20):
        kwargs = {
            "status": QueryOrderStatus.ALL,
            "limit": 500,
            "direction": Sort.DESC,
            "nested": False,
            "after": after,
        }
        if until is not None:
            kwargs["until"] = until
        page = tc.get_orders(GetOrdersRequest(**kwargs))
        if not page:
            break
        all_orders.extend(page)
        if len(page) < 500:
            break
        until = page[-1].submitted_at

    uniq = {str(o.id): o for o in all_orders}
    fills = [
        o for o in uniq.values()
        if o.filled_at is not None and o.filled_at.strftime("%Y-%m-%d") == session_date
    ]
    fills.sort(key=lambda o: (o.filled_at, str(o.id)))
    return fills


def compute_fifo_pnl(fills: list) -> tuple[float, dict[str, float], int]:
    lots: dict[str, list[list[float]]] = defaultdict(list)
    by_sym: dict[str, float] = defaultdict(float)
    closes = 0
    for o in fills:
        sym = str(o.symbol).upper()
        side = str(getattr(o.side, "value", o.side)).lower()
        qty = float(o.filled_qty or 0.0)
        px = float(o.filled_avg_price or 0.0)
        if side == "buy":
            lots[sym].append([qty, px])
        elif side == "sell":
            rem = qty
            while rem > 1e-6 and lots[sym]:
                lot = lots[sym][0]
                take = min(rem, lot[0])
                by_sym[sym] += (px - lot[1]) * take
                lot[0] -= take
                rem -= take
                closes += 1
                if lot[0] <= 1e-6:
                    lots[sym].pop(0)
    total = round(sum(by_sym.values()), 2)
    return total, {k: round(v, 2) for k, v in sorted(by_sym.items())}, closes


def reconcile_db(db_path: Path, session_date: str, mode: str, account_id: str, fills: list, apply: bool) -> dict:
    fifo_total, fifo_by_sym, fifo_closes = compute_fifo_pnl(fills)
    conn = sqlite3.connect(str(db_path) if apply else f"file:{db_path.as_posix()}?mode=ro", uri=not apply)
    try:
        existing_orders = {
            r[0] for r in conn.execute("SELECT id FROM orders WHERE mode=?", (mode,)).fetchall()
        }
        existing_bfp = {
            r[0]
            for r in conn.execute(
                "SELECT fill_key FROM broker_fill_progress WHERE mode=? AND account_id=?",
                (mode, account_id),
            ).fetchall()
        }
        db_trades = conn.execute(
            "SELECT symbol, pnl FROM trades WHERE mode=? AND exit_at LIKE ?",
            (mode, f"{session_date}%"),
        ).fetchall()
        db_by_sym: dict[str, float] = defaultdict(float)
        for sym, pnl in db_trades:
            db_by_sym[str(sym).upper()] += float(pnl)
        db_total = round(sum(float(r[1]) for r in db_trades), 2)

        missing_orders = [o for o in fills if str(o.id) not in existing_orders]
        missing_bfp = [o for o in fills if str(o.id) not in existing_bfp]

        report = {
            "session_date": session_date,
            "mode": mode,
            "account_id": account_id,
            "alpaca_fills": len(fills),
            "alpaca_fifo_closes": fifo_closes,
            "alpaca_fifo_pnl": fifo_total,
            "db_trades": len(db_trades),
            "db_pnl": db_total,
            "pnl_gap": round(fifo_total - db_total, 2),
            "missing_order_ids": [str(o.id) for o in missing_orders],
            "missing_fill_progress_ids": [str(o.id) for o in missing_bfp],
            "symbol_diffs": {
                sym: round(fifo_by_sym.get(sym, 0.0) - db_by_sym.get(sym, 0.0), 2)
                for sym in sorted(set(fifo_by_sym) | set(db_by_sym))
                if abs(fifo_by_sym.get(sym, 0.0) - db_by_sym.get(sym, 0.0)) >= 0.01
            },
            "applied": False,
            "backup_path": None,
        }

        if apply and (missing_orders or missing_bfp):
            ts_tag = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            backup_path = db_path.with_suffix(f".db.pre_reconcile_{ts_tag}.bak")
            shutil.copy2(db_path, backup_path)
            report["backup_path"] = str(backup_path)
            for o in missing_orders:
                oid = str(o.id)
                side_val = str(getattr(o.side, "value", o.side)).lower()
                otype_val = str(getattr(o.order_type, "value", o.order_type)).lower()
                intent_val = str(getattr(o, "position_intent", "") or "").split(".")[-1].lower()
                leg = "stop" if "stop" in otype_val else ("exit" if "to_close" in intent_val else "entry")
                payload = {
                    "id": oid,
                    "client_order_id": str(o.client_order_id or ""),
                    "symbol": str(o.symbol).upper(),
                    "side": side_val,
                    "qty": float(o.qty or o.filled_qty or 0.0),
                    "order_type": otype_val,
                    "limit_price": float(o.limit_price) if o.limit_price is not None else None,
                    "stop_price": float(o.stop_price) if o.stop_price is not None else None,
                    "status": "filled",
                    "filled_qty": float(o.filled_qty or 0.0),
                    "filled_avg_price": float(o.filled_avg_price or 0.0),
                    "strategy": "alpaca_backfill",
                    "reason": "stop_loss" if leg == "stop" else "backfill_reconcile",
                    "leg": leg,
                    "submitted_at": o.submitted_at.isoformat() if o.submitted_at else None,
                    "position_intent": intent_val or None,
                }
                ts_val = (o.filled_at or o.submitted_at or datetime.now(UTC)).replace(tzinfo=None).isoformat(" ")
                conn.execute(
                    "INSERT OR IGNORE INTO orders (id, ts, mode, payload) VALUES (?, ?, ?, ?)",
                    (oid, ts_val, mode, json.dumps(payload)),
                )
            for o in missing_bfp:
                oid = str(o.id)
                cum_qty = float(o.filled_qty or 0.0)
                cum_notional = cum_qty * float(o.filled_avg_price or 0.0)
                pat = (o.filled_at or datetime.now(UTC)).replace(tzinfo=None).isoformat(" ")
                conn.execute(
                    "INSERT OR IGNORE INTO broker_fill_progress "
                    "(mode, account_id, fill_key, cumulative_qty, cumulative_notional, processed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (mode, account_id, oid, cum_qty, cum_notional, pat),
                )
            conn.commit()
            report["applied"] = True
        return report
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Reconcile Alpaca flat fills against alphadesk.db")
    parser.add_argument("--date", default="2026-12-18", help="UTC session date (YYYY-MM-DD)")
    parser.add_argument("--db", default=str(REPO_ROOT / "data" / "alphadesk.db"), help="Path to SQLite DB")
    parser.add_argument("--mode", default="paper")
    parser.add_argument("--account-id", default="PA3KYO0RO")
    parser.add_argument("--apply", action="store_true", help="Insert missing orders and fill progress rows after backup")
    args = parser.parse_args()

    fills = fetch_flat_fills_for_date(args.date)
    report = reconcile_db(Path(args.db), args.date, args.mode, args.account_id, fills, apply=args.apply)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
