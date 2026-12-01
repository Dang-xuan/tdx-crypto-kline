from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path


@dataclass
class Bar:
    date: date
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount: float = 0.0
    ts: datetime | None = None


@dataclass
class Instrument:
    code: str
    name: str
    precision: int
    txt_path: str
    day_path: Path
    bars: int
    first_date: str
    last_date: str
    size: int
    scale: float = 1.0


@dataclass
class FetchResult:
    provider: str
    pair: str
    quote: str
    bars: list[Bar]
