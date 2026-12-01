import pandas as pd
import pytest

from backtest import assumed_window, cost_direct, sessions, split_sessions

TZ = "Europe/Amsterdam"


def ts(s):
    return pd.Timestamp(s, tz=TZ)


def power_series(start, end, charging):
    """Minuutreeks (UTC) met 2000 W in de opgegeven lokale [van, tot)-intervallen, anders 0."""
    minutes = pd.date_range(start, end, freq="min", tz=TZ, inclusive="left")
    values = [0.0] * len(minutes)
    for lo, hi in charging:
        lo, hi = ts(lo), ts(hi)
        for i, m in enumerate(minutes):
            if lo <= m < hi:
                values[i] = 2000.0
    return pd.Series(values, index=minutes.tz_convert("UTC"))


def make_data():
    # uurprijzen 28-11 12:00 t/m 29-11 12:00 lokaal: overdag 0.30, 's nachts 02-05 uur 0.10
    hours = pd.date_range("2026-11-28 12:00", "2026-11-29 12:00", freq="h", tz=TZ, inclusive="left")
    prices = pd.Series([0.10 if 2 <= h.hour < 5 else 0.30 for h in hours], index=hours.tz_convert("UTC"))
    # werkelijk laden (Zaptec): 23:00-02:00 op 2 kW = 6 kWh in dure uren
    power = power_series("2026-11-28 12:00", "2026-11-29 12:00", [("2026-11-28 23:00", "2026-11-29 02:00")])
    return power, prices


def test_session_costs():
    power, prices = make_data()
    df = sessions(power, prices, plug_in_hour=17, departure_hour=7)
    assert len(df) == 1
    row = df.iloc[0]
    assert row["kWh"] == pytest.approx(6.0)
    assert row["kW"] == pytest.approx(2.0)
    assert row["aangesloten"] == "28-11 17:00"
    assert row["vertrek"] == "29-11 07:00"
    assert row["zaptec"] == pytest.approx(6 * 0.30)
    assert row["direct"] == pytest.approx(6 * 0.30)  # 17-20 uur
    assert row["A"] == pytest.approx(6 * 0.10)  # 02-05 uur
    assert row["A_uren"] == "02,03,04"
    # B: venster 24 u vanaf 17:00, blok van 21/2 = 10,5 u; de goedkoopste 3 uur (02-05) liggen erin, rest 0.30
    assert row["B"] > row["A"] and row["B"] <= row["direct"]


def test_session_across_noon_stays_one():
    power = power_series("2026-11-21 00:00", "2026-11-23 00:00", [("2026-11-22 03:00", "2026-11-22 15:00")])
    assert len(split_sessions(power.tz_convert(TZ), gap_hours=6)) == 1


def test_short_pause_stays_in_session_long_pause_splits():
    power = power_series("2026-11-21 12:00", "2026-11-23 12:00", [
        ("2026-11-21 23:00", "2026-11-22 01:00"),
        ("2026-11-22 04:00", "2026-11-22 06:00"),  # 3 uur pauze: zelfde sessie
        ("2026-11-22 22:00", "2026-11-23 02:00"),  # 16 uur pauze: nieuwe sessie
    ])
    s = split_sessions(power.tz_convert(TZ), gap_hours=6)
    assert [(a.strftime("%d %H:%M"), b.strftime("%d %H:%M")) for a, b in s] == [
        ("21 23:00", "22 05:59"),
        ("22 22:00", "23 01:59"),
    ]


def test_window_evening_start():
    plug_in, dep = assumed_window(ts("2026-11-28 23:00"), ts("2026-11-29 01:59"), None, 17, 7)
    assert (plug_in, dep) == (ts("2026-11-28 17:00"), ts("2026-11-29 07:00"))


def test_window_early_morning_start_uses_previous_evening():
    plug_in, dep = assumed_window(ts("2026-11-29 02:00"), ts("2026-11-29 04:59"), None, 17, 7)
    assert (plug_in, dep) == (ts("2026-11-28 17:00"), ts("2026-11-29 07:00"))


def test_window_daytime_start_is_plug_in():
    plug_in, dep = assumed_window(ts("2026-11-20 15:16"), ts("2026-11-20 20:00"), None, 17, 7)
    assert (plug_in, dep) == (ts("2026-11-20 15:16"), ts("2026-11-21 07:00"))


def test_window_not_before_previous_session_and_extends_to_end():
    plug_in, dep = assumed_window(ts("2026-11-22 12:00"), ts("2026-11-23 06:00"), ts("2026-11-22 09:00"), 17, 7)
    assert plug_in == ts("2026-11-22 12:00")
    plug_in, dep = assumed_window(ts("2026-11-21 23:00"), ts("2026-11-22 11:59"), None, 17, 7)
    assert dep == ts("2026-11-22 12:00")


def test_window_on_dst_day():
    # 25-10-2026: wintertijd; 17:00 blijft 17:00 kloktijd
    plug_in, dep = assumed_window(ts("2026-10-25 22:00"), ts("2026-10-26 01:00"), None, 17, 7)
    assert plug_in == ts("2026-10-25 17:00")
    plug_in, dep = assumed_window(ts("2026-10-25 03:30"), ts("2026-10-25 04:00"), None, 17, 7)
    assert plug_in == ts("2026-10-24 17:00")
    assert dep == ts("2026-10-25 07:00")
    assert (dep - plug_in) == pd.Timedelta(hours=15)  # nacht van 25 uur


def test_cost_direct_missing_price_is_nan():
    _, prices = make_data()
    start = ts("2026-11-29 11:00").tz_convert("UTC")
    assert pd.isna(cost_direct(start, 4.0, 2.0, prices))


def test_window_with_departure_17_daytime_start_is_plug_in():
    # met vertrek 17:00 blijft laden dat overdag begint 'aangesloten op dat moment'
    plug_in, dep = assumed_window(ts("2026-11-20 10:00"), ts("2026-11-20 14:00"), None, 17, 17)
    assert (plug_in, dep) == (ts("2026-11-20 10:00"), ts("2026-11-20 17:00"))
    plug_in, dep = assumed_window(ts("2026-11-21 02:00"), ts("2026-11-21 05:00"), None, 17, 17)
    assert (plug_in, dep) == (ts("2026-11-20 17:00"), ts("2026-11-21 17:00"))
