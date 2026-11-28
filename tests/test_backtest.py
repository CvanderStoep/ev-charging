import pandas as pd
import pytest

from backtest import cost_direct, sessions

TZ = "Europe/Amsterdam"


def make_data():
    # uurprijzen 28-11 12:00 t/m 29-11 12:00 lokaal: overdag 0.30, 's nachts 02-05 uur 0.10
    hours = pd.date_range("2026-11-28 12:00", "2026-11-29 12:00", freq="h", tz=TZ, inclusive="left")
    prices = pd.Series([0.10 if 2 <= h.hour < 5 else 0.30 for h in hours], index=hours.tz_convert("UTC"))
    # werkelijk laden (Zaptec): 23:00-02:00 op 2 kW = 6 kWh in dure uren
    minutes = pd.date_range("2026-11-28 12:00", "2026-11-29 12:00", freq="min", tz=TZ, inclusive="left")
    power = pd.Series([2000.0 if h.hour in (23, 0, 1) else 0.0 for h in minutes], index=minutes.tz_convert("UTC"))
    return power, prices


def test_session_costs():
    power, prices = make_data()
    df = sessions(power, prices, plug_in_hour=17, departure_hour=7)
    assert len(df) == 1
    row = df.iloc[0]
    assert row["kWh"] == pytest.approx(6.0)
    assert row["kW"] == pytest.approx(2.0)
    assert row["venster"] == "17:00-07:00"
    assert row["zaptec"] == pytest.approx(6 * 0.30)
    assert row["direct"] == pytest.approx(6 * 0.30)  # 17-20 uur
    assert row["ons"] == pytest.approx(6 * 0.10)  # 02-05 uur
    assert row["ons_uren"] == "02,03,04"


def test_cost_direct_missing_price_is_nan():
    _, prices = make_data()
    start = pd.Timestamp("2026-11-29 11:00", tz=TZ).tz_convert("UTC")
    assert pd.isna(cost_direct(start, 4.0, 2.0, prices))
