import copy

import pytest

import services_courier_tariffs as tariffs

CONFIG = copy.deepcopy(tariffs.load_tariff_config())
CONFIG["sector_pricing"]["morning_discount"] = {"amount": 1, "until_hour": 11, "below": 11, "min": 5}


def _point(fee):
    return next(p for p in CONFIG["sector_pricing"]["points"] if p["fee"] == fee)


@pytest.mark.parametrize("hour,fee,charged", [
    (8, 7, 6), (10, 7, 6), (11, 7, 7), (20, 7, 7),
    (8, 6, 5), (8, 11, 11), (8, 15, 15),
])
def test_morning_discount(monkeypatch, hour, fee, charged):
    monkeypatch.setattr(tariffs, "_lima_hour", lambda: hour)
    point = _point(fee)
    assert tariffs.sector_fee_for_point(point["lat"], point["lng"], CONFIG)["fee"] == charged


def test_without_promo_nothing_changes(monkeypatch):
    monkeypatch.setattr(tariffs, "_lima_hour", lambda: 8)
    point = _point(7)
    assert tariffs.sector_fee_for_point(point["lat"], point["lng"])["fee"] == 7
