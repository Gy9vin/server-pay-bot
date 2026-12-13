from datetime import date
from decimal import Decimal as D
import logic as L

def test_next_due_plain_and_feb_and_year():
    assert L.next_due(date(2026,1,31), 30) == date(2026,3,2)
    assert L.next_due(date(2026,12,20), 30) == date(2027,1,19)
    assert L.next_due(date(2026,10,19), 365) == date(2027,10,19)
    assert L.next_due(date(2026,10,19), 7) == date(2026,10,26)

def test_monthly():
    assert L.monthly(D("1500"), 30) == D("1500.00")
    assert L.monthly(D("3650"), 365) == D("300.00")
    assert L.monthly(D("100"), 90) == D("33.33")

def test_sum_by_currency_and_to_rub():
    t = L.sum_by_currency([(D("10"),"USD"),(D("5"),"USD"),(D("100"),"RUB")])
    assert t == {"USD": D("15"), "RUB": D("100")}
    assert L.to_rub(t, {"USD": D("90"), "EUR": D("100")}) == D("1450.00")
    assert L.to_rub(t, None) is None
    assert L.to_rub({"EUR": D("1")}, {"USD": D("90")}) is None
    assert L.to_rub({"RUB": D("5")}, None) == D("5.00")

def test_needs_reminder():
    t = date(2026,10,19)
    assert L.needs_reminder(date(2026,10,22), t, None)   # 3
    assert L.needs_reminder(date(2026,10,20), t, None)   # 1
    assert L.needs_reminder(t, t, None)                  # 0
    assert L.needs_reminder(date(2026,10,10), t, None)   # просрочка
    assert not L.needs_reminder(date(2026,10,21), t, None)  # 2
    assert not L.needs_reminder(date(2026,11,19), t, None)
    assert not L.needs_reminder(date(2026,10,20), t, t)  # уже слали сегодня

def test_parse_amount():
    assert L.parse_amount("1 500,50") == D("1500.50")
    assert L.parse_amount("1500.5") == D("1500.5")
    for bad in ("abc", "-5", "0", "", "1.234", "1,2,3"):
        assert L.parse_amount(bad) is None, bad

def test_parse_date():
    assert L.parse_date("5.11.2026") == date(2026,11,5)
    assert L.parse_date("05.11.2026") == date(2026,11,5)
    for bad in ("05.11.26", "31.02.2026", "2026-11-05", "abc"):
        assert L.parse_date(bad) is None, bad

def test_parse_period():
    assert L.parse_period("45") == 45
    for bad in ("0", "-1", "3651", "abc", "1.5", "²", "٣٠"):
        assert L.parse_period(bad) is None, bad


def test_monthly_daily_is_price_times_30():
    assert L.monthly(D("150"), 1) == D("4500.00")
    assert L.monthly(D("33.33"), 1) == D("999.90")

def test_needs_reminder_without_date_never():
    assert not L.needs_reminder(None, date(2026,10,19), None)
