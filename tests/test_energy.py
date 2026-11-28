import pytest

from ev_charging.energy import energy_needed_kwh


def test_from_percentages():
    # 30% -> 80% van 42 kWh = 21 kWh, plus 10% marge
    assert energy_needed_kwh(30, 80) == pytest.approx(21 * 1.1)


def test_default_when_not_filled_in():
    assert energy_needed_kwh() == pytest.approx(15 * 1.1)
    assert energy_needed_kwh(current_pct=40) == pytest.approx(15 * 1.1)


def test_target_below_current_is_zero():
    assert energy_needed_kwh(85, 80) == 0.0


def test_custom_margin_and_capacity():
    assert energy_needed_kwh(0, 100, capacity_kwh=40, margin=0) == pytest.approx(40)


@pytest.mark.parametrize("current,target", [(-1, 80), (30, 101)])
def test_invalid_percentages(current, target):
    with pytest.raises(ValueError):
        energy_needed_kwh(current, target)
