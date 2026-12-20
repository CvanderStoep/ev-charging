import pandas as pd
import pytest

from backtest import (ENERGY_TAX, assumed_window, continuous_profile, cost_direct, find_window, kwh_after,
                      live_profile, plug_windows, sessions, setting_departure, solar_kwh, split_sessions,
                      without_netting)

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
    assert row["aangesloten"] == "Sat 28-11 17:00"
    assert row["los"] == "29-11 07:00"
    # zonder netdata: alles netstroom, dus marktprijs + energiebelasting
    assert row["zaptec"] == pytest.approx(6 * (0.30 + ENERGY_TAX))
    assert row["direct"] == pytest.approx(6 * (0.30 + ENERGY_TAX))  # 17-20 uur
    assert row["A"] == pytest.approx(6 * (0.10 + ENERGY_TAX))  # 02-05 uur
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


def states(*events):
    idx = [ts(t).tz_convert("UTC") for t, _ in events]
    return pd.Series([v for _, v in events], index=idx)


def test_plug_windows_ignores_unplug_blip_and_keeps_open_window():
    s = states(
        ("2026-12-07 20:55", "connected_requesting"),
        ("2026-12-08 02:02", "connected_charging"),
        ("2026-12-08 03:14", "connected_finished"),
        ("2026-12-08 09:42", "connected_charging"),  # flits bij loskoppelen
        ("2026-12-08 09:43", "disconnected"),
        ("2026-12-08 09:43", "connected_requesting"),  # flits na loskoppelen: < 5 min
        ("2026-12-08 09:44", "disconnected"),
        ("2026-12-08 12:01", "connected_requesting"),
    )
    w = plug_windows(s)
    assert w == [(ts("2026-12-07 20:55"), ts("2026-12-08 09:43")), (ts("2026-12-08 12:01"), None)]


def test_find_window():
    w = [(ts("2026-12-07 20:55"), ts("2026-12-08 09:43")), (ts("2026-12-08 12:01"), None)]
    assert find_window(w, ts("2026-12-08 02:02"), ts("2026-12-08 03:13")) == w[0]
    assert find_window(w, ts("2026-12-09 02:00"), ts("2026-12-09 04:00")) == w[1]
    assert find_window(w, ts("2026-12-06 02:00"), ts("2026-12-06 04:00")) is None


def test_setting_departure_follows_history():
    assert setting_departure(ts("2026-12-01 19:00")) == ts("2026-12-02 17:00")
    assert setting_departure(ts("2026-12-01 10:00")) == ts("2026-12-01 17:00")
    assert setting_departure(ts("2026-12-07 20:55")) == ts("2026-12-08 08:00")


def test_kwh_after():
    assert kwh_after(ts("2026-12-08 01:00"), 7.0, 3.5, ts("2026-12-08 09:00")) == pytest.approx(0.0)
    assert kwh_after(ts("2026-12-08 08:00"), 7.0, 3.5, ts("2026-12-08 09:00")) == pytest.approx(3.5)
    assert kwh_after(ts("2026-12-08 10:00"), 7.0, 3.5, ts("2026-12-08 09:00")) == pytest.approx(7.0)
    assert kwh_after(ts("2026-12-08 10:00"), 7.0, 3.5, None) == 0.0


def test_session_with_real_window_and_battery():
    power, prices = make_data()
    windows = [(ts("2026-11-28 18:00").tz_convert("UTC"), ts("2026-11-29 04:00").tz_convert("UTC"))]
    batt = pd.Series(-500.0, index=power.index)  # batterij ontlaadt continu 0,5 kW
    df = sessions(power, prices, 17, 7, windows=windows, battery_w=batt)
    row = df.iloc[0]
    assert row["bron"] == "echt"
    assert row["los"] == "29-11 04:00"
    # A met vertrek = loskoppelen (04:00): 02-04 uur goedkoop (4 kWh), 2 kWh in het goedkoopste dure uur
    assert row["laat_A"] == pytest.approx(0.0)
    # accu -> auto: 3 uur laden, steeds 0,5 kW uit de batterij
    assert row["accu"] == pytest.approx(1.5)


def test_continuous_profile_energy():
    prof = continuous_profile(ts("2026-12-08 01:00"), 5.0, 3.5)
    assert prof.sum() / 1000 / 60 == pytest.approx(5.0)
    assert prof.index[0] == ts("2026-12-08 01:00").tz_convert("UTC")


def test_solar_kwh_only_counts_export_that_was_there_without_car():
    idx = pd.date_range(ts("2026-12-08 12:00").tz_convert("UTC"), periods=60, freq="min")
    car = pd.Series(2000.0, index=idx)  # 2 kW, 1 uur = 2 kWh
    base = pd.Series(-500.0, index=idx)  # huis levert zonder auto 0,5 kW terug
    assert solar_kwh(car, base) == pytest.approx(0.5)
    base = pd.Series(-3000.0, index=idx)  # meer teruglevering dan de auto gebruikt
    assert solar_kwh(car, base) == pytest.approx(2.0)
    base = pd.Series(300.0, index=idx)  # afname: geen zon over
    assert solar_kwh(car, base) == pytest.approx(0.0)
    assert solar_kwh(car, None) == 0.0


def test_without_netting():
    # 10 kWh tegen marktprijs EUR 2,00; 4 kWh daarvan eigen zon: belasting alleen over 6 kWh netstroom
    assert without_netting(2.0, 10.0, 4.0) == pytest.approx(2.0 + ENERGY_TAX * 6)


def test_session_with_solar_is_cheaper_without_netting():
    power, prices = make_data()
    base = pd.Series(-5000.0, index=power.index)  # stel: het huis leverde de hele tijd 5 kW terug
    df = sessions(power, prices, 17, 7, base_w=base)
    row = df.iloc[0]
    assert row["zon_Z"] == pytest.approx(6.0)
    assert row["zaptec"] == pytest.approx(6 * 0.30)  # alleen gemiste teruglevering, geen belasting


def test_live_profile_holds_last_decision_max_10_minutes():
    u = lambda t: ts(t).tz_convert("UTC")
    would = pd.Series([0.0, 3.5, 3.5], index=[u("2026-12-08 01:00"), u("2026-12-08 01:05"), u("2026-12-08 01:10")])
    prof = live_profile(would, u("2026-12-08 01:00"), u("2026-12-08 02:00"))
    # 01:05-01:20 op 3,5 kW (laatste beslissing 01:10 geldt nog 10 minuten), daarna 0
    assert prof.sum() / 1000 / 60 == pytest.approx(3.5 * 15 / 60)
    assert live_profile(would, u("2026-12-09 01:00"), u("2026-12-09 02:00")) is None


def test_session_with_live_b_start_and_live_a():
    power, prices = make_data()
    u = lambda t: ts(t).tz_convert("UTC")
    windows = [(u("2026-11-28 18:00"), u("2026-11-29 10:00"))]
    # B koos live een blok vanaf 02:00; A zou live van 02:00 tot 05:00 laden op 2 kW
    b_start = pd.Series([u("2026-11-29 02:00").timestamp()], index=[u("2026-11-28 18:05")])
    a_times = pd.date_range(u("2026-11-28 18:00"), u("2026-11-29 10:00"), freq="5min", inclusive="left")
    a_live = pd.Series([2.0 if u("2026-11-29 02:00") <= t < u("2026-11-29 05:00") else 0.0 for t in a_times],
                       index=a_times)
    df = sessions(power, prices, 17, 7, windows=windows, live_a=a_live, live_b_start=b_start)
    row = df.iloc[0]
    assert row["Bl_start"] == "29-11 02:00"
    assert row["B_live"] == pytest.approx(6 * (0.10 + ENERGY_TAX))  # 02-05 uur, 2 kW
    assert row["kWh_Al"] == pytest.approx(6.0)
    assert row["A_live"] == pytest.approx(6 * (0.10 + ENERGY_TAX))
