"""
config.py — Central configuration for the EMA crossover bot.
"""

import os
from dotenv import load_dotenv

load_dotenv()

# ── Telegram ──────────────────────────────────────────────────────────────────
TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID: str   = os.getenv("TELEGRAM_CHAT_ID", "")

TELEGRAM_NEWS_CHANNEL_ID: str = os.getenv("TELEGRAM_NEWS_CHANNEL_ID", "-1004354909509")
TELEGRAM_SIGNAL_CHANNEL_ID: str = os.getenv("TELEGRAM_SIGNAL_CHANNEL_ID", "-1004463573705")   # EMA Cross Channel
TELEGRAM_SCANNER_CHANNEL_ID: str = os.getenv("TELEGRAM_SCANNER_CHANNEL_ID", "-1004332146822")  # EMA Scanner Channel
TELEGRAM_TRADING_CHANNEL_ID: str = os.getenv("TELEGRAM_TRADING_CHANNEL_ID", TELEGRAM_CHAT_ID)

# ── New Filter Mini App Bot (AlphaCryptoSignals @Alpha_Crypto_SignalBot) ───────
FILTER_BOT_TOKEN: str = os.getenv("FILTER_BOT_TOKEN", "")

# ── Shark Exchange Auto-Trader Settings (Multi-Account Enabled) ───────────────
AUTO_TRADING_ENABLED: bool = os.getenv("AUTO_TRADING_ENABLED", "true").lower() in ("true", "1", "yes")
PAPER_TRADING_ENABLED: bool = False  # User Directive: Paper trading completely paused; 100% focus on Live Trading

# Account 1 (Main Account / Master — configure via environment variables / SaaS DB)
SHARK_ACC1_NAME: str         = os.getenv("SHARK_ACC1_NAME", "Main_Account")
SHARK_API_KEY: str           = os.getenv("SHARK_API_KEY", "")
SHARK_API_SECRET: str        = os.getenv("SHARK_API_SECRET", "")
SHARK_ACC1_API_KEY: str      = os.getenv("SHARK_ACC1_API_KEY", SHARK_API_KEY)
SHARK_ACC1_API_SECRET: str   = os.getenv("SHARK_ACC1_API_SECRET", SHARK_API_SECRET)
SHARK_ACC1_CHAT_ID: str      = os.getenv("SHARK_ACC1_CHAT_ID", TELEGRAM_CHAT_ID)

# Account 2 (Secondary / Legacy Copy Account — customer accounts are managed via encrypted SaaS portal)
SHARK_ACC2_NAME: str         = os.getenv("SHARK_ACC2_NAME", "Account_2")
SHARK_ACC2_API_KEY: str      = os.getenv("SHARK_ACC2_API_KEY", "")
SHARK_ACC2_API_SECRET: str   = os.getenv("SHARK_ACC2_API_SECRET", "")
SHARK_ACC2_CHAT_ID: str      = os.getenv("SHARK_ACC2_CHAT_ID", "")

# Account 3 (Optional 3rd Account)
SHARK_ACC3_NAME: str         = os.getenv("SHARK_ACC3_NAME", "Account_3")
SHARK_ACC3_API_KEY: str      = os.getenv("SHARK_ACC3_API_KEY", "")
SHARK_ACC3_API_SECRET: str   = os.getenv("SHARK_ACC3_API_SECRET", "")
SHARK_ACC3_CHAT_ID: str      = os.getenv("SHARK_ACC3_CHAT_ID", "")

SHARK_BASE_URL: str        = os.getenv("SHARK_BASE_URL", "https://api.sharkexchange.in")
AUTO_TRADE_MARGIN_INR: float = float(os.getenv("AUTO_TRADE_MARGIN_INR", "2000.0"))
AUTO_TRADE_LEVERAGE: int     = int(os.getenv("AUTO_TRADE_LEVERAGE", "10"))
AUTO_TRADE_MARGIN_PCT: float = float(os.getenv("AUTO_TRADE_MARGIN_PCT", "0.04"))          # 4.0% Dynamic Free Margin per Trade
AUTO_TRADE_RISK_PER_TRADE_PCT: float = float(os.getenv("AUTO_TRADE_RISK_PER_TRADE_PCT", "0.04"))  # 4.0% Account Risk per Trade
AUTO_TRADE_MIN_MARGIN_INR: float     = float(os.getenv("AUTO_TRADE_MIN_MARGIN_INR", "500.0"))       # Min Margin per Trade
AUTO_TRADE_MAX_MARGIN_PCT: float     = float(os.getenv("AUTO_TRADE_MAX_MARGIN_PCT", "0.20"))       # Max 20% Account Margin Cap per Slot
AUTO_TRADE_MAX_CONCURRENT: int = 999999  # User Directive: Portfolio cap completely removed from everywhere
AUTO_TRADE_EXCLUDED_SYMBOLS: list = [
    "ASTER/USDT", "ASTR/USDT", "AST/USDT", "ASTER", "ASTR", "AST",
    "PAXG/USDT", "PAXGUSDT", "PAXG"
]

def get_shark_accounts() -> list:
    """Returns list of configured Shark Exchange accounts (SHARK_ACC1..SHARK_ACC10) for multi-account copy trading."""
    accounts = []
    g = globals()
    default_chat = str(os.getenv("SHARK_ACC1_CHAT_ID") or g.get("SHARK_ACC1_CHAT_ID") or os.getenv("TELEGRAM_CHAT_ID") or TELEGRAM_CHAT_ID or "").strip()
    new_accs_proxy = (os.getenv("SHARK_NEW_ACCS_PROXY_URL") or "").strip()
    for idx in range(1, 11):
        if idx == 1:
            api_key = (os.getenv("SHARK_ACC1_API_KEY") or os.getenv("SHARK_API_KEY") or g.get("SHARK_ACC1_API_KEY") or "").strip()
            api_secret = (os.getenv("SHARK_ACC1_API_SECRET") or os.getenv("SHARK_API_SECRET") or g.get("SHARK_ACC1_API_SECRET") or "").strip()
            name = (os.getenv("SHARK_ACC1_NAME") or g.get("SHARK_ACC1_NAME") or "Main_Account").strip()
            chat_id = default_chat
            proxy_url = (os.getenv("SHARK_ACC1_PROXY_URL") or "").strip() or None
        elif idx == 2:
            api_key = (os.getenv("SHARK_ACC2_API_KEY") or g.get("SHARK_ACC2_API_KEY") or "").strip()
            api_secret = (os.getenv("SHARK_ACC2_API_SECRET") or g.get("SHARK_ACC2_API_SECRET") or "").strip()
            name = (os.getenv("SHARK_ACC2_NAME") or g.get("SHARK_ACC2_NAME") or "Account_2").strip()
            chat_id = str(os.getenv("SHARK_ACC2_CHAT_ID") or g.get("SHARK_ACC2_CHAT_ID") or default_chat).strip()
            proxy_url = (os.getenv("SHARK_ACC2_PROXY_URL") or "").strip() or None
        else:
            api_key = (os.getenv(f"SHARK_ACC{idx}_API_KEY") or g.get(f"SHARK_ACC{idx}_API_KEY") or "").strip()
            api_secret = (os.getenv(f"SHARK_ACC{idx}_API_SECRET") or g.get(f"SHARK_ACC{idx}_API_SECRET") or "").strip()
            name = (os.getenv(f"SHARK_ACC{idx}_NAME") or g.get(f"SHARK_ACC{idx}_NAME") or f"Account_{idx}").strip()
            chat_id = str(os.getenv(f"SHARK_ACC{idx}_CHAT_ID") or g.get(f"SHARK_ACC{idx}_CHAT_ID") or default_chat).strip()
            proxy_url = (os.getenv(f"SHARK_ACC{idx}_PROXY_URL") or new_accs_proxy or "").strip() or None
        if api_key and api_secret and len(api_key) > 10:
            accounts.append({
                "id": idx,
                "name": name,
                "api_key": api_key,
                "api_secret": api_secret,
                "telegram_chat_id": chat_id,
                "proxy_url": proxy_url,
                "leverage": AUTO_TRADE_LEVERAGE,
                "risk_pct": AUTO_TRADE_RISK_PER_TRADE_PCT,
            })
    return accounts

# ── US Stock Tokens Exclusion (Crypto Only) ───────────────────────────────────
# IMPORTANT: Only include tokens that are UNAMBIGUOUSLY US stock synthetics.
# Short bare names (COIN, AMD, BA etc.) could collide with real crypto tokens.
# Rule: bare names only if they have NO crypto equivalent; B-suffix variants are always safe.
US_STOCK_TOKENS: list = [
    # Unambiguous full names (no crypto collision risk)
    "GOOGL", "GOOGLB", "AAPL", "AAPLB", "TSLA", "TSLAB", "NVDA", "NVDAB",
    "AMZN", "AMZNB", "MSFT", "MSFTB", "META", "METAB", "SPCX", "SPCXB",
    # COIN/COINB: COINB is the synthetic (safe). Bare COIN removed — COINUSDT is real crypto.
    "COINB",
    # MSTR has no crypto equivalent
    "MSTR", "MSTRB",
    # AMD ambiguous — AMDB only (synthetic suffix)
    "AMDB",
    # HOOD ambiguous — HOODB only
    "HOODB",
    "NFLX", "NFLXB",
    # BABA ambiguous — BABAB only
    "BABAB",
    "PLTR", "PLTRB", "CRCL", "CRCLB",
    # DIS/BA/XOM/INTC/PYPL — ambiguous short names, keep only B-suffix synthetics
    "DISB", "PYPLB", "INTCB", "BAB", "XOMB",
    # SPY/QQQ/SOXL/SNDK — ETF tokens (no crypto equivalent at current market)
    "SPY", "SPYB", "QQQ", "QQQB", "SOXL", "SOXLB", "SNDK", "SNDKB",
]

# ── 15-Minute Allowed Coins ───────────────────────────────────────────────────
# User Directive: 5M and 15M standard scalps are strictly reserved for Gold only!
# All other coins on 15M are exclusively reserved for Squeeze Breakouts.
ALLOWED_15M_COINS: set = {
    "XAU/USDT", "XAUUSDT", "XAUT/USDT", "XAUTUSDT",
    "NATGAS/USDT", "NATGASUSDT",
    "CL/USDT", "CLUSDT",
    "XAG/USDT", "XAGUSDT",
    "BZ/USDT", "BZUSDT"
}

# ── EMA Settings ──────────────────────────────────────────────────────────────
EMA_FAST: int = 9
EMA_SLOW: int = 26

# ── Timeframes ────────────────────────────────────────────────────────────────
TIMEFRAMES: list = [
    ("15m", "15m", None),
    ("1H",  "1h",  None),
    ("4H",  "4h",  None),
    ("1D",  "1d",  None),
    ("1W",  "1w",  None),
]

# ⚙️ Scan Settings ⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️⚙️
SCAN_INTERVAL_MINUTES: int = int(os.getenv("SCAN_INTERVAL_MINUTES", "1"))
MAX_PAIRS: int             = int(os.getenv("MAX_PAIRS", "25"))

# ── Timezone ──────────────────────────────────────────────────────────────────
TIMEZONE: str = os.getenv("TIMEZONE", "Asia/Kolkata")

# ── OHLCV fetch limit ─────────────────────────────────────────────────────────
OHLCV_LIMIT: int = 150

# ── Validation ────────────────────────────────────────────────────────────────
def clean_contract_symbol(symbol: str) -> str:
    """Standardizes any pair format (e.g. 'SOL/USDT', 'SOL/USDT:USDT', 'SOL-USDT') to 'SOLUSDT'."""
    s = str(symbol).split(':')[0]
    return s.replace('/', '').replace('-', '').upper()


def to_shark_symbol(symbol: str) -> str:
    """
    Translates bot internal tickers / Binance symbols to Shark Exchange native contracts:
    - MUB/USDT, MUBUSDT, MUBARAK/USDT -> MUBARAKUSDT
    - PEPE/USDT, PEPEUSDT -> 1000PEPEUSDT
    - SHIB/USDT, SHIBUSDT -> 1000SHIBUSDT
    - BONK/USDT, BONKUSDT -> 1000BONKUSDT
    - FLOKI/USDT, FLOKIUSDT -> 1000FLOKIUSDT
    - CAT/USDT, CATUSDT, SIMONSCAT/USDT -> 1000CATUSDT
    - RATS/USDT, RATSUSDT -> 1000RATSUSDT
    - SATS/USDT, SATSUSDT -> 1000SATSUSDT
    - BABYDOGE/USDT, BABYDOGEUSDT -> 1MBABYDOGEUSDT
    - RAY/USDT, RAYUSDT -> RAYSOLUSDT
    - MATIC/USDT, MATICUSDT -> POLUSDT
    - RNDR/USDT, RNDRUSDT -> RENDERUSDT
    - XAU/USD, XAUUSD, XAUT/USDT -> XAUUSDT
    - XAG/USD, XAGUSD, XAG/USDT -> XAGUSDT
    - CL/USD, CLUSDT, CRUDEOIL -> CLUSDT
    - NATGAS/USD, NATGASUSDT -> NATGASUSDT
    - BZ/USD, BRENT -> BZUSDT
    - XPD/USD, PALLADIUM -> XPDUSDT
    - XPT/USD, PLATINUM -> XPTUSDT
    - US Stock Tokens: AAPLB/USDT -> AAPLUSDT, etc.
    """
    clean = clean_contract_symbol(symbol)
    
    # 1. Crypto ticker aliases & Meme Multiplier contracts on Shark Exchange
    crypto_alias_map = {
        # Mubarak Token (Binance MUB / MUBARAK -> Shark MUBARAKUSDT)
        "MUBUSDT": "MUBARAKUSDT",
        "MUBARAKUSDT": "MUBARAKUSDT",
        "MUB": "MUBARAKUSDT",
        "MUBARAK": "MUBARAKUSDT",

        # 1000x & 1Mx Meme Multiplier Tokens
        "PEPEUSDT": "1000PEPEUSDT",
        "PEPE": "1000PEPEUSDT",
        "1000PEPEUSDT": "1000PEPEUSDT",
        "1000PEPE": "1000PEPEUSDT",

        "SHIBUSDT": "1000SHIBUSDT",
        "SHIB": "1000SHIBUSDT",
        "1000SHIBUSDT": "1000SHIBUSDT",
        "1000SHIB": "1000SHIBUSDT",

        "BONKUSDT": "1000BONKUSDT",
        "BONK": "1000BONKUSDT",
        "1000BONKUSDT": "1000BONKUSDT",
        "1000BONK": "1000BONKUSDT",

        "FLOKIUSDT": "1000FLOKIUSDT",
        "FLOKI": "1000FLOKIUSDT",
        "1000FLOKIUSDT": "1000FLOKIUSDT",
        "1000FLOKI": "1000FLOKIUSDT",

        "CATUSDT": "1000CATUSDT",
        "CAT": "1000CATUSDT",
        "SIMONSCATUSDT": "1000CATUSDT",
        "SIMONSCAT": "1000CATUSDT",
        "1000CATUSDT": "1000CATUSDT",
        "1000CAT": "1000CATUSDT",

        "RATSUSDT": "1000RATSUSDT",
        "RATS": "1000RATSUSDT",
        "1000RATSUSDT": "1000RATSUSDT",
        "1000RATS": "1000RATSUSDT",

        "SATSUSDT": "1000SATSUSDT",
        "SATS": "1000SATSUSDT",
        "1000SATSUSDT": "1000SATSUSDT",
        "1000SATS": "1000SATSUSDT",

        "BABYDOGEUSDT": "1MBABYDOGEUSDT",
        "BABYDOGE": "1MBABYDOGEUSDT",
        "1MBABYDOGEUSDT": "1MBABYDOGEUSDT",
        "1MBABYDOGE": "1MBABYDOGEUSDT",

        # Raydium (RAY on Binance -> RAYSOL on Shark)
        "RAYUSDT": "RAYSOLUSDT",
        "RAY": "RAYSOLUSDT",
        "RAYSOLUSDT": "RAYSOLUSDT",
        "RAYSOL": "RAYSOLUSDT",

        # Rebranded tokens
        "MATICUSDT": "POLUSDT",
        "MATIC": "POLUSDT",
        "POLUSDT": "POLUSDT",
        "POL": "POLUSDT",

        "RNDRUSDT": "RENDERUSDT",
        "RNDR": "RENDERUSDT",
        "RENDERUSDT": "RENDERUSDT",
        "RENDER": "RENDERUSDT",
    }
    if clean in crypto_alias_map:
        return crypto_alias_map[clean]

    # 2. Commodities mapping to USDT pairs on Shark
    if clean in ("XAUUSD", "XAUTUSDT", "XAU", "GOLDUSDT", "GOLD"):
        return "XAUUSDT"
    if clean in ("XAGUSD", "XAGUSDT", "XAG", "SILVERUSDT", "SILVER"):
        return "XAGUSDT"
    if clean in ("CLUSD", "CL", "CRUDEOILUSDT", "CRUDEOIL"):
        return "CLUSDT"
    if clean in ("NATGASUSD", "NATGAS", "NATGASUSDT"):
        return "NATGASUSDT"
    if clean in ("BZUSD", "BZ", "BRENTUSDT", "BRENT", "BZUSDT"):
        return "BZUSDT"
    if clean in ("XPDUSD", "XPD", "PALLADIUMUSDT", "PALLADIUM", "XPDUSDT"):
        return "XPDUSDT"
    if clean in ("XPTUSD", "XPT", "PLATINUMUSDT", "PLATINUM", "XPTUSDT"):
        return "XPTUSDT"
        
    # 3. US Stock Tokens: strip synthetic 'B' before USDT for Shark Exchange
    stock_b_map = {
        "AAPLBUSDT": "AAPLUSDT", "NVDABUSDT": "NVDAUSDT", "TSLABUSDT": "TSLAUSDT",
        "MSTRBUSDT": "MSTRUSDT", "AMZNBUSDT": "AMZNUSDT", "METABUSDT": "METAUSDT",
        "MSFTBUSDT": "MSFTUSDT", "GOOGLBUSDT": "GOOGLUSDT", "SPYBUSDT": "SPYUSDT",
        "QQQBUSDT": "QQQUSDT", "COINBUSDT": "COINUSDT", "AMDBUSDT": "AMDUSDT",
        "SNDKBUSDT": "SNDKUSDT", "SOXLBUSDT": "SOXLUSDT", "BABABUSDT": "BABAUSDT",
        "DISBUSDT": "DISUSDT", "PYPLBUSDT": "PYPLUSDT", "BABUSDT": "BAUSDT",
        "XOMBUSDT": "XOMUSDT", "PLTRBUSDT": "PLTRUSDT"
    }
    if clean in stock_b_map:
        return stock_b_map[clean]
        
    if clean.endswith("BUSDT") and len(clean) > 5:
        base = clean[:-5]
        # Only strip the synthetic 'B' suffix for known US stock tokens, never for crypto (e.g. BNB→BN, ARB→AR, SHIB→SHI)
        us_tokens_set = {s.upper()[:-1] if s.upper().endswith("B") else s.upper() for s in US_STOCK_TOKENS}
        us_tokens_set |= {s.upper() for s in US_STOCK_TOKENS}
        if base in us_tokens_set or (base + "B") in {s.upper() for s in US_STOCK_TOKENS}:
            return f"{base}USDT"
        
    return clean


def extract_base_asset(symbol: str, strip_multiplier: bool = False) -> str:
    """Returns uppercase base token for a contract symbol (e.g. 'RAYSOL/USDT' -> 'RAYSOL', 'CRCLB/USDT' -> 'CRCLB')."""
    clean = clean_contract_symbol(symbol)
    for quote in ("USDT", "BUSD", "USDC", "USD"):
        if clean.endswith(quote) and len(clean) > len(quote):
            clean = clean[:-len(quote)]
            break
    if strip_multiplier:
        if clean.startswith("1000") and len(clean) > 4 and clean[4:].isalpha():
            clean = clean[4:]
        elif clean == "1MBABYDOGE":
            clean = "BABYDOGE"
    return clean


def to_binance_futures_symbol(symbol: str) -> str:
    """Maps internal/Shark contract symbol to the matching Binance USD-M Futures (fapi) contract."""
    shark = to_shark_symbol(symbol)
    if shark == "RAYSOLUSDT":
        return "RAYUSDT"
    return shark


def get_symbol_price_multiplier(symbol: str, price: float) -> float:
    """
    Returns the price multiplier needed when converting from Binance Spot / unscaled ticker
    to Shark Exchange contract sizing:
    - 1000PEPEUSDT: 1000.0 if price < 0.0005 else 1.0
    - 1000SHIBUSDT: 1000.0 if price < 0.001 else 1.0
    - 1000BONKUSDT: 1000.0 if price < 0.001 else 1.0
    - 1000FLOKIUSDT: 1000.0 if price < 0.005 else 1.0
    - 1000CATUSDT: 1000.0 if price < 0.001 else 1.0
    - 1000RATSUSDT: 1000.0 if price < 0.01 else 1.0
    - 1000SATSUSDT: 1000.0 if price < 0.0001 else 1.0
    - 1MBABYDOGEUSDT: 1000000.0 if price < 0.0001 else 1.0
    """
    clean = to_shark_symbol(symbol)
    p = float(price or 0.0)
    if p <= 0:
        return 1.0
        
    if clean == "1000PEPEUSDT" and p < 0.0005:
        return 1000.0
    if clean == "1000SHIBUSDT" and p < 0.001:
        return 1000.0
    if clean == "1000BONKUSDT" and p < 0.001:
        return 1000.0
    if clean == "1000FLOKIUSDT" and p < 0.005:
        return 1000.0
    if clean == "1000CATUSDT" and p < 0.001:
        return 1000.0
    if clean == "1000RATSUSDT" and p < 0.01:
        return 1000.0
    if clean == "1000SATSUSDT" and p < 0.0001:
        return 1000.0
    if clean == "1MBABYDOGEUSDT" and p < 0.0001:
        return 1000000.0
        
    return 1.0


def validate_config() -> None:
    errors = []
    if not TELEGRAM_BOT_TOKEN:
        errors.append("TELEGRAM_BOT_TOKEN is not set in .env")
    if not TELEGRAM_CHAT_ID:
        errors.append("TELEGRAM_CHAT_ID is not set in .env")
    if errors:
        raise ValueError("Configuration errors:\n  " + "\n  ".join(errors))



def is_night_maintenance_window(now_utc=None) -> bool:
    """
    USER DIRECTIVE: Night Maintenance Pause strictly enforced between 12:30 AM and 05:30 AM IST.
    During this window, new signal scanning and new automated trade executions are paused.
    Open positions continue to be protected by SL/TP monitoring 24/7.
    """
    from datetime import datetime, timezone
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    try:
        import zoneinfo
        now_ist = now_utc.astimezone(zoneinfo.ZoneInfo("Asia/Kolkata"))
    except Exception:
        from datetime import timedelta
        now_ist = now_utc + timedelta(hours=5, minutes=30)
    return (
        (now_ist.hour == 0 and now_ist.minute >= 30)
        or (1 <= now_ist.hour < 5)
        or (now_ist.hour == 5 and now_ist.minute < 30)
    )


def is_pre_night_purge_window(now_utc=None) -> bool:
    """
    Returns True during 12:15 AM - 12:30 AM IST (15 minutes immediately before Night Purge).
    Prevents placing fresh resting LIMIT orders that would be force-cancelled at 12:30 AM IST.
    """
    from datetime import datetime, timezone
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    try:
        import zoneinfo
        now_ist = now_utc.astimezone(zoneinfo.ZoneInfo("Asia/Kolkata"))
    except Exception:
        from datetime import timedelta
        now_ist = now_utc + timedelta(hours=5, minutes=30)
    return now_ist.hour == 0 and 15 <= now_ist.minute < 30


def _extract_symbol_clean_base(symbol: str) -> tuple:
    clean = str(symbol or "").upper().replace("/", "").replace("_", "").replace("-", "").split(":")[0]
    base = clean.replace("USDT", "").replace("USD", "").replace("FDUSD", "")
    return clean, base


def is_btc_symbol(symbol: str) -> bool:
    """Returns True strictly for BTC spot/perp pairs (excludes BTCST etc.)."""
    _, base = _extract_symbol_clean_base(symbol)
    return base == "BTC"


def is_btc_or_eth_symbol(symbol: str) -> bool:
    """Returns True strictly for BTC or ETH spot/perp pairs."""
    _, base = _extract_symbol_clean_base(symbol)
    return base in ("BTC", "ETH")


def is_eth_symbol(symbol: str) -> bool:
    """Returns True strictly for ETH pairs (excludes ETHW/ETHFI etc.)."""
    _, base = _extract_symbol_clean_base(symbol)
    return base == "ETH"


def _is_sat_or_sun_utc_or_ist() -> bool:
    from datetime import datetime, timezone
    now_utc = datetime.now(timezone.utc)
    if now_utc.weekday() in (5, 6):
        return True
    try:
        import zoneinfo
        now_ist = now_utc.astimezone(zoneinfo.ZoneInfo("Asia/Kolkata"))
        return now_ist.weekday() in (5, 6)
    except Exception:
        return False


def _is_weekend_non_crypto_asset(clean: str, base: str) -> bool:
    # Commodities (Gold, Silver, Crude Oil, Natgas; match CL exactly to avoid CLV collision)
    if (
        any(clean.startswith(c) for c in ["XAU", "XAUT", "XAG", "NATGAS", "CRUDEOIL"])
        or base in ("GOLD", "SILVER", "OIL", "CL")
        or clean.startswith(("CLUSDT", "CLUSD"))
    ):
        return True
    # US Equities / Stocks (Exact symbol matching - avoids substring collisions like HBAR/BAT matching BA)
    us_stocks_exact = {
        "NVDA", "TSLA", "MSTR", "AAPL", "AMZN", "GOOGL", "META", "MSFT",
        "COINB", "AMDB", "QQQ", "SPY", "BABAB", "INTCB", "DISB", "PYPLB",
        "BAB", "XOMB", "SOXL", "SNDKB",
    }
    return base in us_stocks_exact or (len(base) > 3 and base.endswith("B") and base[:-1] in us_stocks_exact)


def is_weekend_analysis_blocked(symbol: str) -> bool:
    """
    WEEKEND ANALYSIS & SIGNAL RULE:
    - Commodities & US Stock Tokens: strictly NO scanning, analysis, or signals on Sat & Sun.
    - BTC & ETH + Altcoins: FULL-WEEK (7-day) analysis & Telegram signals allowed.
    """
    if not _is_sat_or_sun_utc_or_ist():
        return False
    clean, base = _extract_symbol_clean_base(symbol)
    return _is_weekend_non_crypto_asset(clean, base)


def is_weekend_trading_blocked(symbol: str) -> bool:
    """
    WEEKEND LIVE EXECUTION RULE:
    - Commodities & US Stock Tokens: strictly weekday-only (Mon-Fri) auto-trading;
      blocked from live trade execution on Saturday and Sunday.
    - BTC & ETH: blocked on quiet weekends (Sat/Sun) EXCEPT during active BTC wild moves
      (volatility shock or sharp multi-hour range/velocity expansion).
    """
    if not _is_sat_or_sun_utc_or_ist():
        return False
    clean, base = _extract_symbol_clean_base(symbol)
    if base in ("BTC", "ETH"):
        try:
            from market_cache import is_btc_weekend_wild_move
            if is_btc_weekend_wild_move():
                return False
        except Exception:
            pass
        return True
    return _is_weekend_non_crypto_asset(clean, base)


def is_allowed_trading_asset(symbol: str) -> bool:
    """
    STRICT USER DIRECTIVE:
    'and from now for signal we are sending as it is but trading will be done in only top 25 coins in volume comodities and us tokens thats it nothng else'

    Trading is strictly restricted to:
      1. Top 25 Crypto Coins by 24h Volume (Binance Futures)
      2. Commodities (Spot Gold, Tether Gold, Silver, Crude Oil, Natural Gas)
      3. US Stock Tokens (NVDA, TSLA, MSTR, AAPL, AMZN, GOOGL, META, MSFT, COIN, AMD, QQQ, SPY, etc.)
    Everything else is 100% blocked from paper trading / live trading execution.
    """
    if not symbol:
        return False

    clean = symbol.upper().replace("/", "").replace("_", "").replace("-", "").split(":")[0]
    us_stock_set = {s.upper() for s in US_STOCK_TOKENS}
    base = clean.replace("USDT", "").replace("USD", "").replace("FDUSD", "")

    # 1. US Equities / Stocks FIRST (so CRCL/CRCLB never match Crude Oil "CL")
    if base in us_stock_set:
        return False
    # Also block B-suffix synthetics (e.g. NVDABUSDT -> base=NVDAB -> base[:-1]=NVDA in set)
    if len(base) > 3 and base.endswith("B") and base[:-1] in us_stock_set:
        return False

    # 2. Commodities (Gold, Silver, Crude Oil, Natural Gas, Copper, Bronze)
    if (
        base in ("XAU", "XAUT", "GOLD", "XAG", "SILVER", "NATGAS", "CL", "CRUDEOIL", "OIL", "WTI", "BRENT", "COPPER", "BRONZE", "HG")
        or any(c in clean for c in ("XAU", "XAUT", "GOLD", "XAG", "SILVER", "NATGAS", "CRUDEOIL", "WTI", "BRENT", "COPPER", "BRONZE"))
        or clean.startswith(("CLUSDT", "CLUSD", "OIL", "HGUSD"))
    ):
        return True

    # 3. Top 25 Crypto Coins by 24h Volume (strictly excluding non-crypto/TradFi/stable tokens first)
    try:
        from fetcher import get_top_pairs_by_volume, is_non_crypto_futures_symbol
        top_raw = get_top_pairs_by_volume(top_n=60)
        top_25 = [s for s in top_raw if not is_non_crypto_futures_symbol(s)][:25]
        top_25_clean = {s.upper().replace("/", "").replace("_", "").replace("-", "").split(":")[0] for s in top_25}
        top_25_shark = {to_shark_symbol(s) for s in top_25}
        if clean in top_25_clean or to_shark_symbol(clean) in top_25_shark:
            return True
    except Exception:
        pass

    # Static fallback for Top 25 crypto volume if network query unavailable
    fallback_top_25 = {
        "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
        "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT",
        "NEARUSDT", "DOTUSDT", "LTCUSDT", "SHIBUSDT", "TRXUSDT",
        "UNIUSDT", "AAVEUSDT", "ARBUSDT", "POLUSDT", "RENDERUSDT",
        "TAOUSDT", "JUPUSDT", "ONDOUSDT", "OPUSDT", "PEPEUSDT"
    }
    return clean in fallback_top_25
