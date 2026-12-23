from datetime import datetime, timedelta, timezone

import pytest

from services_courier_errands import address_changed, errand_fee, errand_notes, is_peak, normalize_phone
from services_courier_tariffs import load_tariff_config, sector_fee_for_point, point_in_coverage_polygon


def utc(day, hour):
    # Diciembre 2026: el 21 es lunes y el 25 viernes. Lima = UTC-5.
    return datetime(2026, 12, day, hour, tzinfo=timezone(timedelta(hours=-5)))


def inside_points():
    cfg = load_tariff_config()
    return [
        (p["lat"], p["lng"], p["fee"])
        for p in cfg["sector_pricing"]["points"]
        if point_in_coverage_polygon(p["lat"], p["lng"], cfg)
    ]


def test_horas_pico_en_hora_de_lima():
    assert is_peak(utc(21, 19)) and is_peak(utc(25, 13))
    assert not is_peak(utc(21, 13)) and not is_peak(utc(25, 15))


def test_cobra_el_sector_mas_caro_en_los_dos_sentidos():
    points = inside_points()
    cheap = min(points, key=lambda p: p[2])[:2]
    dear = max(points, key=lambda p: p[2])[:2]
    expected = sector_fee_for_point(*dear)["fee"]
    for a, b in ((cheap, dear), (dear, cheap)):
        fee = errand_fee(a, b, distance_km=2, moment=utc(21, 10))
        assert fee["base_fee"] == expected
        assert fee["fee"] == round(expected * 1.5, 2)


@pytest.mark.parametrize("pickup_outside", [True, False])
def test_rechaza_puntos_fuera_de_cobertura(pickup_outside):
    ok = inside_points()[0][:2]
    far = (-12.0464, -77.0428)
    a, b = (far, ok) if pickup_outside else (ok, far)
    with pytest.raises(ValueError, match="cobertura"):
        errand_fee(a, b, distance_km=1, moment=utc(21, 10))


def test_telefonos():
    assert normalize_phone("+51 987 654 321") == "987654321"
    with pytest.raises(ValueError):
        normalize_phone("12345")


def test_notas_llevan_los_dos_contactos():
    notes = errand_notes({
        "pickup_address": "Jr. A", "sender_name": "Ana", "sender_phone": "987654321",
        "item": "Caja", "dropoff_address": "Jr. B", "recipient_name": "Max",
        "recipient_phone": "912345678",
    })
    assert "Ana - 987654321" in notes and "Max - 912345678" in notes


def test_rechaza_el_mismo_punto():
    lat, lng = inside_points()[0][:2]
    for other in ((lat, lng), (lat + 0.0001, lng)):  # ~11 m
        with pytest.raises(ValueError, match="mismo"):
            errand_fee((lat, lng), other, distance_km=0, moment=utc(21, 10))


def test_detecta_direccion_cambiada():
    assert address_changed("Jr. A", "Jr. C")
    assert not address_changed("Jr. A", " Jr. A ") and not address_changed("Jr. A", None)
