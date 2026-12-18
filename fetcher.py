import logging
logger = logging.getLogger(__name__)

STOCK_ALIAS_MAP = {
    "NVDAUSDT": "NVDABUSDT", "TSLAUSDT": "TSLABUSDT", "AAPLUSDT": "AAPLBUSDT",
    "MSTRUSDT": "MSTRBUSDT", "AMZNUSDT": "AMZNBUSDT", "METAUSDT": "METABUSDT",
    "MSFTUSDT": "MSFTBUSDT", "GOOGLUSDT": "GOOGLBUSDT", "SPYUSDT": "SPYBUSDT",
    "QQQUSDT": "QQQBUSDT", "COINUSDT": "COINBUSDT", "AMDUSDT": "AMDBUSDT",
    "NFLXUSDT": "NFLXBUSDT", "BABAUSDT": "BABABUSDT",
}

STOCK_YFINANCE_MAP = {
    "NVDA": "NVDA", "NVDAB": "NVDA", "NVDAUSDT": "NVDA", "NVDABUSDT": "NVDA",
    "TSLA": "TSLA", "TSLAB": "TSLA", "TSLAUSDT": "TSLA", "TSLABUSDT": "TSLA",
    "AAPL": "AAPL", "AAPLB": "AAPL", "AAPLUSDT": "AAPL", "AAPLBUSDT": "AAPL",
    "MSTR": "MSTR", "MSTRB": "MSTR", "MSTRUSDT": "MSTR", "MSTRBUSDT": "MSTR",
    "AMZN": "AMZN", "AMZNB": "AMZN", "AMZNUSDT": "AMZN", "AMZNBUSDT": "AMZN",
    "META": "META", "METAB": "META", "METAUSDT": "META", "METABUSDT": "META",
    "MSFT": "MSFT", "MSFTB": "MSFT", "MSFTUSDT": "MSFT", "MSFTBUSDT": "MSFT",
    "GOOGL": "GOOGL", "GOOGLB": "GOOGL", "GOOGLUSDT": "GOOGL", "GOOGLBUSDT": "GOOGL",
    "SPY": "SPY", "SPYB": "SPY", "SPYUSDT": "SPY", "SPYBUSDT": "SPY",
    "QQQ": "QQQ", "QQQB": "QQQ", "QQQUSDT": "QQQ", "QQQBUSDT": "QQQ",
    "COIN": "COIN", "COINB": "COIN", "COINUSDT": "COIN", "COINBUSDT": "COIN",
    "AMD": "AMD", "AMDB": "AMD", "AMDUSDT": "AMD", "AMDBUSDT": "AMD",
    "NFLX": "NFLX", "NFLXB": "NFLX", "NFLXUSDT": "NFLX", "NFLXBUSDT": "NFLX",
    "BABA": "BABA", "BABAB": "BABA", "BABAUSDT": "BABA", "BABABUSDT": "BABA",
    # Commodities mapping to Yahoo Finance futures / benchmark tickers
    "NATGAS": "NG=F", "NATGASUSDT": "NG=F", "NATGASUSD": "NG=F",
    "CL": "CL=F", "CLUSDT": "CL=F", "CLUSD": "CL=F", "CRUDEOIL": "CL=F", "CRUDEOILUSDT": "CL=F", "OILUSDT": "CL=F",
    "XAG": "SI=F", "XAGUSDT": "SI=F", "XAGUSD": "SI=F", "SILVERUSDT": "SI=F",
    "BZ": "BZ=F", "BZUSDT": "BZ=F", "BRENT": "BZ=F", "BRENTUSDT": "BZ=F",
}

def _fetch_stock_yfinance_sync(ticker: str, interval: str, limit: int = 100):
    """Fallback fetcher for US Equities via yfinance when exchange token candle is unavailable."""
    try:
        import yfinance as yf
        import pandas as pd
        interval_map = {
            "5m": ("5d", "5m"), "15m": ("5d", "15m"), "30m": ("5d", "30m"),
            "1h": ("60d", "1h"), "4h": ("60d", "1h"), "1d": ("1y", "1d"), "1w": ("2y", "1wk")
        }
        period, itv = interval_map.get(interval.lower(), ("60d", "1h"))
        t = yf.Ticker(ticker)
        df = t.history(period=period, interval=itv)
        if df is not None and len(df) > 0:
            if interval.lower() == "4h":
                agg = {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
                df = df.resample("4h").agg(agg).dropna()
            df = df[["Open", "High", "Low", "Close", "Volume"]].copy()
            df.columns = ["open", "high", "low", "close", "volume"]
            df.index = df.index.tz_convert("UTC") if df.index.tz is not None else df.index.tz_localize("UTC")
            df.index.name = "timestamp"
            res_df = df.astype(float)
            return res_df.iloc[-limit:] if (limit and len(res_df) > limit) else res_df
    except Exception as e:
        logger.debug(f"yfinance fallback error for {ticker}: {e}")
    return None

"""
fetcher.py — Fetch OHLCV data from Binance Futures API via direct async HTTP calls.
Provides complete coverage for Futures USDT contracts (AIN/USDT, BTC/USDT, SOL/USDT, etc.).
"""

import ccxt
import pandas as pd
import asyncio
import aiohttp
import logging
import time
from config import OHLCV_LIMIT, MAX_PAIRS, TIMEFRAMES, clean_contract_symbol

logger = logging.getLogger(__name__)

# Lazy ccxt exchange instance for Binance Futures (only created if get_top_volume_pairs is called)
_binance_exchange = None


def _get_binance_exchange():
    global _binance_exchange
    if _binance_exchange is None:
        _binance_exchange = ccxt.binance({
            "enableRateLimit": True,
            "options": {"defaultType": "future"},
        })
    return _binance_exchange

_cached_pairs = []
_last_fetch_time = 0.0
CACHE_DURATION_SECONDS = 3600.0  # Cache volume ranking for 1 hour
_cached_fapi_crypto_symbols = set()
_last_fapi_exinfo_time = 0.0
_FAPI_EXINFO_TTL_SECONDS = 21600.0  # 6 hours

_TRADFI_COMMODITY_BASES = {
    "XAU", "XAUT", "GOLD", "XAG", "SILVER", "NATGAS", "CL", "OIL", "WTI", "BRENT", "BZ",
    "COPPER", "BRONZE", "HG", "XPD", "XPT", "PALLADIUM", "PLATINUM", "PAXG",
}
_TRADFI_EQUITY_EXTRA_BASES = {
    "INTC", "AMD", "BABA", "DIS", "PYPL", "BA", "XOM", "SOXL", "SOXS",
    "SNDK", "SKHY", "SKHYNIX", "KORU", "SPCX", "MU", "SNXX", "ANT", "CRCL",
    "EWY", "TQQQ", "SAMSUNG",
}
_STABLE_PREFIXES = ("USD", "EUR", "GBP", "CAD", "JPY", "CHF", "BRL")
_KNOWN_STABLES = {
    "U", "USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDD", "RLUSD", "RWUSD", "BFUSD", "LDUSD",
    "AEUR", "PYUSD", "USDE", "USD1", "USD0", "USDS", "WBTC", "CBETH", "WBETH", "STETH", "SUSD", "XUSD",
    "AUD", "AUDS", "AUDC", "AUDD", "AUDT", "TRY", "TRYB",
}


def is_non_crypto_futures_symbol(symbol: str) -> bool:
    """Return True for stablecoins, commodities, PAXG, and TradFi/US/KR equity tokens."""
    if not symbol:
        return True
    from config import clean_contract_symbol, extract_base_asset, is_commodity_symbol, is_us_stock_token
    clean = clean_contract_symbol(symbol)
    base = extract_base_asset(clean)
    if not base:
        return True
    if "PAXG" in clean or base in _KNOWN_STABLES or base.endswith("USD") or any(base.startswith(p) for p in _STABLE_PREFIXES):
        return True
    if base in _TRADFI_COMMODITY_BASES or is_commodity_symbol(clean):
        return True
    if (
        base in _TRADFI_EQUITY_EXTRA_BASES
        or (len(base) > 3 and base.endswith("B") and base[:-1] in _TRADFI_EQUITY_EXTRA_BASES)
        or is_us_stock_token(clean)
    ):
        return True
    return False


def _get_fapi_crypto_symbols(now: float) -> set | None:
    """Return active USDT PERPETUAL COIN symbols from Binance Futures exchangeInfo (6h cached)."""
    global _cached_fapi_crypto_symbols, _last_fapi_exinfo_time
    if _cached_fapi_crypto_symbols and (now - _last_fapi_exinfo_time < _FAPI_EXINFO_TTL_SECONDS):
        return _cached_fapi_crypto_symbols
    try:
        import urllib.request
        import json
        req = urllib.request.Request(
            "https://fapi.binance.com/fapi/v1/exchangeInfo",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            info = json.loads(resp.read().decode("utf-8"))
        coins = {
            s["symbol"].upper()
            for s in info.get("symbols", [])
            if s.get("status") == "TRADING"
            and s.get("contractType") == "PERPETUAL"
            and s.get("underlyingType") == "COIN"
            and s.get("quoteAsset") == "USDT"
            and s.get("symbol", "").endswith("USDT")
        }
        if coins:
            _cached_fapi_crypto_symbols = coins
            _last_fapi_exinfo_time = now
            return coins
    except Exception:
        pass
    return _cached_fapi_crypto_symbols or None


def get_top_pairs_by_volume(top_n: int = 100) -> list:
    """Return top N active USDT crypto perpetual pairs ranked by 24H quote volume (cached for 1 hour)."""
    global _cached_pairs, _last_fetch_time
    now = time.time()

    # Return cached list if valid
    if _cached_pairs and (now - _last_fetch_time < CACHE_DURATION_SECONDS):
        return _cached_pairs if (top_n is None or top_n <= 0) else _cached_pairs[:top_n]

    try:
        # Fetch 24h ticker data directly from Binance Futures API first so Spot/TradFi pairs never hijack Top 25
        import urllib.request
        import json

        ticker_urls = [
            ("https://fapi.binance.com/fapi/v1/ticker/24hr", True),
            ("https://data-api.binance.vision/api/v3/ticker/24hr", False),
            ("https://api.binance.me/api/v3/ticker/24hr", False),
        ]
        raw_data = None
        from_fapi = False
        for u, is_fapi_url in ticker_urls:
            try:
                req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    raw_data = json.loads(resp.read().decode("utf-8"))
                    if raw_data and isinstance(raw_data, list):
                        from_fapi = is_fapi_url
                        break
            except Exception:
                continue

        if not raw_data:
            raise RuntimeError("All ticker endpoints failed")

        fapi_crypto_set = _get_fapi_crypto_symbols(now) if from_fapi else None
        pairs = []
        for item in raw_data:
            sym = item.get("symbol", "").upper()
            if not sym.endswith("USDT"):
                continue
            if fapi_crypto_set is not None and sym not in fapi_crypto_set:
                continue
            if is_non_crypto_futures_symbol(sym):
                continue
            quote_vol = float(item.get("quoteVolume") or 0.0)
            if quote_vol >= 5000000.0:  # Minimum $5M 24h quote volume
                base_coin = sym[:-4]
                pairs.append((f"{base_coin}/USDT", quote_vol))

        pairs.sort(key=lambda x: x[1], reverse=True)
        top = [p[0] for p in pairs]

        if top:
            _cached_pairs = top
            _last_fetch_time = now
            logger.info(f"Refreshed top Futures pairs volume list from Binance (found {len(pairs)} pure crypto pairs >= $5M USDT volume).")
            return top if (top_n is None or top_n <= 0) else top[:top_n]

    except Exception as e:
        logger.error(f"Failed to fetch Futures tickers directly: {e}. Trying ccxt fallback...")

    try:
        ex = _get_binance_exchange()
        markets = ex.load_markets()
        tickers = ex.fetch_tickers()

        pairs = []
        for symbol, market in markets.items():
            if (market.get("quote") == "USDT"
                    and market.get("active", False)
                    and "/" in symbol
                    and not is_non_crypto_futures_symbol(symbol)):
                ticker = tickers.get(symbol, {})
                quote_vol = float(ticker.get("quoteVolume") or 0.0)
                if quote_vol >= 5000000.0:
                    pairs.append((symbol, quote_vol))

        pairs.sort(key=lambda x: x[1], reverse=True)
        top = [p[0] for p in pairs]

        if top:
            _cached_pairs = top
            _last_fetch_time = now
            logger.info(f"Refreshed top pairs volume list from Binance via ccxt (found {len(pairs)} pairs).")
            return top if (top_n is None or top_n <= 0) else top[:top_n]

    except Exception as e2:
        logger.error(f"ccxt fallback failed: {e2}")
        if _cached_pairs:
            return _cached_pairs if (top_n is None or top_n <= 0) else _cached_pairs[:top_n]
        return []

    return _cached_pairs if (top_n is None or top_n <= 0) else _cached_pairs[:top_n]


_ohlcv_cache = {}
_ohlcv_cache_limits = {}
_inflight_ohlcv_locks = {}


def _get_valid_cached_ohlcv(cache_key: str, limit: int, ttl: float, now: float):
    """Return cached OHLCV DataFrame slice only when fresh and satisfying requested limit."""
    if cache_key not in _ohlcv_cache:
        return None
    entry = _ohlcv_cache[cache_key]
    cached_df, cached_time = entry[0], entry[1]
    if now - cached_time >= ttl:
        return None
    meta = _ohlcv_cache_limits.get(cache_key)
    req_lim = meta[0] if (meta and meta[1] == id(cached_df)) else len(cached_df)
    if limit and len(cached_df) < limit and req_lim < limit:
        return None
    return cached_df.iloc[-limit:] if (limit and len(cached_df) > limit) else cached_df


def _set_cached_ohlcv(cache_key: str, df: pd.DataFrame, limit: int) -> None:
    """Store OHLCV DataFrame in 2-tuple cache and record its requested limit depth."""
    _ohlcv_cache[cache_key] = (df, time.time())
    _ohlcv_cache_limits[cache_key] = (int(limit) if limit else len(df), id(df))


def _get_ohlcv_lock(cache_key: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    full_key = (id(loop), cache_key)
    lock = _inflight_ohlcv_locks.get(full_key)
    if lock is None:
        if len(_inflight_ohlcv_locks) > 2000:
            for k_idle in [k for k, lk in list(_inflight_ohlcv_locks.items()) if not lk.locked()]:
                _inflight_ohlcv_locks.pop(k_idle, None)
        lock = asyncio.Lock()
        _inflight_ohlcv_locks[full_key] = lock
    return lock


# ── COMMODITIES & GOLD ROUTING: */USDT -> BINANCE FUTURES / BYBIT / BITGET / GATE PERPS ─
SPOT_GOLD_MAP = {
    "XAU/USD":   "XAU/USD",
    "XAUUSD":    "XAU/USD",
    "XAUT/USDT": "XAUT/USDT",  # Live Tether Gold Token
    "XAUTUSDT":  "XAUT/USDT",
}

_USDT_COMMODITY_PERP_SYMBOLS = {
    "XAUUSDT", "XAGUSDT", "CLUSDT", "NATGASUSDT", "BZUSDT"
}

_BYBIT_INTERVAL_MAP = {
    "3m": "3",
    "5m": "5",
    "15m": "15",
    "30m": "30",
    "1h": "60",
    "4h": "240",
    "1d": "D",
    "1w": "W",
}

_BITGET_INTERVAL_MAP = {
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1H",
    "4h": "4H",
    "1d": "1Dutc",
    "1w": "1Wutc",
}


async def _fetch_usdt_commodity_futures_ohlcv_async(
    session: aiohttp.ClientSession,
    symbol: str,
    interval: str,
    limit: int = 100,
    headers: dict = None,
):
    """
    Fetches live /USDT Commodity Perpetual Futures (XAUUSDT, XAGUSDT, CLUSDT, NATGASUSDT, BZUSDT)
    OHLCV strictly matching Shark Exchange USDT perp pricing:
      1. Binance USD-M Futures (fapi.binance.com) — primary
      2. Bybit Linear Futures (api.bybit.com) — cloud-resilient perp fallback (XAU/XAG/CL/BZ)
      3. Bitget USDT Futures (api.bitget.com) — full perp fallback incl. NATGASUSDT
      4. Gate.io USDT Futures (api.gateio.ws) — secondary perp fallback (XAU/XAG/CL/BZ)
    Never substitutes Spot OANDA CFD / CME futures for /USDT perpetual trading candles.
    """
    hdrs = headers or {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    itv_lower = str(interval or "1h").lower()
    lim = int(limit or 100)
    fut_sym = str(symbol or "XAUUSDT").upper().replace("/", "").replace("-", "").split(":")[0]
    if fut_sym.endswith("_USDT"):
        fut_sym = fut_sym.replace("_", "")

    # 1. Primary: Binance USD-M Futures (XAUUSDT, XAGUSDT, CLUSDT, NATGASUSDT, BZUSDT)
    fapi_url = f"https://fapi.binance.com/fapi/v1/klines?symbol={fut_sym}&interval={itv_lower}&limit={lim}"
    try:
        async with session.get(fapi_url, headers=hdrs, timeout=5) as resp:
            if resp.status == 200:
                raw = await resp.json()
                if isinstance(raw, list) and len(raw) >= 5:
                    rows = [
                        [
                            x[0], x[1], x[2], x[3], x[4], x[5],
                            float(x[9]) if len(x) > 9 else (float(x[5]) * 0.5),
                        ]
                        for x in raw
                    ]
                    df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume", "taker_buy_vol"])
                    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
                    df = df.set_index("timestamp")
                    return df.astype(float)
    except Exception as e_fapi:
        logger.debug(f"Binance FAPI {fut_sym} fetch failed ({itv_lower}): {e_fapi}")

    # 2. Fallback: Bybit Linear Perpetual (same USDT perp basis, zero US datacenter 451 blocks)
    if fut_sym != "NATGASUSDT":
        bybit_itv = _BYBIT_INTERVAL_MAP.get(itv_lower, "60")
        bybit_url = f"https://api.bybit.com/v5/market/kline?category=linear&symbol={fut_sym}&interval={bybit_itv}&limit={lim}"
        try:
            async with session.get(bybit_url, headers=hdrs, timeout=5) as resp:
                if resp.status == 200:
                    payload = await resp.json()
                    items = ((payload or {}).get("result") or {}).get("list") or []
                    if isinstance(items, list) and len(items) >= 5:
                        rows = [
                            [
                                int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]),
                                float(x[5]), float("nan"),
                            ]
                            for x in items
                        ]
                        rows.sort(key=lambda r: r[0])
                        df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume", "taker_buy_vol"])
                        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
                        df = df.set_index("timestamp")
                        return df.astype(float)
        except Exception as e_bybit:
            logger.debug(f"Bybit Linear {fut_sym} fetch failed ({itv_lower}): {e_bybit}")

    # 3. Fallback: Bitget USDT-Futures (covers ALL USDT commodities incl. NATGASUSDT)
    bg_itv = _BITGET_INTERVAL_MAP.get(itv_lower, "1H")
    bg_url = f"https://api.bitget.com/api/v2/mix/market/candles?symbol={fut_sym}&productType=USDT-FUTURES&granularity={bg_itv}&limit={lim}"
    try:
        async with session.get(bg_url, headers=hdrs, timeout=5) as resp:
            if resp.status == 200:
                payload = await resp.json()
                items = (payload or {}).get("data") or []
                if isinstance(items, list) and len(items) >= 5:
                    rows = [
                        [
                            int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]),
                            float(x[5]), float("nan"),
                        ]
                        for x in items
                    ]
                    rows.sort(key=lambda r: r[0])
                    df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume", "taker_buy_vol"])
                    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
                    df = df.set_index("timestamp")
                    return df.astype(float)
    except Exception as e_bg:
        logger.debug(f"Bitget Futures {fut_sym} fetch failed ({itv_lower}): {e_bg}")

    # 4. Secondary Fallback: Gate.io USDT Perpetual
    if fut_sym != "NATGASUSDT":
        gate_sym = f"{fut_sym[:-4]}_USDT" if fut_sym.endswith("USDT") else fut_sym
        gate_url = f"https://api.gateio.ws/api/v4/futures/usdt/candlesticks?contract={gate_sym}&interval={itv_lower}&limit={lim}"
        try:
            async with session.get(gate_url, headers=hdrs, timeout=5) as resp:
                if resp.status == 200:
                    items = await resp.json()
                    if isinstance(items, list) and len(items) >= 5:
                        rows = [
                            [
                                int(float(x["t"]) * 1000), float(x["o"]), float(x["h"]), float(x["l"]), float(x["c"]),
                                float(x.get("v", 0.0)), float("nan"),
                            ]
                            for x in items
                        ]
                        rows.sort(key=lambda r: r[0])
                        df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume", "taker_buy_vol"])
                        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
                        df = df.set_index("timestamp")
                        return df.astype(float)
        except Exception as e_gate:
            logger.debug(f"Gate.io Futures {gate_sym} fetch failed ({itv_lower}): {e_gate}")

    return None


async def _fetch_xauusdt_futures_ohlcv_async(
    session: aiohttp.ClientSession,
    interval: str,
    limit: int = 100,
    headers: dict = None,
):
    """Backward-compatible wrapper for XAUUSDT Perpetual Futures OHLCV fetch."""
    return await _fetch_usdt_commodity_futures_ohlcv_async(session, "XAUUSDT", interval, limit, headers)

_bybit_exchange = None

def _get_bybit_instance():
    global _bybit_exchange
    if _bybit_exchange is None:
        import ccxt
        _bybit_exchange = ccxt.bybit({"enableRateLimit": True, "timeout": 8000})
    return _bybit_exchange

def _fetch_spot_gold_sync(symbol: str, interval: str, limit: int = 100):
    """
    Fetches real Spot Gold (XAU/USD) price from real-time Forex spot feed, NOT Bybit crypto XAUUSDT.
    For XAUT/USDT, fetches the actual Tether Gold token from exchange spot.
    """
    clean_sym = symbol.upper().strip()
    is_token = "XAUT" in clean_sym

    # 1. TOKEN GOLD (XAUT/USDT): Fetch Tether Gold Token from Bybit Spot
    if is_token:
        try:
            ex = _get_bybit_instance()
            tf = interval.lower()
            if tf in ["15m", "30m", "1h", "4h", "1d", "1w", "5m"]:
                candles = ex.fetch_ohlcv("XAUT/USDT", tf, limit=limit or 100)
                if candles and len(candles) >= 1:
                    import pandas as pd
                    df = pd.DataFrame(candles, columns=["timestamp", "open", "high", "low", "close", "volume"])
                    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
                    df = df.set_index("timestamp")
                    return df.astype(float)
        except Exception as e_tok:
            logger.warning(f"XAUT/USDT Token fetch error: {e_tok}")

    # 2. REAL SPOT GOLD (XAU/USD): Fetch live London/NY Spot Gold, strictly NOT Bybit XAUUSDT
    try:
        import urllib.request, json
        import yfinance as yf
        import pandas as pd

        # 1. Primary: Direct TradingView OANDA CFD feed (Standard benchmark for Exness, OANDA, MetaTrader)
        spot_px = None
        tv_candle = None
        try:
            url_tv = 'https://scanner.tradingview.com/cfd/scan'
            headers_tv = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
            tf_map = {'5m': '|5', '15m': '|15', '30m': '|30', '1h': '|60', '4h': '|240', '1d': ''}
            suffix = tf_map.get(interval.lower(), '|5')
            cols = ['close', f'close{suffix}', f'open{suffix}', f'high{suffix}', f'low{suffix}']
            payload = json.dumps({'symbols': {'tickers': ['OANDA:XAUUSD']}, 'columns': cols}).encode('utf-8')
            req_tv = urllib.request.Request(url_tv, data=payload, headers=headers_tv)
            res_tv = json.loads(urllib.request.urlopen(req_tv, timeout=3.5).read().decode('utf-8'))
            vals = res_tv['data'][0]['d']
            spot_px = float(vals[0])
            if vals[1] is not None and vals[2] is not None:
                tv_candle = {
                    'close': float(vals[1]),
                    'open': float(vals[2]),
                    'high': float(vals[3]),
                    'low': float(vals[4])
                }
        except Exception as e_tv:
            logger.debug(f"TradingView OANDA spot fetch skipped: {e_tv}")

        # 2. Secondary Spot Gold Fallback: api.gold-api.com (London/NY Institutional Spot)
        if not spot_px or spot_px < 1000:
            try:
                req = urllib.request.Request('https://api.gold-api.com/price/XAU', headers={'User-Agent': 'Mozilla/5.0'})
                r_spot = json.loads(urllib.request.urlopen(req, timeout=3.5).read())
                spot_px = float(r_spot.get('price', 0))
            except Exception as e_gapi:
                logger.debug(f"gold-api fallback error: {e_gapi}")

        # Fetch institutional candles
        interval_map = {
            "5m": ("5d", "5m"), "15m": ("5d", "15m"), "30m": ("5d", "30m"),
            "1h": ("60d", "1h"), "4h": ("60d", "1h"), "1d": ("1y", "1d"), "1w": ("2y", "1wk"),
        }
        period, itv = interval_map.get(interval.lower(), ("60d", "1h"))
        t = yf.Ticker("GC=F")
        df = t.history(period=period, interval=itv)
        if df is not None and len(df) > 0:
            if interval.lower() == "4h":
                agg = {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
                df = df.resample("4h").agg(agg).dropna()
            df = df[["Open", "High", "Low", "Close", "Volume"]].copy()
            df.columns = ["open", "high", "low", "close", "volume"]
            df.index = df.index.tz_convert("UTC") if df.index.tz is not None else df.index.tz_localize("UTC")
            df.index.name = "timestamp"
            res_df = df.astype(float)

            if spot_px and spot_px > 1000 and len(res_df) > 0:
                last_c = float(res_df['close'].iloc[-1])
                spread_offset = spot_px - last_c
                res_df[['open', 'high', 'low', 'close']] += spread_offset
                
                # If exact TradingView OANDA candle is available, align the live candle exactly
                if tv_candle:
                    res_df.iloc[-1, res_df.columns.get_loc('open')] = tv_candle['open']
                    res_df.iloc[-1, res_df.columns.get_loc('high')] = max(tv_candle['high'], res_df['high'].iloc[-1])
                    res_df.iloc[-1, res_df.columns.get_loc('low')] = min(tv_candle['low'], res_df['low'].iloc[-1])
                    res_df.iloc[-1, res_df.columns.get_loc('close')] = tv_candle['close']
                    logger.info(f"Loaded Real Spot XAU/USD (TradingView OANDA CFD): ${tv_candle['close']:.2f}")
                else:
                    logger.info(f"Loaded Real Spot XAU/USD: ${spot_px:.2f} (Forex Spot London/NY)")

            return res_df.iloc[-limit:] if (limit and len(res_df) > limit) else res_df
    except Exception as e_spot:
        logger.warning(f"Real Spot XAU/USD fetch error: {e_spot}. Trying fallback...")

    # Fallback to token if spot API is temporarily unreachable
    try:
        ex = _get_bybit_instance()
        tf = interval.lower()
        candles = ex.fetch_ohlcv("XAUT/USDT", tf, limit=limit or 100)
        if candles and len(candles) >= 1:
            import pandas as pd
            df = pd.DataFrame(candles, columns=["timestamp", "open", "high", "low", "close", "volume"])
            df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
            df.set_index("timestamp", inplace=True)
            return df.astype(float)
    except Exception as e_fb:
        logger.error(f"Fallback gold fetch error: {e_fb}")

    return None

def _fetch_commodity_sync(symbol: str, interval: str, limit: int = 100):
    """
    Fetches real-time institutional commodity candles:
    - NATGAS -> NG=F (Natural Gas Futures) & TVC/OANDA CFD fallback
    - CL / CRUDEOIL -> CL=F (Crude Oil WTI Futures) & OANDA:WTICOUSD fallback
    - XAG / SILVER -> SI=F (Silver Futures) & OANDA:XAGUSD fallback
    - BZ / BRENT -> BZ=F (Brent Crude Futures) & OANDA:BCOUSD fallback
    """
    clean = symbol.replace("/", "").replace("-", "").upper()
    yf_ticker = None
    tv_tickers = []
    
    if "NATGAS" in clean:
        yf_ticker = "NG=F"
        tv_tickers = ["PEPPERSTONE:NATGAS", "CAPITALCOM:NATURALGAS", "TVC:NATGAS", "OANDA:NATGASUSD"]
    elif any(x in clean for x in ("CL", "CRUDE", "OIL", "WTI")):
        yf_ticker = "CL=F"
        tv_tickers = ["OANDA:WTICOUSD", "TVC:USOIL"]
    elif any(x in clean for x in ("XAG", "SILVER")):
        yf_ticker = "SI=F"
        tv_tickers = ["OANDA:XAGUSD"]
    elif any(x in clean for x in ("BZ", "BRENT")):
        yf_ticker = "BZ=F"
        tv_tickers = ["OANDA:BCOUSD", "TVC:UKOIL"]

    # 1. Primary: Historical candles via yfinance
    df = None
    if yf_ticker:
        df = _fetch_stock_yfinance_sync(yf_ticker, interval, limit=limit)

    # 2. Real-time CFD tick alignment from TradingView Scanner
    if tv_tickers:
        try:
            import urllib.request, json
            url_tv = 'https://scanner.tradingview.com/cfd/scan'
            headers_tv = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
            tf_map = {'5m': '|5', '15m': '|15', '30m': '|30', '1h': '|60', '4h': '|240', '1d': ''}
            suffix = tf_map.get(interval.lower(), '|5')
            cols = ['close', f'close{suffix}', f'open{suffix}', f'high{suffix}', f'low{suffix}']
            
            for tv_sym in tv_tickers:
                try:
                    payload = json.dumps({'symbols': {'tickers': [tv_sym]}, 'columns': cols}).encode('utf-8')
                    req_tv = urllib.request.Request(url_tv, data=payload, headers=headers_tv)
                    res_tv = json.loads(urllib.request.urlopen(req_tv, timeout=3.5).read().decode('utf-8'))
                    if res_tv and 'data' in res_tv and len(res_tv['data']) > 0:
                        vals = res_tv['data'][0]['d']
                        spot_px = float(vals[0])
                        if spot_px > 0:
                            logger.info(f"Loaded Real-time Commodity {symbol} ({tv_sym}): ${spot_px:.4f}")
                            if df is not None and len(df) > 0:
                                df.iloc[-1, df.columns.get_loc('close')] = spot_px
                                if spot_px > df.iloc[-1]['high']:
                                    df.iloc[-1, df.columns.get_loc('high')] = spot_px
                                if spot_px < df.iloc[-1]['low']:
                                    df.iloc[-1, df.columns.get_loc('low')] = spot_px
                            break
                except Exception:
                    continue
        except Exception as e_tv:
            logger.debug(f"TradingView commodity fetch error for {symbol}: {e_tv}")

    return df

async def fetch_ohlcv_async(session: aiohttp.ClientSession, symbol: str, interval: str, limit: int, semaphore: asyncio.Semaphore):
    """
    Fetch OHLCV candles asynchronously with TTL caching and in-flight coalescing.
    Routes /USDT Commodities (XAU, XAG, CL, NATGAS, BZ) strictly to USDT Perpetual Futures feeds.
    Routes Crypto & Equities to Binance Futures / Spot / yfinance fallback.
    Returns DataFrame or None.
    """
    cache_key = f"{symbol}_{interval}"
    now = time.time()

    # TTL caching to stay well under rate limits
    ttl = 20.0  # 20 seconds for fast timeframes
    if interval.lower() in ["4h"]:
        ttl = 60.0  # 1 minute for 4H
    elif interval.lower() in ["1d", "1w"]:
        ttl = 300.0  # 5 minutes for 1D/1W

    cached_fast = _get_valid_cached_ohlcv(cache_key, limit, ttl, now)
    if cached_fast is not None:
        return cached_fast

    async with _get_ohlcv_lock(cache_key):
        now = time.time()
        cached_locked = _get_valid_cached_ohlcv(cache_key, limit, ttl, now)
        if cached_locked is not None:
            return cached_locked

        clean_gold_key = symbol.replace("/", "").replace("-", "").split(":")[0].upper()

        # 1. PERPETUAL FUTURES COMMODITIES ROUTE (XAUUSDT, XAGUSDT, CLUSDT, NATGASUSDT, BZUSDT)
        if clean_gold_key in _USDT_COMMODITY_PERP_SYMBOLS:
            async with semaphore:
                await asyncio.sleep(0.05)
                comm_fut_df = await _fetch_usdt_commodity_futures_ohlcv_async(session, clean_gold_key, interval, limit)
            if comm_fut_df is not None and len(comm_fut_df) >= 5:
                _set_cached_ohlcv(cache_key, comm_fut_df, limit)
                return comm_fut_df
            logger.warning(f"Futures {clean_gold_key} route returned no data for {symbol} {interval}")
            return None

        # 1A. LEGACY SPOT/TOKEN GOLD ROUTE ONLY (XAU/USD CFD / XAUT/USDT token)
        if symbol in SPOT_GOLD_MAP or clean_gold_key in ("XAUUSD", "XAUTUSDT", "XAUTUSD"):
            loop = asyncio.get_running_loop()
            spot_df = await loop.run_in_executor(None, _fetch_spot_gold_sync, symbol, interval, limit)
            if spot_df is not None and len(spot_df) >= 5:
                _set_cached_ohlcv(cache_key, spot_df, limit)
                return spot_df
            logger.warning(f"Spot gold route returned no data for {symbol} {interval}, falling back to Binance")

        # 1B. LEGACY /USD COMMODITIES ROUTE ONLY (NATGAS/USD, CL/USD, XAG/USD, BZ/USD)
        clean_sym_upper = symbol.replace("/", "").replace("-", "").upper()
        if any(k in clean_sym_upper for k in ("NATGASUSD", "CRUDEOIL", "CLUSD", "XAGUSD", "BZUSD")):
            loop = asyncio.get_running_loop()
            comm_df = await loop.run_in_executor(None, _fetch_commodity_sync, symbol, interval, limit)
            if comm_df is not None and len(comm_df) >= 5:
                _set_cached_ohlcv(cache_key, comm_df, limit)
                return comm_df
            logger.warning(f"Commodity route returned no data for {symbol} {interval}")

        # 2. ALL OTHER ASSETS USE NATIVE USDT TOKENS (Binance Futures API)
        from config import clean_contract_symbol, is_us_stock_token
        binance_symbol = clean_contract_symbol(symbol)
        target_symbols = [binance_symbol]
        if binance_symbol in STOCK_ALIAS_MAP:
            target_symbols.insert(0, STOCK_ALIAS_MAP[binance_symbol])
        elif binance_symbol.endswith("BUSDT") and is_us_stock_token(binance_symbol):
            target_symbols.append(binance_symbol[:-5] + "USDT")

        # Crypto Ticker Aliases & 1000x mapping for Binance klines
        crypto_kline_aliases = {
            "MUBUSDT": "MUBARAKUSDT",
            "RAYSOLUSDT": "RAYUSDT",
            "1000PEPEUSDT": "PEPEUSDT",
            "1000SHIBUSDT": "SHIBUSDT",
            "1000BONKUSDT": "BONKUSDT",
            "1000FLOKIUSDT": "FLOKIUSDT",
            "1000CATUSDT": "CATUSDT",
            "1000RATSUSDT": "RATSUSDT",
            "1MBABYDOGEUSDT": "BABYDOGEUSDT",
            "MATICUSDT": "POLUSDT",
            "RNDRUSDT": "RENDERUSDT",
        }
        if binance_symbol in crypto_kline_aliases:
            target_symbols.append(crypto_kline_aliases[binance_symbol])

        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        async with semaphore:
            await asyncio.sleep(0.10)  # Throttling to prevent Binance rate limit WAF bans
            try:
                # Try unblocked vision/me API first, then Futures/Spot
                urls_to_try = []
                for t_sym in target_symbols:
                    urls_to_try.extend([
                        f"https://data-api.binance.vision/api/v3/klines?symbol={t_sym}&interval={interval}&limit={limit}",
                        f"https://api.binance.me/api/v3/klines?symbol={t_sym}&interval={interval}&limit={limit}",
                        f"https://fapi.binance.com/fapi/v1/klines?symbol={t_sym}&interval={interval}&limit={limit}",
                        f"https://api.binance.com/api/v3/klines?symbol={t_sym}&interval={interval}&limit={limit}",
                    ])

                for k_url in urls_to_try:
                    try:
                        async with session.get(k_url, headers=headers, timeout=5) as response:
                            if response.status == 200:
                                raw = await response.json()
                                if isinstance(raw, list) and len(raw) >= 5:
                                    data = [
                                        [
                                            x[0], x[1], x[2], x[3], x[4], x[5],
                                            float(x[9]) if len(x) > 9 else float("nan")
                                        ]
                                        for x in raw
                                    ]
                                    df = pd.DataFrame(data, columns=["timestamp", "open", "high", "low", "close", "volume", "taker_buy_vol"])
                                    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
                                    df = df.set_index("timestamp")
                                    res_df = df.astype(float)
                                    _set_cached_ohlcv(cache_key, res_df, limit)
                                    return res_df
                    except Exception:
                        continue

                # Resilient Bybit Linear perpetual fallback (e.g. if Binance endpoints 451/timeout)
                bybit_itv = _BYBIT_INTERVAL_MAP.get(interval.lower())
                if bybit_itv:
                    for t_sym in target_symbols:
                        bybit_url = f"https://api.bybit.com/v5/market/kline?category=linear&symbol={t_sym}&interval={bybit_itv}&limit={limit}"
                        try:
                            async with session.get(bybit_url, headers=headers, timeout=5) as resp_bb:
                                if resp_bb.status == 200:
                                    payload_bb = await resp_bb.json()
                                    items_bb = ((payload_bb or {}).get("result") or {}).get("list") or []
                                    if isinstance(items_bb, list) and len(items_bb) >= 5:
                                        rows_bb = [
                                            [
                                                int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]),
                                                float(x[5]), float("nan"),
                                            ]
                                            for x in items_bb
                                        ]
                                        rows_bb.sort(key=lambda r: r[0])
                                        df_bb = pd.DataFrame(rows_bb, columns=["timestamp", "open", "high", "low", "close", "volume", "taker_buy_vol"])
                                        df_bb["timestamp"] = pd.to_datetime(df_bb["timestamp"], unit="ms", utc=True)
                                        df_bb = df_bb.set_index("timestamp")
                                        res_bb = df_bb.astype(float)
                                        _set_cached_ohlcv(cache_key, res_bb, limit)
                                        return res_bb
                        except Exception:
                            continue

                # Check yfinance fallback for US stocks
                yf_ticker = STOCK_YFINANCE_MAP.get(binance_symbol)
                if yf_ticker:
                    loop = asyncio.get_running_loop()
                    yf_df = await loop.run_in_executor(None, _fetch_stock_yfinance_sync, yf_ticker, interval, limit)
                    if yf_df is not None and len(yf_df) >= 5:
                        _set_cached_ohlcv(cache_key, yf_df, limit)
                        logger.info(f"Loaded US Stock {symbol} ({yf_ticker}) via yfinance fallback.")
                        return yf_df

                logger.warning(f"Failed to fetch OHLCV for {symbol} {interval} from Binance Futures/Spot")
                return None

            except Exception as e:
                logger.warning(f"Failed to fetch {symbol} {interval}: {e}")
                return None


async def fetch_all_timeframes_async(session: aiohttp.ClientSession, symbol: str, semaphore: asyncio.Semaphore) -> dict:
    """
    Fetch OHLCV for all configured timeframes asynchronously.
    Returns dict keyed by display label + "1H_raw" for SMC.
    """
    results = {}
    intervals_to_fetch = {
        "30M": ("30m", OHLCV_LIMIT),
        "1H": ("1h", OHLCV_LIMIT),
        "4H": ("4h", OHLCV_LIMIT),
        "1D": ("1d", OHLCV_LIMIT),
        "1W": ("1w", OHLCV_LIMIT)
    }
    # Always fetch 15M for all scanned pairs to support 15M Squeeze Triggers & Pre-Squeeze Radar
    intervals_to_fetch["15M"] = ("15m", OHLCV_LIMIT)
    if symbol in ["XAU/USDT", "XAUUSDT", "XAUT/USDT", "XAUTUSDT"] or "XAU" in symbol.upper():
        intervals_to_fetch["5M"] = ("5m", OHLCV_LIMIT)
    from config import is_btc_symbol
    if is_btc_symbol(symbol):
        intervals_to_fetch["3M"] = ("3m", OHLCV_LIMIT)
    
    tasks = {}
    for label, (interval, limit) in intervals_to_fetch.items():
        tasks[label] = asyncio.create_task(
            fetch_ohlcv_async(session, symbol, interval, limit, semaphore)
        )
    
    for label, task in tasks.items():
        results[label] = await task
        
    results["1H_raw"] = results.get("1H")
    return results


# ── FUTURES MICROSTRUCTURE INTEL (FUNDING RATE, OPEN INTEREST & SESSION) ──
_microstructure_cache = {}
_orderbook_cache = {}

def get_market_session_info() -> dict:
    """Returns current institutional trading session info based on IST / UTC."""
    import zoneinfo
    from datetime import datetime, timezone
    try:
        ist_tz = zoneinfo.ZoneInfo("Asia/Kolkata")
        now_ist = datetime.now(timezone.utc).astimezone(ist_tz)
        hour = now_ist.hour + (now_ist.minute / 60.0)
        
        if 12.5 <= hour <= 16.5:
            return {"session_name": "London Institutional Killzone", "tag": "🏛️ London Killzone (Prime Momentum)", "is_prime": True}
        elif 18.5 <= hour <= 22.5:
            return {"session_name": "New York Institutional Killzone", "tag": "🗽 New York Killzone (Peak Liquidity)", "is_prime": True}
        elif 5.5 <= hour <= 11.5:
            return {"session_name": "Asian Session", "tag": "🌏 Asian Session (Accumulation / Range)", "is_prime": False}
        else:
            return {"session_name": "Global Inter-Session", "tag": "🌐 Global Session", "is_prime": False}
    except Exception:
        return {"session_name": "Global Session", "tag": "🌐 Global Session", "is_prime": False}


def calculate_cvd_metrics(df: pd.DataFrame, signal: str = "BUY", closed_only: bool = False) -> dict:
    """
    Point 4: Calculates Cumulative Volume Delta (CVD) & Orderbook Absorption.
    Detects aggressive buying/selling vs absorption/divergence traps.
    Returns metrics and human-friendly display tag.
    """
    if df is None or len(df) < 5:
        return {
            "cvd_display": "N/A (Standard Vol)",
            "cvd_chg": 0.0,
            "delta_pct": 0.0,
            "latest_delta": 0.0,
            "has_taker_data": False,
            "is_aligned": True,
            "absorption_flag": False,
            "absorption_tag": ""
        }
    try:
        df_eval = df.iloc[:-1] if (closed_only and len(df) >= 6) else df
        has_taker_col = "taker_buy_vol" in df_eval.columns
        if not has_taker_col:
            return {
                "cvd_display": "Neutral Delta Flow (Spot/Equity)",
                "cvd_chg": 0.0,
                "delta_pct": 0.0,
                "latest_delta": 0.0,
                "has_taker_data": False,
                "is_aligned": True,
                "absorption_flag": False,
                "absorption_tag": ""
            }
        vol = df_eval["volume"].astype(float)
        buy_vol = df_eval["taker_buy_vol"].astype(float)
        if buy_vol.isna().all() or pd.isna(buy_vol.iloc[-1]):
            return {
                "cvd_display": "Neutral Delta Flow (Fallback/No Taker Feed)",
                "cvd_chg": 0.0,
                "delta_pct": 0.0,
                "latest_delta": 0.0,
                "has_taker_data": False,
                "is_aligned": True,
                "absorption_flag": False,
                "absorption_tag": "",
            }
        buy_vol_clean = buy_vol.ffill().bfill()
        sell_vol = vol - buy_vol_clean
        delta = buy_vol_clean - sell_vol
        cvd = delta.cumsum()

        n = min(5, len(df_eval))
        cvd_chg = float(cvd.iloc[-1] - cvd.iloc[-n])
        px_chg = float(df_eval["close"].iloc[-1] - df_eval["close"].iloc[-n])
        latest_delta = float(delta.iloc[-1])
        latest_vol = float(vol.iloc[-1])
        has_taker_data = bool(has_taker_col and latest_vol > 0 and buy_vol.notna().iloc[-1])
        delta_pct = (latest_delta / latest_vol * 100.0) if latest_vol > 0 else 0.0

        absorption_flag = False
        absorption_tag = ""
        if px_chg > 0 and cvd_chg < 0:
            absorption_flag = True
            absorption_tag = "⚠️ Bearish Absorption (Limit Sellers Capping)"
        elif px_chg < 0 and cvd_chg > 0:
            absorption_flag = True
            absorption_tag = "🛡️ Bullish Absorption (Limit Buyers Defending)"

        is_buy = str(signal).upper() in ("BUY", "LONG")
        sign_d = "+" if delta_pct >= 0 else ""

        if is_buy:
            is_aligned = (cvd_chg > 0 or absorption_tag.startswith("🛡️"))
            if cvd_chg > 0 and latest_delta > 0:
                flow_status = f"{sign_d}{delta_pct:.1f}% Delta (Aggressive Buyers 🟢)"
            elif absorption_flag:
                flow_status = absorption_tag
            else:
                flow_status = f"{sign_d}{delta_pct:.1f}% Delta (Cautious Delta ⚠️)"
        else:
            is_aligned = (cvd_chg < 0 or absorption_tag.startswith("⚠️"))
            if cvd_chg < 0 and latest_delta < 0:
                flow_status = f"{sign_d}{delta_pct:.1f}% Delta (Aggressive Sellers 🔴)"
            elif absorption_flag:
                flow_status = absorption_tag
            else:
                flow_status = f"{sign_d}{delta_pct:.1f}% Delta (Cautious Delta ⚠️)"

        return {
            "cvd_display": flow_status,
            "cvd_chg": cvd_chg,
            "delta_pct": delta_pct,
            "latest_delta": latest_delta,
            "has_taker_data": has_taker_data,
            "is_aligned": is_aligned,
            "absorption_flag": absorption_flag,
            "absorption_tag": absorption_tag
        }
    except Exception as e:
        logger.warning(f"Error calculating CVD metrics: {e}")
        return {
            "cvd_display": "N/A (Standard Vol)",
            "cvd_chg": 0.0,
            "delta_pct": 0.0,
            "latest_delta": 0.0,
            "has_taker_data": False,
            "is_aligned": True,
            "absorption_flag": False,
            "absorption_tag": ""
        }

async def fetch_futures_microstructure_async(session: aiohttp.ClientSession, symbol: str, signal: str = "BUY", df: pd.DataFrame = None, closed_only: bool = False) -> dict:
    """
    Fetches live Funding Rate & Open Interest (OI) from Binance Futures (or Bybit fallback),
    evaluates squeeze conditions (Long-Squeeze vs Short-Squeeze), and returns whale insight.
    """
    global _microstructure_cache
    now = time.time()
    df_tag = "none"
    if df is not None and len(df) > 0:
        bar_sec = 0
        if len(df) >= 2:
            try:
                bar_sec = int(round((pd.Timestamp(df.index[-1]) - pd.Timestamp(df.index[-2])).total_seconds()))
            except Exception:
                bar_sec = 0
        ref_idx = df.index[-2] if (closed_only and len(df) >= 2) else df.index[-1]
        df_tag = f"{len(df)}_{bar_sec}_{ref_idx}"
    cache_key = f"{symbol}_{signal}_{'closed' if closed_only else 'live'}_{df_tag}"
    if len(_microstructure_cache) > 1000:
        _microstructure_cache.clear()
    if cache_key in _microstructure_cache:
        cached_data, ts = _microstructure_cache[cache_key]
        if now - ts < 60.0:
            return cached_data

    from config import to_binance_futures_symbol
    clean_sym = to_binance_futures_symbol(symbol)

    funding_rate = 0.0001 # Default 0.01%
    oi_change_1h = 0.0

    # 1. Binance Futures API
    own_session = False
    try:
        if session is None:
            session = aiohttp.ClientSession()
            own_session = True
        headers = {"User-Agent": "Mozilla/5.0"}
        f_url = f"https://fapi.binance.com/fapi/v1/fundingRate?symbol={clean_sym}&limit=1"
        async with session.get(f_url, headers=headers, timeout=4) as resp:
            if resp.status == 200:
                data = await resp.json()
                if isinstance(data, list) and len(data) > 0:
                    funding_rate = float(data[-1].get("fundingRate", 0.0001))
        
        oi_url = f"https://fapi.binance.com/futures/data/openInterestHist?symbol={clean_sym}&period=1h&limit=2"
        async with session.get(oi_url, headers=headers, timeout=4) as resp_oi:
            if resp_oi.status == 200:
                oi_hist = await resp_oi.json()
                if isinstance(oi_hist, list) and len(oi_hist) >= 2:
                    prev_oi = float(oi_hist[0].get("sumOpenInterest", 0.0))
                    curr_oi = float(oi_hist[1].get("sumOpenInterest", 0.0))
                    if prev_oi > 0:
                        oi_change_1h = ((curr_oi - prev_oi) / prev_oi) * 100.0
    except Exception:
        pass
    finally:
        if own_session and session:
            try:
                await session.close()
            except Exception:
                pass

    funding_pct = funding_rate * 100.0
    is_squeeze = False
    market_condition = "⚖️ BALANCED EXPANSION"
    whale_insight = ""

    if signal is None:
        if funding_pct <= -0.015:
            is_squeeze = True
            is_buy = True
            market_condition = "🚀 HIGH PROBABILITY SHORT SQUEEZE"
            whale_insight = "Heavily negative funding indicates trapped retail shorts. Upward bounce triggers forced short liquidations."
        elif funding_pct >= 0.030:
            is_squeeze = True
            is_buy = False
            market_condition = "💥 HIGH PROBABILITY LONG FLUSH"
            whale_insight = "Retail longs paying extreme funding. 1H EMA breakdown triggers forced liquidation cascade."
        else:
            is_buy = True
    else:
        is_buy = str(signal).upper() in ("BUY", "LONG")

    if not is_buy: # SELL / SHORT
        if funding_pct >= 0.030:
            is_squeeze = True
            market_condition = "💥 HIGH PROBABILITY LONG FLUSH"
            whale_insight = "Retail longs paying extreme funding. 1H EMA breakdown triggers forced liquidation cascade."
        elif oi_change_1h >= 4.0:
            market_condition = "💎 INSTITUTIONAL FRESH SHORT"
            whale_insight = "Rising Open Interest confirms aggressive new institutional short positions."
        elif oi_change_1h <= -5.0:
            market_condition = "⚠️ LONG FLUSH CAPITULATION"
            whale_insight = "Longs closing out positions; watch for quick bottom bounce once selling pressure abates."
        else:
            market_condition = "⚖️ BALANCED SHORT EXECUTION"
            whale_insight = "Healthy futures positioning aligned with technical EMA breakdown."
    else: # BUY / LONG
        if funding_pct <= -0.015:
            is_squeeze = True
            market_condition = "🚀 HIGH PROBABILITY SHORT SQUEEZE"
            whale_insight = "Heavily negative funding indicates trapped retail shorts. Upward bounce triggers forced short liquidations."
        elif oi_change_1h >= 4.0:
            market_condition = "💎 INSTITUTIONAL FRESH LONG"
            whale_insight = "Rising Open Interest confirms real capital inflow and genuine spot/futures accumulation."
        elif oi_change_1h <= -5.0:
            market_condition = "⚠️ SHORT COVERING RALLY"
            whale_insight = "Shorts covering positions; lower conviction trend expansion, take profit promptly at TP1."
        else:
            market_condition = "⚖️ BALANCED LONG EXPANSION"
            whale_insight = "Healthy funding and steady open interest supporting technical EMA trend."

    cvd_metrics = calculate_cvd_metrics(df, signal=signal, closed_only=closed_only) if df is not None else {
        "cvd_display": "Active Delta Flow 🟢" if is_buy else "Active Delta Flow 🔴",
        "cvd_chg": 0.0,
        "delta_pct": 0.0,
        "latest_delta": 0.0,
        "has_taker_data": False,
        "is_aligned": True,
        "absorption_flag": False,
        "absorption_tag": ""
    }

    result = {
        "funding_rate": funding_rate,
        "funding_pct": funding_pct,
        "oi_change_1h_pct": oi_change_1h,
        "market_condition": market_condition,
        "is_squeeze": is_squeeze,
        "whale_insight": whale_insight,
        "session_info": get_market_session_info(),
        "cvd_metrics": cvd_metrics
    }
    
    _microstructure_cache[cache_key] = (result, now)
    return result


def evaluate_orderbook_wall(
    bids: list,
    asks: list,
    entry_price: float,
    sl_price: float | None,
    signal: str = "BUY",
) -> dict:
    """
    Inspects Binance Futures L2 orderbook levels ahead of entry (up to ~1.15R / >=0.8%).
    Detects concentrated standing resting Bid walls (for SELL) or Ask walls (for BUY)
    that heavily outweigh opposing depth within < 0.90R of entry.
    """
    import statistics
    try:
        ep = float(entry_price or 0.0)
        if not bids or not asks or ep <= 0:
            return {"available": False, "wall_blocking": False, "reason": "No depth levels"}

        bid_lvls = []
        for row in bids:
            p, q = float(row[0]), float(row[1])
            if p > 0 and q > 0:
                bid_lvls.append((p, q, p * q))
        ask_lvls = []
        for row in asks:
            p, q = float(row[0]), float(row[1])
            if p > 0 and q > 0:
                ask_lvls.append((p, q, p * q))

        if len(bid_lvls) < 5 or len(ask_lvls) < 5:
            return {"available": False, "wall_blocking": False, "reason": "Insufficient book levels"}

        sp = float(sl_price or 0.0)
        risk_dist = abs(ep - sp) if (sp > 0 and abs(ep - sp) > 1e-12) else (ep * 0.012)
        zone_dist = max(risk_dist * 1.15, ep * 0.008)
        sig_u = "BUY" if str(signal or "").upper() in ("BUY", "LONG") else "SELL"

        near_bids = [lvl for lvl in bid_lvls if (ep - zone_dist) <= lvl[0] <= ep * 0.9995]
        near_asks = [lvl for lvl in ask_lvls if ep * 1.0005 <= lvl[0] <= (ep + zone_dist)]
        bid_zone_notional = sum(l[2] for l in near_bids)
        ask_zone_notional = sum(l[2] for l in near_asks)

        if sig_u == "SELL":
            if not near_bids:
                return {"available": True, "wall_blocking": False, "reason": "No blocking bid wall ahead"}
            med_lvl = max(statistics.median([l[2] for l in bid_lvls]), 1.0)
            top_wall = max(near_bids, key=lambda x: x[2])
            wall_ratio = top_wall[2] / med_lvl
            imbalance = bid_zone_notional / max(ask_zone_notional, 1.0)
            dist_r = (ep - top_wall[0]) / risk_dist
            blocking = bool(dist_r <= 0.90 and ((wall_ratio >= 8.0 and imbalance >= 1.8) or (wall_ratio >= 15.0 and imbalance >= 1.5)))
            reason = (
                f"Orderbook Bid Support Wall @ {top_wall[0]:.4g} only {dist_r:.2f}R below "
                f"({wall_ratio:.1f}x median book, {imbalance:.1f}x bid/ask imbalance)."
                if blocking else "Orderbook path clear"
            )
        else:
            if not near_asks:
                return {"available": True, "wall_blocking": False, "reason": "No blocking ask wall ahead"}
            med_lvl = max(statistics.median([l[2] for l in ask_lvls]), 1.0)
            top_wall = max(near_asks, key=lambda x: x[2])
            wall_ratio = top_wall[2] / med_lvl
            imbalance = ask_zone_notional / max(bid_zone_notional, 1.0)
            dist_r = (top_wall[0] - ep) / risk_dist
            blocking = bool(dist_r <= 0.90 and ((wall_ratio >= 8.0 and imbalance >= 1.8) or (wall_ratio >= 15.0 and imbalance >= 1.5)))
            reason = (
                f"Orderbook Ask Resistance Wall @ {top_wall[0]:.4g} only {dist_r:.2f}R above "
                f"({wall_ratio:.1f}x median book, {imbalance:.1f}x ask/bid imbalance)."
                if blocking else "Orderbook path clear"
            )

        return {
            "available": True,
            "wall_blocking": blocking,
            "wall_price": top_wall[0],
            "wall_notional": top_wall[2],
            "wall_ratio": wall_ratio,
            "imbalance_ratio": imbalance,
            "wall_dist_r": dist_r,
            "reason": reason,
        }
    except Exception as e:
        return {"available": False, "wall_blocking": False, "reason": f"Orderbook eval error: {e}"}


async def fetch_orderbook_depth_async(
    session: aiohttp.ClientSession,
    symbol: str,
    entry_price: float,
    sl_price: float | None,
    signal: str = "BUY",
    limit: int = 100,
) -> dict:
    """Fetches Binance USD-M Futures L2 orderbook depth (cached 15s, fail-open on non-crypto or timeout)."""
    try:
        from market_cache import is_commodity_symbol, is_stock_symbol
        if is_commodity_symbol(symbol) or is_stock_symbol(symbol):
            return {"available": False, "wall_blocking": False, "reason": "Non-crypto feed"}
    except Exception:
        pass

    from config import to_binance_futures_symbol, get_symbol_price_multiplier
    clean_sym = to_binance_futures_symbol(symbol)
    px_mult = get_symbol_price_multiplier(clean_sym, float(entry_price or 0.0)) if entry_price else 1.0
    eff_entry = float(entry_price or 0.0) * px_mult
    eff_sl = (float(sl_price) * px_mult) if sl_price else sl_price

    now = time.time()
    cache_key = (clean_sym, limit)
    cached = _orderbook_cache.get(cache_key)
    if cached and (now - cached[2]) < 15.0:
        return evaluate_orderbook_wall(cached[0], cached[1], eff_entry, eff_sl, signal=signal)

    own_session = False
    bids, asks = [], []
    try:
        if session is None:
            session = aiohttp.ClientSession()
            own_session = True
        url = f"https://fapi.binance.com/fapi/v1/depth?symbol={clean_sym}&limit={int(limit)}"
        async with session.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=4) as resp:
            if resp.status == 200:
                payload = await resp.json()
                bids = payload.get("bids") or []
                asks = payload.get("asks") or []
                if bids and asks:
                    if len(_orderbook_cache) > 400:
                        _orderbook_cache.clear()
                    _orderbook_cache[cache_key] = (bids, asks, now)
    except Exception:
        pass
    finally:
        if own_session and session:
            try:
                await session.close()
            except Exception:
                pass

    return evaluate_orderbook_wall(bids, asks, eff_entry, eff_sl, signal=signal)
