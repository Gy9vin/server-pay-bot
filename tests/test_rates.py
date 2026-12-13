from decimal import Decimal as D
from rates import parse_cbr

def test_parse_cbr():
    data = {"Valute": {"USD": {"Value": 81.5, "Nominal": 1}, "EUR": {"Value": 95.25, "Nominal": 1}, "JPY": {"Value": 55, "Nominal": 100}}}
    assert parse_cbr(data) == {"USD": D("81.5"), "EUR": D("95.25")}
