import logging
import time
from decimal import Decimal

import aiohttp

URL = "https://www.cbr-xml-daily.ru/daily_json.js"
TTL = 6 * 3600
log = logging.getLogger(__name__)

_cache: dict[str, Decimal] | None = None
_cache_at: float = 0.0


def parse_cbr(data: dict) -> dict[str, Decimal]:
    out = {}
    for cur in ("USD", "EUR"):
        v = data["Valute"][cur]
        out[cur] = Decimal(str(v["Value"])) / v["Nominal"]
    return out


async def get_rates() -> dict[str, Decimal] | None:
    global _cache, _cache_at
    if _cache is not None and time.monotonic() - _cache_at < TTL:
        return _cache
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(URL) as resp:
                resp.raise_for_status()
                data = await resp.json(content_type=None)
        _cache = parse_cbr(data)
        _cache_at = time.monotonic()
    except Exception:
        log.exception("CBR rates fetch failed")
    return _cache
