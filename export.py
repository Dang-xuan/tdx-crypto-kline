from __future__ import annotations

import csv
import datetime as dt
from pathlib import Path

from models import Bar


def estimate_bars(interval_seconds: int, days: int) -> int:
    return max(1, int(days * 86400 / max(1, interval_seconds)))


def _fmt(value: float) -> str:
    return f"{value:.12g}"


def write_csv(
    path: str | Path,
    bars: list[Bar],
    scale: float = 1.0,
    display_prices: bool = False,
    date_only: bool = False,
) -> int:
    """写 CSV。默认导出真实价格；display_prices=True 时乘回通达信放大倍数。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    factor = float(scale) if display_prices else 1.0
    rows = sorted(
        bars,
        key=lambda b: b.ts or dt.datetime.combine(b.date, dt.time()),
    )
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["time", "open", "high", "low", "close", "volume", "amount"])
        for bar in rows:
            ts = bar.ts or dt.datetime.combine(bar.date, dt.time())
            stamp = ts.strftime("%Y-%m-%d") if date_only else ts.strftime("%Y-%m-%d %H:%M:%S")
            amount = bar.amount if bar.amount > 0 else bar.volume * bar.close
            writer.writerow([
                stamp,
                _fmt(bar.open * factor),
                _fmt(bar.high * factor),
                _fmt(bar.low * factor),
                _fmt(bar.close * factor),
                _fmt(bar.volume),
                _fmt(amount * factor),
            ])
    return len(rows)
