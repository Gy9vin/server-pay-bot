import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Iterable

CURRENCIES = {"RUB": "₽", "USD": "$", "EUR": "€"}
REMIND_DAYS = {3, 1, 0}
_C = Decimal("0.01")

def next_due(due: date, period_days: int) -> date:
    return due + timedelta(days=period_days)

def monthly(amount: Decimal, period_days: int) -> Decimal:
    return (amount / period_days * 30).quantize(_C, ROUND_HALF_UP)

def sum_by_currency(items: Iterable[tuple[Decimal, str]]) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for amount, cur in items:
        out[cur] = out.get(cur, Decimal(0)) + amount
    return out

def to_rub(totals: dict[str, Decimal], rates: dict[str, Decimal] | None) -> Decimal | None:
    total = Decimal(0)
    for cur, v in totals.items():
        if cur == "RUB":
            total += v
        elif rates and cur in rates:
            total += v * rates[cur]
        else:
            return None
    return total.quantize(_C, ROUND_HALF_UP)

def days_left(due: date, today: date) -> int:
    return (due - today).days

def needs_reminder(due: date | None, today: date, last_notified: date | None) -> bool:
    if due is None or last_notified == today:   # посуточные записи (без даты) не напоминают
        return False
    d = days_left(due, today)
    return d < 0 or d in REMIND_DAYS

def parse_amount(text: str) -> Decimal | None:
    s = re.sub(r"\s+", "", text).replace(",", ".")
    if not re.fullmatch(r"\d+(\.\d{1,2})?", s):
        return None
    try:
        v = Decimal(s)
    except InvalidOperation:
        return None
    return v if v > 0 else None

def parse_date(text: str) -> date | None:
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", text.strip())
    if not m:
        return None
    try:
        return date(int(m[3]), int(m[2]), int(m[1]))
    except ValueError:
        return None

def parse_period(text: str) -> int | None:
    s = text.strip()
    if not (s.isascii() and s.isdigit()):
        return None
    n = int(s)
    return n if 1 <= n <= 3650 else None
