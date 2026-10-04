"""FX lookup for storefront display prices (core_gateway).

Reads the shared ``fx_rates`` table — the same Postgres as mpx-payments
(DB ``mpx_marketplace_prod``), refreshed ~2x/day by the admin portal from
open.er-api.com. ``rate_to_usd`` = units of the currency per 1 USD.

Why this exists: the storefront wants to quote each skill in the shopper's
currency (HKD, CNY, ...) while checkout always charges the skill's canonical
price (``price_cents``/``currency`` on ``marketplace_skills``). Conversion
happens here, server-side, so the PWA never holds a rates table.

Lookup chain (never break the storefront on rates):

  1. fx_rates table — fresh value from the daily refresh; updates the cache.
  2. last-known cache — in-memory copy of the most recently seen rate per
     currency. Used when the table row is missing or the read fails.
  3. None — caller omits ``display_price`` and the client falls back to the
     canonical price. A missing rate must degrade, never 500.
"""

from __future__ import annotations

import logging
import re
import time
from decimal import ROUND_HALF_UP, Decimal

logger = logging.getLogger("core_gateway.fx")

# Currencies whose minor unit is NOT 1/100 (mirrors mpx-payments fx.py and
# Stripe's list). rate_to_usd is in *whole units*, so converting price_cents
# (minor units) between currencies needs the exponent.
ZERO_DECIMAL = {
    "BIF", "CLP", "DJF", "GNF", "IDR", "ISK", "JPY", "KMF", "KRW", "LAK",
    "MGA", "PYG", "RWF", "UGX", "UYI", "VND", "VUV", "XAF", "XOF", "XPF",
}
THREE_DECIMAL = {"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"}

USD = "USD"

_CURRENCY_RE = re.compile(r"^[A-Za-z]{3}$")

# Last known rate per currency: {CODE: (rate_to_usd, seen_at_unix)}.
_CACHE: dict[str, tuple[Decimal, float]] = {}

# _get_pg_pool is injected by main.py at import time, matching robots.py and
# marketplace.py.
_get_pg_pool = None


def init(pool_getter):
    global _get_pg_pool
    _get_pg_pool = pool_getter


async def get_pool():
    return await _get_pg_pool()


def normalise_currency(code: str | None) -> str | None:
    """Uppercase + validate a 3-letter ISO 4217 code. None when invalid."""
    if not code:
        return None
    cur = code.strip().upper()
    return cur if _CURRENCY_RE.match(cur) else None


def minor_exponent(currency: str) -> int:
    cur = normalise_currency(currency) or USD
    if cur in ZERO_DECIMAL:
        return 0
    if cur in THREE_DECIMAL:
        return 3
    return 2


def _remember(currency: str, rate: Decimal) -> None:
    _CACHE[currency] = (rate, time.time())


async def _db_rate(currency: str) -> Decimal | None:
    """fx_rates lookup; None when missing. Throws on DB failure (caller
    falls back to the cache)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT rate_to_usd FROM fx_rates WHERE currency = $1", currency,
        )
    return Decimal(row["rate_to_usd"]) if row is not None else None


async def rate_to_usd(currency: str) -> Decimal | None:
    """Rate for a currency: fresh table value → last-known cache → None."""
    cur = normalise_currency(currency)
    if cur is None:
        return None
    if cur == USD:
        return Decimal("1.0")

    # 1. Fresh value from fx_rates (also refreshes the cache).
    try:
        rate = await _db_rate(cur)
    except Exception as exc:  # noqa: BLE001 — rates must never break the store
        logger.warning("fx lookup failed for %s (%s) — using last known", cur, exc)
        rate = None
    if rate is not None:
        _remember(cur, rate)
        return rate

    # 2. Last known value.
    cached = _CACHE.get(cur)
    if cached is not None:
        logger.warning("fx miss for %s — using last known rate %s", cur, cached[0])
        return cached[0]

    # 3. Never seen — caller omits display_price.
    logger.warning("no fx rate for %s — display conversion skipped", cur)
    return None


async def display_price_for(
    price_cents: int,
    listing_currency: str,
    display_currency: str,
) -> dict | None:
    """Convert a skill's canonical price into a shopper display price.

    Args:
        price_cents: canonical price in the marketplace's universal 2-dp
            minor convention — always ``amount x 100`` for the listing
            currency (e.g. 2000 for $20.00, 1_000_000 for IDR 10,000).
            This is how ``marketplace_skills`` stores every currency and how
            the canonical ``price.amount`` (cents / 100) is presented.
        listing_currency: the skill's listing currency (default USD).
        display_currency: the shopper's requested display currency.

    Returns::
        {"amount": float, "currency": str}

    ...with ``amount`` in whole units quantized to the display currency's
    minor units (rounding half-up), or ``None`` when no conversion applies:
    malformed/same currency, free skill, or a missing rate. ``None`` is a
    contract signal: keep the canonical price, never a made-up number.
    """
    listing = normalise_currency(listing_currency) or USD
    display = normalise_currency(display_currency)
    if display is None or display == listing:
        return None
    if price_cents is None or price_cents <= 0:
        return None

    rate_listing = Decimal("1.0") if listing == USD else await rate_to_usd(listing)
    if rate_listing is None:
        return None
    rate_display = await rate_to_usd(display)
    if rate_display is None:
        return None

    display_exp = minor_exponent(display)

    # Canonical whole units of the listing currency (marketplace 2-dp minor
    # convention) → USD → display whole units → display minor units, rounded
    # half-up. rate_to_usd is whole units per 1 USD.
    listing_units = Decimal(price_cents) / Decimal(100)
    usd_units = listing_units / rate_listing
    display_minor = (
        usd_units * rate_display * (Decimal(10) ** display_exp)
    ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)

    amount = round(int(display_minor) / (10 ** display_exp), display_exp)
    return {"amount": amount, "currency": display}
