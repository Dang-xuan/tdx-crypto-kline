from __future__ import annotations

import datetime as dt
import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import certifi
except Exception:  # certifi 可选，打包时会带上
    certifi = None

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, Iterable

from models import Bar, FetchResult


class ProviderError(Exception):
    pass


UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)
MIN_BARS = 30

# 用户常输入项目名，交易所用的是代币代码
SYMBOL_ALIASES = {
    "THENA": "THE",
}


def normalize_symbol(text: str) -> tuple[str, str]:
    raw = (text or "").strip().upper().replace(" ", "")
    if not raw:
        raise ProviderError("请输入币种，例如 XMR、BTC、ETH/USDT")

    base = ""
    quote = "AUTO"
    for sep in ("/", "-", "_"):
        if sep in raw:
            parts = [p for p in raw.split(sep) if p]
            if len(parts) >= 2:
                base, quote = parts[0], parts[1]
            break

    if not base:
        if raw.endswith("USDT"):
            base, quote = raw[:-4], "USDT"
        elif raw.endswith("USD"):
            base, quote = raw[:-3], "USD"
        else:
            base = raw

    if quote in ("", "AUTO", "USD", "USDT"):
        pass
    else:
        raise ProviderError(f"暂不支持计价货币 {quote}，请用 USD 或 USDT")
    base = SYMBOL_ALIASES.get(base, base)
    if not re.fullmatch(r"[A-Z0-9]{1,12}", base):
        raise ProviderError(f"币种代码不合法：{base}")
    return base, quote


def _http_json(
    url: str,
    timeout: int = 25,
    proxy: str = "",
    attempts: int = 2,
    headers: dict[str, str] | None = None,
) -> object:
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    ctx = ssl.create_default_context()
    if certifi is not None:
        try:
            ctx.load_verify_locations(certifi.where())
        except Exception:
            pass
    opener = urllib.request.build_opener(*handlers, urllib.request.HTTPSHandler(context=ctx))
    last_error: Exception | None = None
    for attempt in range(max(1, attempts)):
        req_headers = {
            "User-Agent": UA,
            "Accept": "application/json,text/plain,*/*",
            "Accept-Language": "en-US,en;q=0.8",
        }
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, headers=req_headers)
        try:
            with opener.open(req, timeout=timeout) as resp:
                body = resp.read()
            return json.loads(body.decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:200]
            except Exception:
                pass
            last_error = ProviderError(f"HTTP {exc.code} {detail}".strip())
            if exc.code in (429, 500, 502, 503, 504) and attempt < attempts - 1:
                time.sleep(2 + attempt * 2)
                continue
            raise last_error
        except (urllib.error.URLError, TimeoutError, ssl.SSLError, OSError) as exc:
            last_error = ProviderError(f"网络错误：{exc}")
            if attempt < attempts - 1:
                time.sleep(1 + attempt)
                continue
            raise last_error
        except json.JSONDecodeError as exc:
            raise ProviderError(f"接口返回的不是 JSON：{exc}")
    raise last_error or ProviderError("网络请求失败")


def _minute_json(url: str, timeout: int, proxy: str) -> object:
    """分钟线接口：单次请求、短超时，失败立刻换下一个平台。"""
    return _http_json(url, timeout=min(int(timeout), 12), proxy=proxy, attempts=1)


JP_ALIASES = {
    "N225": "^N225",
    "NIKKEI": "^N225",
    "NIKKEI225": "^N225",
}


def is_jp_symbol(text: str) -> bool:
    s = (text or "").strip().upper().replace(" ", "")
    if s in JP_ALIASES or s.startswith("^"):
        return True
    if re.fullmatch(r"\d{4}", s):
        return True
    if re.fullmatch(r"[0-9A-Z]{4}\.T", s):
        return True
    return False


def normalize_jp_symbol(text: str) -> str:
    s = (text or "").strip().upper().replace(" ", "")
    s = JP_ALIASES.get(s, s)
    if s.startswith("^"):
        return s
    if re.fullmatch(r"[0-9A-Z]{4}", s):
        return s + ".T"
    if re.fullmatch(r"[0-9A-Z]{4}\.T", s):
        return s
    raise ProviderError("日股代码格式：4 位代码（7203 / 7203.T），指数用 ^N225")


def fetch_jp_daily(text: str, timeout: int = 25, proxy: str = "") -> FetchResult:
    symbol = normalize_jp_symbol(text)
    now = int(time.time()) + 86400
    encoded = urllib.parse.quote(symbol)
    errors = []
    data = None
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        url = (
            f"https://{host}/v8/finance/chart/{encoded}"
            f"?period1=0&period2={now}&interval=1d&events=div%2Csplits"
        )
        try:
            data = _http_json(url, timeout=timeout, proxy=proxy)
            break
        except ProviderError as exc:
            errors.append(f"{host}: {exc}")
            data = None
    if data is None:
        raise ProviderError("Yahoo Finance 无数据（" + "；".join(errors) + "）")
    chart = data.get("chart") or {}
    if chart.get("error"):
        err = chart["error"]
        raise ProviderError(f"Yahoo Finance: {err.get('description') or err.get('code')}")
    results = chart.get("result") or []
    if not results:
        raise ProviderError("Yahoo Finance 没有返回结果")
    result = results[0]
    ts = result.get("timestamp") or []
    indicators = result.get("indicators") or {}
    quotes = indicators.get("quote") or [{}]
    q = quotes[0] if quotes else {}
    opens = q.get("open") or []
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []
    volumes = q.get("volume") or []
    bars = []
    for i, stamp in enumerate(ts):
        try:
            o = opens[i]
            h = highs[i]
            l = lows[i]
            c = closes[i]
        except IndexError:
            continue
        if None in (o, h, l, c):
            continue
        try:
            d = dt.datetime.fromtimestamp(int(stamp), tz=dt.timezone.utc).date()
            v = volumes[i] if i < len(volumes) and volumes[i] is not None else 0
            v = float(v)
            bars.append(Bar(d, float(o), float(h), float(l), float(c), v, v * float(c)))
        except (ValueError, TypeError, OverflowError):
            continue
    bars = _clean_bars(bars)
    if len(bars) < MIN_BARS:
        raise ProviderError("Yahoo Finance 日股数据不足")
    return FetchResult("Yahoo Finance", symbol, "JPY", bars)


def _clean_bars(bars: Iterable[Bar]) -> list[Bar]:
    by_date: dict[dt.date, Bar] = {}
    for bar in bars:
        if not all(isinstance(x, (int, float)) for x in (bar.open, bar.high, bar.low, bar.close)):
            continue
        if not all(x > 0 for x in (bar.open, bar.high, bar.low, bar.close)):
            continue
        high = max(bar.high, bar.open, bar.close, bar.low)
        low = min(bar.low, bar.open, bar.close, bar.high)
        amount = bar.amount if bar.amount > 0 else bar.volume * bar.close
        by_date[bar.date] = Bar(
            date=bar.date,
            open=float(bar.open),
            high=float(high),
            low=float(low),
            close=float(bar.close),
            volume=max(0.0, float(bar.volume)),
            amount=max(0.0, float(amount)),
        )
    return [by_date[d] for d in sorted(by_date)]


def _bitfinex(base: str, timeout: int, proxy: str):
    errors = []
    for pair in (f"t{base}USD", f"t{base}:USD"):
        url = (
            "https://api-pub.bitfinex.com/v2/candles/trade:1D:"
            + urllib.parse.quote(pair, safe=":")
            + "/hist?limit=10000&sort=1"
        )
        try:
            data = _http_json(url, timeout=timeout, proxy=proxy)
        except ProviderError as exc:
            errors.append(f"{pair}: {exc}")
            continue
        if not isinstance(data, list) or len(data) < MIN_BARS:
            errors.append(f"{pair}: 无数据")
            continue
        bars = []
        for row in data:
            if not isinstance(row, list) or len(row) < 6:
                continue
            ts, o, c, h, l, v = row[:6]
            try:
                d = dt.datetime.fromtimestamp(ts / 1000, tz=dt.timezone.utc).date()
                bars.append(Bar(d, float(o), float(h), float(l), float(c), float(v), float(v) * float(c)))
            except (ValueError, TypeError, OverflowError):
                continue
        bars = _clean_bars(bars)
        if len(bars) >= MIN_BARS:
            return FetchResult("Bitfinex", pair, "USD", bars)
        errors.append(f"{pair}: 数据不足")
    raise ProviderError("Bitfinex 无数据（" + "；".join(errors) + "）")


def _kraken(base: str, timeout: int, proxy: str):
    pair = "XBTUSD" if base == "BTC" else f"{base}USD"
    url = f"https://api.kraken.com/0/public/OHLC?pair={urllib.parse.quote(pair)}&interval=1440"
    data = _http_json(url, timeout=timeout, proxy=proxy)
    if not isinstance(data, dict):
        raise ProviderError("Kraken 返回格式异常")
    if data.get("error"):
        raise ProviderError("Kraken: " + "; ".join(map(str, data["error"])))
    result = data.get("result") or {}
    keys = [k for k in result.keys() if k != "last"]
    if not keys:
        raise ProviderError("Kraken 无数据")
    rows = result[keys[0]]
    bars = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 7:
            continue
        ts, o, h, l, c, vwap, vol = row[:7]
        try:
            d = dt.datetime.fromtimestamp(int(ts), tz=dt.timezone.utc).date()
            vwap_f = float(vwap) or float(c)
            vol_f = float(vol)
            bars.append(Bar(d, float(o), float(h), float(l), float(c), vol_f, vwap_f * vol_f))
        except (ValueError, TypeError, OverflowError):
            continue
    bars = _clean_bars(bars)
    if len(bars) < MIN_BARS:
        raise ProviderError("Kraken 数据不足")
    return FetchResult("Kraken", pair, "USD", bars)


OPENMARKET_URL = "https://api.openmarket.xyz/v1/points"
OPENMARKET_USAGE_URL = "https://api.openmarket.xyz/v1/usage"
_OPENMARKET_HISTORY: dict[str, int] = {}
OPENMARKET_INTERVALS = {
    "1m": "MINUTE",
    "5m": "FIVE_MINUTES",
    "15m": "FIFTEEN_MINUTES",
    "30m": "THIRTY_MINUTES",
    "1h": "HOUR",
    "4h": "FOUR_HOURS",
    "1d": "DAY",
    "1w": "WEEK",
}


def _openmarket_history_days(key: str, timeout: int, proxy: str) -> int:
    """按 /v1/usage 的每分钟额度推断套餐历史深度（Free 7 / Basic 30 / Standard 90 / Advanced 365）。"""
    if key in _OPENMARKET_HISTORY:
        return _OPENMARKET_HISTORY[key]
    days = 7
    try:
        data = _http_json(
            OPENMARKET_USAGE_URL,
            timeout=min(int(timeout), 10),
            proxy=proxy,
            attempts=1,
            headers={"X-OpenMarket-Key": key},
        )
        limit = int((data or {}).get("limit") or 10)
        if limit >= 1000:
            days = 365
        elif limit >= 300:
            days = 90
        elif limit >= 100:
            days = 30
    except Exception:
        pass
    _OPENMARKET_HISTORY[key] = days
    return days


def _openmarket_candles(
    base: str, interval: str, start_ms: int, end_ms: int,
    timeout: int, proxy: str, key: str,
) -> tuple[list[Bar], str]:
    """OpenMarket Data API：一次请求取回区间内全部 K 线。"""
    api_interval = OPENMARKET_INTERVALS.get(interval)
    if not api_interval:
        raise ProviderError(f"OpenMarket 不支持 {interval}")
    if not key:
        raise ProviderError("OpenMarket 需要 API Key，请先在“数据源”里设置")
    max_days = _openmarket_history_days(key, timeout, proxy)
    safe_days = max(1, max_days - 1)  # 边界日可能被接口判为超范围
    min_start = end_ms - safe_days * 86_400_000
    if start_ms < min_start:
        start_ms = min_start
    attempts = [
        ("BINANCE", f"{base}USDT", "USDT"),
        ("OKEX", f"{base}-USDT", "USDT"),
        ("BITGET", f"{base}USDT", "USDT"),
        ("BYBIT_SPOT", f"{base}USDT", "USDT"),
        ("BITFINEX", f"t{base}USD", "USD"),
        ("COINBASE", f"{base}-USD", "USD"),
        ("GATE_IO", f"{base}_USDT", "USDT"),
    ]
    errors: list[str] = []
    for exchange, symbol, quote in attempts:
        params = urllib.parse.urlencode({
            "type": "TRADE_SIDE_AGNOSTIC_AGG",
            "exchange": exchange,
            "rawSymbol": symbol,
            "interval": api_interval,
            "from": start_ms // 1000,
            "period": max(1, (end_ms - start_ms) // 1000),
        })
        try:
            data = _http_json(
                f"{OPENMARKET_URL}?{params}",
                timeout=min(int(timeout), 15),
                proxy=proxy,
                attempts=1,
                headers={"X-OpenMarket-Key": key},
            )
        except ProviderError as exc:
            errors.append(f"{exchange} {symbol}: {exc}")
            text = str(exc).lower()
            if "401" in text or "api key" in text:
                raise ProviderError("OpenMarket API Key 无效，请重新设置")
            if "time range" in text:
                raise ProviderError(
                    f"OpenMarket 当前套餐最多 {max_days} 天历史，不能查询更早的数据。"
                )
            continue
        series = (data or {}).get("series") or [] if isinstance(data, dict) else []
        bars: list[Bar] = []
        for item in series:
            for point in item.get("points") or []:
                pt = point.get("Point") or {}
                try:
                    sec = int(pt["timestamp"]["s"])
                    stamp = dt.datetime.fromtimestamp(
                        sec, tz=dt.timezone.utc
                    ).replace(tzinfo=None)
                    o = float(pt["open"])
                    h = float(pt["high"])
                    l = float(pt["low"])
                    c = float(pt["close"])
                    v = float(pt.get("volume") or 0)
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
                bars.append(Bar(
                    stamp.date(), o, h, l, c, v, v * c, ts=stamp
                ))
        bars = _clean_minute_bars(bars) if interval not in ("1d", "1w") else _clean_bars(bars)
        if bars:
            return bars, f"{exchange}:{symbol}"
    raise ProviderError("OpenMarket 无数据（" + "；".join(errors[-4:]) + "）")


def _openmarket(base: str, timeout: int, proxy: str, key: str = ""):
    end_ms = int(time.time() * 1000)
    start_ms = int(dt.datetime(2010, 1, 1, tzinfo=dt.timezone.utc).timestamp() * 1000)
    bars, pair = _openmarket_candles(base, "1d", start_ms, end_ms, timeout, proxy, key)
    if len(bars) < MIN_BARS:
        days = _openmarket_history_days(key, timeout, proxy)
        raise ProviderError(
            f"OpenMarket 当前套餐最多 {days} 天历史，日线只有 {len(bars)} 根，"
            f"不够 {MIN_BARS} 根；请升级套餐，或换其他数据源。"
        )
    sym = pair.split(":")[-1]
    quote = "USDT" if sym.endswith("USDT") else "USD"
    return FetchResult("OpenMarket", pair, quote, bars)


def _kucoin(base: str, timeout: int, proxy: str):
    symbol = f"{base}-USDT"
    now = int(time.time())
    start = now - 1500 * 86400
    params = urllib.parse.urlencode(
        {"type": "1day", "symbol": symbol, "startAt": start, "endAt": now}
    )
    url = "https://api.kucoin.com/api/v1/market/candles?" + params
    data = _http_json(url, timeout=timeout, proxy=proxy)
    if not isinstance(data, dict):
        raise ProviderError("KuCoin 返回格式异常")
    if str(data.get("code")) != "200000":
        raise ProviderError(f"KuCoin: {data.get('msg') or data.get('code')}")
    rows = data.get("data") or []
    bars = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 7:
            continue
        ts, o, c, h, l, vol, turnover = row[:7]
        try:
            d = dt.datetime.fromtimestamp(int(ts), tz=dt.timezone.utc).date()
            bars.append(Bar(d, float(o), float(h), float(l), float(c), float(vol), float(turnover)))
        except (ValueError, TypeError, OverflowError):
            continue
    bars = _clean_bars(bars)
    if len(bars) < MIN_BARS:
        raise ProviderError("KuCoin 数据不足")
    return FetchResult("KuCoin", symbol, "USDT", bars)


def _mexc(base: str, timeout: int, proxy: str):
    symbol = f"{base}USDT"
    url = (
        "https://api.mexc.com/api/v3/klines?"
        + urllib.parse.urlencode({"symbol": symbol, "interval": "1d", "limit": 1000})
    )
    data = _http_json(url, timeout=timeout, proxy=proxy)
    if not isinstance(data, list):
        raise ProviderError(f"MEXC: {data}")
    bars = []
    for row in data:
        if not isinstance(row, list) or len(row) < 6:
            continue
        ts, o, h, l, c, vol = row[:6]
        quote_vol = row[7] if len(row) > 7 else 0
        try:
            d = dt.datetime.fromtimestamp(int(ts) / 1000, tz=dt.timezone.utc).date()
            v = float(vol)
            a = float(quote_vol) if quote_vol else v * float(c)
            bars.append(Bar(d, float(o), float(h), float(l), float(c), v, a))
        except (ValueError, TypeError, OverflowError):
            continue
    bars = _clean_bars(bars)
    if len(bars) < MIN_BARS:
        raise ProviderError("MEXC 数据不足")
    return FetchResult("MEXC", symbol, "USDT", bars)


def _binance(base: str, timeout: int, proxy: str):
    symbol = f"{base}USDT"
    endpoints = ["https://data-api.binance.vision", "https://api.binance.com"]
    errors = []
    rows = []
    for endpoint in endpoints:
        rows = []
        start = 0
        try:
            for page in range(8):
                url = (
                    f"{endpoint}/api/v3/klines?symbol={symbol}&interval=1d"
                    f"&limit=1000&startTime={start}"
                )
                data = _http_json(url, timeout=timeout, proxy=proxy)
                if not isinstance(data, list):
                    raise ProviderError("返回格式异常")
                if not data:
                    break
                rows.extend(data)
                if len(data) < 1000:
                    break
                last_open = int(data[-1][0])
                if last_open <= start:
                    break
                start = last_open + 86400000
                time.sleep(0.15)
            if len(rows) >= MIN_BARS:
                break
        except ProviderError as exc:
            errors.append(f"{endpoint}: {exc}")
            rows = []
            continue
    if not rows:
        raise ProviderError("Binance 无数据（" + "；".join(errors) + "）")
    bars = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            ts, o, h, l, c, v = row[:6]
            quote_vol = row[7] if len(row) > 7 else 0
            d = dt.datetime.fromtimestamp(int(ts) / 1000, tz=dt.timezone.utc).date()
            vol = float(v)
            amount = float(quote_vol) if quote_vol else vol * float(c)
            bars.append(Bar(d, float(o), float(h), float(l), float(c), vol, amount))
        except (ValueError, TypeError, OverflowError):
            continue
    bars = _clean_bars(bars)
    if len(bars) < MIN_BARS:
        raise ProviderError("Binance 数据不足")
    return FetchResult("Binance", symbol, "USDT", bars)


def _okx(base: str, timeout: int, proxy: str):
    inst = f"{base}-USDT"
    rows = []
    after = ""
    prev_oldest = None
    req_timeout = min(timeout, 10)
    for page in range(4):
        url = (
            "https://www.okx.com/api/v5/market/history-candles"
            f"?instId={inst}&bar=1D&limit=100"
        )
        if after:
            url += f"&after={after}"
        data = _http_json(url, timeout=req_timeout, proxy=proxy)
        if not isinstance(data, dict):
            raise ProviderError("OKX 返回格式异常")
        if str(data.get("code")) != "0":
            raise ProviderError(f"OKX: {data.get('msg') or data.get('code')}")
        batch = data.get("data") or []
        if not batch:
            break
        rows.extend(batch)
        oldest = int(batch[-1][0])
        if len(batch) < 100:
            break
        if prev_oldest is not None and oldest >= prev_oldest:
            break
        prev_oldest = oldest
        after = oldest
        time.sleep(0.08)
    bars = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            ts, o, h, l, c, vol = row[:6]
            quote_vol = row[7] if len(row) > 7 else 0
            d = dt.datetime.fromtimestamp(int(ts) / 1000, tz=dt.timezone.utc).date()
            v = float(vol)
            amount = float(quote_vol) if quote_vol else v * float(c)
            bars.append(Bar(d, float(o), float(h), float(l), float(c), v, amount))
        except (ValueError, TypeError, OverflowError):
            continue
    bars = _clean_bars(bars)
    if len(bars) < MIN_BARS:
        raise ProviderError("OKX 数据不足")
    return FetchResult("OKX", inst, "USDT", bars)


def _bitget(base: str, timeout: int, proxy: str):
    symbol = f"{base}USDT"
    rows = []
    end = ""
    prev_oldest = None
    req_timeout = min(timeout, 10)
    for page in range(4):
        url = (
            "https://api.bitget.com/api/v2/spot/market/candles"
            f"?symbol={symbol}&granularity=1day&limit=300"
        )
        if end:
            url += f"&endTime={end}"
        data = _http_json(url, timeout=req_timeout, proxy=proxy)
        if not isinstance(data, dict):
            raise ProviderError("Bitget 返回格式异常")
        if str(data.get("code")) != "00000":
            raise ProviderError(f"Bitget: {data.get('msg') or data.get('code')}")
        batch = data.get("data") or []
        if not batch:
            break
        rows.extend(batch)
        oldest = int(batch[0][0])
        if len(batch) < 300:
            break
        if prev_oldest is not None and oldest >= prev_oldest:
            break
        prev_oldest = oldest
        end = oldest - 1
        time.sleep(0.08)
    bars = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            ts, o, h, l, c, vol = row[:6]
            quote_vol = row[6] if len(row) > 6 else 0
            d = dt.datetime.fromtimestamp(int(ts) / 1000, tz=dt.timezone.utc).date()
            v = float(vol)
            amount = float(quote_vol) if quote_vol else v * float(c)
            bars.append(Bar(d, float(o), float(h), float(l), float(c), v, amount))
        except (ValueError, TypeError, OverflowError):
            continue
    bars = _clean_bars(bars)
    if len(bars) < MIN_BARS:
        raise ProviderError("Bitget 数据不足")
    return FetchResult("Bitget", symbol, "USDT", bars)


# ---------- 分钟线 ----------

INTERVALS = {
    "1m": {
        "ms": 60_000, "binance": "1m", "bitfinex": "1m", "bitget": "1min",
        "mexc": "1m", "kucoin": "1min", "okx": "1m",
    },
    "3m": {
        "ms": 180_000, "binance": "3m", "bitget": "3min",
        "kucoin": "3min", "okx": "3m",
    },
    "5m": {
        "ms": 300_000, "binance": "5m", "bitfinex": "5m", "bitget": "5min",
        "mexc": "5m", "kucoin": "5min", "okx": "5m",
    },
    "15m": {
        "ms": 900_000, "binance": "15m", "bitfinex": "15m", "bitget": "15min",
        "mexc": "15m", "kucoin": "15min", "okx": "15m",
    },
    "30m": {
        "ms": 1_800_000, "binance": "30m", "bitfinex": "30m", "bitget": "30min",
        "mexc": "30m", "kucoin": "30min", "okx": "30m",
    },
    "1h": {
        "ms": 3_600_000, "binance": "1h", "bitfinex": "1h", "bitget": "1h",
        "mexc": "60m", "kucoin": "1hour", "okx": "1H",
    },
    "2h": {
        "ms": 7_200_000, "binance": "2h", "bitget": "2h",
        "kucoin": "2hour", "okx": "2H",
    },
    "4h": {
        "ms": 14_400_000, "binance": "4h", "bitget": "4h",
        "mexc": "4h", "kucoin": "4hour", "okx": "4H",
    },
    "6h": {
        "ms": 21_600_000, "binance": "6h", "bitfinex": "6h", "bitget": "6h",
        "kucoin": "6hour", "okx": "6H",
    },
    "8h": {
        "ms": 28_800_000, "binance": "8h", "kucoin": "8hour",
    },
    "12h": {
        "ms": 43_200_000, "binance": "12h", "bitfinex": "12h", "bitget": "12h",
        "kucoin": "12hour", "okx": "12H",
    },
    "1d": {
        "ms": 86_400_000, "binance": "1d", "bitfinex": "1D", "bitget": "1day",
        "mexc": "1d", "kucoin": "1day", "okx": "1D",
    },
    "1w": {
        "ms": 604_800_000, "binance": "1w", "bitfinex": "1W", "bitget": "1week",
        "mexc": "1W", "kucoin": "1week", "okx": "1W",
    },
}

def _ts(ms: int) -> dt.datetime:
    return dt.datetime.fromtimestamp(int(ms) / 1000, tz=dt.timezone.utc).replace(tzinfo=None)


def _clean_minute_bars(bars: Iterable[Bar]) -> list[Bar]:
    by_ts: dict[dt.datetime, Bar] = {}
    for bar in bars:
        if bar.ts is None:
            continue
        if not all(isinstance(x, (int, float)) for x in (bar.open, bar.high, bar.low, bar.close)):
            continue
        if not all(x > 0 for x in (bar.open, bar.high, bar.low, bar.close)):
            continue
        high = max(bar.high, bar.open, bar.close, bar.low)
        low = min(bar.low, bar.open, bar.close, bar.high)
        amount = bar.amount if bar.amount > 0 else bar.volume * bar.close
        by_ts[bar.ts] = Bar(
            date=bar.ts.date(),
            open=float(bar.open),
            high=float(high),
            low=float(low),
            close=float(bar.close),
            volume=max(0.0, float(bar.volume)),
            amount=max(0.0, float(amount)),
            ts=bar.ts,
        )
    return [by_ts[t] for t in sorted(by_ts)]


def _binance_klines(base: str, interval: str, start_ms: int, end_ms: int,
                    timeout: int, proxy: str,
                    progress: Callable[[int], None] | None = None) -> list[Bar]:
    spec = INTERVALS[interval]
    symbol = f"{base}USDT"
    endpoints = ["https://data-api.binance.vision", "https://api.binance.com"]
    errors = []
    for endpoint in endpoints:
        rows: list = []
        cursor = start_ms
        try:
            for _ in range(200):
                url = (
                    f"{endpoint}/api/v3/klines?symbol={symbol}"
                    f"&interval={spec['binance']}&limit=1000&startTime={cursor}"
                )
                data = _minute_json(url, timeout, proxy)
                if not isinstance(data, list):
                    raise ProviderError("返回格式异常")
                if not data:
                    break
                rows.extend(data)
                if progress:
                    progress(len(rows))
                last = int(data[-1][0])
                if last < cursor:
                    break
                if len(data) < 1000:
                    break
                cursor = last + spec["ms"]
                if cursor >= end_ms:
                    break
                time.sleep(0.12)
            if len(rows) >= 2:
                break
        except ProviderError as exc:
            errors.append(f"{endpoint}: {exc}")
            rows = []
    if not rows:
        raise ProviderError("Binance 无数据（" + "；".join(errors) + "）")
    bars = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            ts, o, h, l, c, v = row[:6]
            quote_vol = row[7] if len(row) > 7 else 0
            vol = float(v)
            amount = float(quote_vol) if quote_vol else vol * float(c)
            bars.append(Bar(_ts(ts).date(), float(o), float(h), float(l), float(c),
                            vol, amount, ts=_ts(ts)))
        except (ValueError, TypeError, OverflowError):
            continue
    return _clean_minute_bars(bars)


def _bitget_klines(base: str, interval: str, start_ms: int, end_ms: int,
                   timeout: int, proxy: str,
                   progress: Callable[[int], None] | None = None) -> list[Bar]:
    spec = INTERVALS[interval]
    symbol = f"{base}USDT"
    rows: list = []
    end = end_ms
    for _ in range(200):
        url = (
            "https://api.bitget.com/api/v2/spot/market/candles"
            f"?symbol={symbol}&granularity={spec['bitget']}&limit=1000&endTime={end}"
        )
        data = _minute_json(url, timeout, proxy)
        if not isinstance(data, dict):
            raise ProviderError("Bitget 返回格式异常")
        if str(data.get("code")) != "00000":
            raise ProviderError(f"Bitget: {data.get('msg') or data.get('code')}")
        batch = data.get("data") or []
        if not batch:
            break
        rows.extend(batch)
        if progress:
            progress(len(rows))
        oldest = min(int(r[0]) for r in batch)
        if oldest <= start_ms or len(batch) < 2:
            break
        end = oldest - 1
        time.sleep(0.1)
    if len(rows) < 2:
        raise ProviderError("Bitget 数据不足")
    bars = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            ts, o, h, l, c, vol = row[:6]
            quote_vol = row[6] if len(row) > 6 else 0
            v = float(vol)
            amount = float(quote_vol) if quote_vol else v * float(c)
            bars.append(Bar(_ts(ts).date(), float(o), float(h), float(l), float(c),
                            v, amount, ts=_ts(ts)))
        except (ValueError, TypeError, OverflowError):
            continue
    return _clean_minute_bars(bars)


def _mexc_klines(base: str, interval: str, start_ms: int, end_ms: int,
                 timeout: int, proxy: str,
                 progress: Callable[[int], None] | None = None) -> list[Bar]:
    spec = INTERVALS[interval]
    symbol = f"{base}USDT"
    rows: list = []
    cursor = start_ms
    for _ in range(200):
        url = (
            "https://api.mexc.com/api/v3/klines?"
            + urllib.parse.urlencode({
                "symbol": symbol, "interval": spec["mexc"],
                "limit": 1000, "startTime": cursor,
            })
        )
        data = _minute_json(url, timeout, proxy)
        if not isinstance(data, list):
            raise ProviderError(f"MEXC: {data}")
        if not data:
            break
        rows.extend(data)
        if progress:
            progress(len(rows))
        last = int(data[-1][0])
        if last < cursor or len(data) < 1000:
            break
        cursor = last + spec["ms"]
        if cursor >= end_ms:
            break
        time.sleep(0.1)
    if len(rows) < 2:
        raise ProviderError("MEXC 数据不足")
    bars = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            ts, o, h, l, c, vol = row[:6]
            quote_vol = row[7] if len(row) > 7 else 0
            v = float(vol)
            amount = float(quote_vol) if quote_vol else v * float(c)
            bars.append(Bar(_ts(ts).date(), float(o), float(h), float(l), float(c),
                            v, amount, ts=_ts(ts)))
        except (ValueError, TypeError, OverflowError):
            continue
    return _clean_minute_bars(bars)


def _kucoin_klines(base: str, interval: str, start_ms: int, end_ms: int,
                   timeout: int, proxy: str,
                   progress: Callable[[int], None] | None = None) -> list[Bar]:
    spec = INTERVALS[interval]
    symbol = f"{base}-USDT"
    rows: list = []
    end_at = end_ms // 1000
    for _ in range(200):
        params = urllib.parse.urlencode({
            "type": spec["kucoin"], "symbol": symbol,
            "startAt": start_ms // 1000, "endAt": end_at,
        })
        data = _minute_json("https://api.kucoin.com/api/v1/market/candles?" + params,
                            timeout, proxy)
        if not isinstance(data, dict):
            raise ProviderError("KuCoin 返回格式异常")
        if str(data.get("code")) != "200000":
            raise ProviderError(f"KuCoin: {data.get('msg') or data.get('code')}")
        batch = data.get("data") or []
        if not batch:
            break
        rows.extend(batch)
        if progress:
            progress(len(rows))
        oldest = min(int(r[0]) for r in batch)
        if oldest * 1000 <= start_ms or len(batch) < 2:
            break
        end_at = oldest - 1
        time.sleep(0.1)
    if len(rows) < 2:
        raise ProviderError("KuCoin 数据不足")
    bars = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            ts, o, c, h, l, vol = row[:6]
            turnover = row[6] if len(row) > 6 else 0
            v = float(vol)
            amount = float(turnover) if turnover else v * float(c)
            bars.append(Bar(_ts(ts).date(), float(o), float(h), float(l), float(c),
                            v, amount, ts=_ts(ts)))
        except (ValueError, TypeError, OverflowError):
            continue
    return _clean_minute_bars(bars)


def _okx_klines(base: str, interval: str, start_ms: int, end_ms: int,
                timeout: int, proxy: str,
                progress: Callable[[int], None] | None = None) -> list[Bar]:
    spec = INTERVALS[interval]
    inst = f"{base}-USDT"
    rows: list = []
    after = ""
    req_timeout = min(timeout, 10)
    for _ in range(300):
        url = (
            "https://www.okx.com/api/v5/market/history-candles"
            f"?instId={inst}&bar={spec['okx']}&limit=100"
        )
        if after:
            url += f"&after={after}"
        data = _minute_json(url, req_timeout, proxy)
        if not isinstance(data, dict):
            raise ProviderError("OKX 返回格式异常")
        if str(data.get("code")) != "0":
            raise ProviderError(f"OKX: {data.get('msg') or data.get('code')}")
        batch = data.get("data") or []
        if not batch:
            break
        rows.extend(batch)
        if progress:
            progress(len(rows))
        oldest = int(batch[-1][0])
        if oldest <= start_ms or len(batch) < 100:
            break
        after = oldest
        time.sleep(0.06)
    if len(rows) < 2:
        raise ProviderError("OKX 数据不足")
    bars = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            ts, o, h, l, c, vol = row[:6]
            quote_vol = row[7] if len(row) > 7 else 0
            v = float(vol)
            amount = float(quote_vol) if quote_vol else v * float(c)
            bars.append(Bar(_ts(ts).date(), float(o), float(h), float(l), float(c),
                            v, amount, ts=_ts(ts)))
        except (ValueError, TypeError, OverflowError):
            continue
    return _clean_minute_bars(bars)


def _bitfinex_klines(base: str, interval: str, start_ms: int, end_ms: int,
                     timeout: int, proxy: str,
                     progress: Callable[[int], None] | None = None) -> list[Bar]:
    spec = INTERVALS[interval]
    if not spec.get("bitfinex"):
        raise ProviderError(f"Bitfinex 不支持 {interval}")
    pair = f"t{base}USD"
    rows: list = []
    cursor = start_ms
    for _ in range(30):
        url = (
            f"https://api-pub.bitfinex.com/v2/candles/trade:{spec['bitfinex']}:{pair}/hist"
            f"?limit=10000&sort=1&start={cursor}&end={end_ms}"
        )
        data = _minute_json(url, timeout, proxy)
        if not isinstance(data, list) or not data:
            break
        if isinstance(data[0], str):
            raise ProviderError(f"Bitfinex: {data}")
        rows.extend(data)
        if progress:
            progress(len(rows))
        newest = max(int(r[0]) for r in data if isinstance(r, list) and r)
        if newest <= cursor or len(data) < 10000:
            break
        cursor = newest + 1
        time.sleep(0.1)
    if len(rows) < 2:
        raise ProviderError("Bitfinex 无数据")
    bars = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            ts, o, c, h, l, v = row[:6]
            vol = float(v)
            bars.append(Bar(_ts(ts).date(), float(o), float(h), float(l), float(c),
                            vol, vol * float(c), ts=_ts(ts)))
        except (ValueError, TypeError, OverflowError):
            continue
    return _clean_minute_bars(bars)


def _openmarket_klines(
    base: str, interval: str, start_ms: int, end_ms: int,
    timeout: int, proxy: str, progress: Callable[[int], None] | None = None,
    key: str = "",
) -> list[Bar]:
    bars, _ = _openmarket_candles(
        base, interval, start_ms, end_ms, timeout, proxy, key
    )
    if progress:
        progress(len(bars))
    return bars


def fetch_klines(
    symbol: str,
    interval: str = "5m",
    days: int = 30,
    timeout: int = 25,
    proxy: str = "",
    min_bars: int = 100,
    progress: Callable[[str, int, int], None] | None = None,
    openmarket_key: str = "",
) -> FetchResult:
    """抓取分钟线。按 Binance → Bitget → MEXC → KuCoin → OKX 的顺序尝试。"""
    if interval not in INTERVALS:
        raise ProviderError(f"暂不支持周期 {interval}")
    base, _ = normalize_symbol(symbol)
    days = max(1, min(int(days), 365))
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - days * 86400 * 1000
    spec = INTERVALS[interval]
    total_bars = max(1, int(days * 86_400_000 / spec["ms"]))
    providers = [
        ("Binance", _binance_klines, "binance"),
        ("Bitfinex", _bitfinex_klines, "bitfinex"),
        ("Bitget", _bitget_klines, "bitget"),
        ("MEXC", _mexc_klines, "mexc"),
        ("KuCoin", _kucoin_klines, "kucoin"),
        ("OKX", _okx_klines, "okx"),
        (
            "OpenMarket",
            lambda b, i, s, e, t, p, pr: _openmarket_klines(
                b, i, s, e, t, p, pr, openmarket_key
            ),
            "openmarket",
        ),
    ]
    errors: list[str] = []
    started = time.time()
    deadline = started + 110
    for name, func, key in providers:
        if key == "openmarket":
            if not openmarket_key or interval not in OPENMARKET_INTERVALS:
                continue
        elif not spec.get(key):
            continue
        if time.time() > deadline:
            errors.append(f"{name}: 跳过（总耗时超过 110 秒）")
            continue

        def _report(got: int, _name: str = name) -> None:
            if progress:
                try:
                    progress(_name, got, total_bars)
                except Exception:
                    pass

        _report(0)
        try:
            left = max(8, min(timeout, int(deadline - time.time())))
            bars = func(base, interval, start_ms, now_ms, left, proxy, _report)
            if len(bars) >= min_bars:
                if name == "Bitfinex":
                    pair, quote = f"t{base}USD", "USD"
                elif name in ("KuCoin", "OKX"):
                    pair, quote = f"{base}-USDT", "USDT"
                else:
                    pair, quote = f"{base}USDT", "USDT"
                return FetchResult(name, pair, quote, bars)
            errors.append(f"{name}: 数据不足（{len(bars)} 根）")
        except ProviderError as exc:
            errors.append(f"{name}: {exc}")
        except Exception as exc:
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
    raise ProviderError(
        f"没有找到 {base} 的 {interval} 数据。" + chr(10) + chr(10).join(errors)
    )


def fetch_daily(
    symbol: str,
    quote: str = "AUTO",
    timeout: int = 25,
    proxy: str = "",
    source: str = "auto",
    openmarket_key: str = "",
) -> FetchResult:
    base, embedded_quote = normalize_symbol(symbol)
    q = (quote or "AUTO").strip().upper()
    if q not in ("AUTO", "USD", "USDT"):
        raise ProviderError(f"暂不支持计价货币 {quote}，请用 AUTO、USD 或 USDT")
    # 币种字符串里写了计价货币（如 XMRUSDT）时以它为准；
    # 否则使用下拉框的选择，AUTO 表示所有平台都查。
    if embedded_quote != "AUTO":
        q = embedded_quote

    candidates: list[tuple[str, Callable[[str, int, str], FetchResult]]] = []
    if q in ("AUTO", "USD"):
        candidates += [("Bitfinex", _bitfinex), ("Kraken", _kraken)]
    if q in ("AUTO", "USDT"):
        candidates += [
            ("Binance", _binance),
            ("OKX", _okx),
            ("Bitget", _bitget),
            ("KuCoin", _kucoin),
            ("MEXC", _mexc),
        ]
    if openmarket_key:
        manual_om = (source or "").strip().lower() == "openmarket"
        om_days = _openmarket_history_days(openmarket_key, timeout, proxy)
        if manual_om or om_days >= MIN_BARS:
            candidates.append(
                ("OpenMarket", lambda b, t, p: _openmarket(b, t, p, openmarket_key))
            )

    seen: set[str] = set()
    unique: list[tuple[str, Callable[[str, int, str], FetchResult]]] = []
    for name, func in candidates:
        if name not in seen:
            seen.add(name)
            unique.append((name, func))
    wanted = (source or "auto").strip().lower()
    if wanted not in ("auto", "自动", "自动（数据最多）"):
        unique = [(name, func) for name, func in unique if name.lower() == wanted]
        if not unique:
            raise ProviderError(
                f"数据源 {source} 不可用；请检查计价货币，或先设置 OpenMarket API Key。"
            )
    if not unique:
        raise ProviderError("没有可用的数据源")

    # 各家并行查询，单家限时，最后选历史 K 线最多的一家。
    per_timeout = max(8, min(int(timeout), 15))
    results: list[FetchResult] = []
    errors: list[str] = []

    def run(name: str, func: Callable[[str, int, str], FetchResult]):
        try:
            res = func(base, per_timeout, proxy)
            if len(res.bars) >= MIN_BARS:
                return name, res, ""
            return name, None, "数据不足"
        except ProviderError as exc:
            return name, None, str(exc)
        except Exception as exc:
            return name, None, f"{type(exc).__name__}: {exc}"

    with ThreadPoolExecutor(max_workers=len(unique)) as pool:
        futures = [pool.submit(run, name, func) for name, func in unique]
        for fut in as_completed(futures):
            name, res, err = fut.result()
            if res is not None:
                results.append(res)
            else:
                errors.append(f"{name}: {err}")

    if not results:
        raise ProviderError(
            "没有找到 " + base + " 的日线数据。" + chr(10) + chr(10).join(errors[-4:])
        )

    priority = {
        "Binance": 0,
        "OKX": 1,
        "Bitget": 2,
        "Bitfinex": 3,
        "KuCoin": 4,
        "Kraken": 5,
        "MEXC": 6,
        "OpenMarket": 7,
    }
    # 先比 K 线数量；数量相同，取历史起点更早的；再按平台优先级。
    results.sort(
        key=lambda r: (
            -len(r.bars),
            r.bars[0].date,
            priority.get(r.provider, 9),
        )
    )
    return results[0]
