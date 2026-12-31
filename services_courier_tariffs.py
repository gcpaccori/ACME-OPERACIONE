from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any


CONFIG_PATH = Path(__file__).with_name("courier_tariff_config.json")
# Peru no cambia de hora: UTC-5 todo el año.
LIMA = timezone(timedelta(hours=-5))


@dataclass
class TariffZoneOverride:
    zone_id: str | None
    code: str
    label: str
    base_fee: float | None
    estimated_minutes: int | None = None


def _number(value: Any, fallback: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return fallback
        return float(value)
    except (TypeError, ValueError):
        return fallback


@lru_cache(maxsize=1)
def load_tariff_config() -> dict[str, Any]:
    with CONFIG_PATH.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _coverage_points(config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    cfg = config or load_tariff_config()
    coverage = cfg.get("coverage") or {}
    raw_points = coverage.get("points") or []
    points: list[dict[str, Any]] = []
    for raw in raw_points:
        if not isinstance(raw, dict):
            continue
        lat = _number(raw.get("lat"), math.nan)
        lng = _number(raw.get("lng"), math.nan)
        if not math.isfinite(lat) or not math.isfinite(lng):
            continue
        points.append({
            "code": str(raw.get("code") or ""),
            "label": str(raw.get("label") or raw.get("code") or "Punto de cobertura"),
            "lat": lat,
            "lng": lng,
        })
    return points


def _point_on_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> bool:
    cross = (py - ay) * (bx - ax) - (px - ax) * (by - ay)
    if abs(cross) > 1e-10:
        return False
    dot = (px - ax) * (bx - ax) + (py - ay) * (by - ay)
    if dot < 0:
        return False
    squared_len = (bx - ax) ** 2 + (by - ay) ** 2
    return dot <= squared_len + 1e-10


def point_in_coverage_polygon(lat: float | None, lng: float | None, config: dict[str, Any] | None = None) -> bool | None:
    if lat is None or lng is None:
        return None
    points = _coverage_points(config)
    if len(points) < 3:
        return None

    x = float(lng)
    y = float(lat)
    inside = False
    previous = points[-1]
    for current in points:
        xi = float(current["lng"])
        yi = float(current["lat"])
        xj = float(previous["lng"])
        yj = float(previous["lat"])

        if _point_on_segment(x, y, xi, yi, xj, yj):
            return True

        intersects = (yi > y) != (yj > y)
        if intersects:
            x_intersection = (xj - xi) * (y - yi) / (yj - yi) + xi
            if x < x_intersection:
                inside = not inside
        previous = current
    return inside


def detect_huancavelica_coverage(
    lat: float | None,
    lng: float | None,
    fulfillment_type: str = "delivery",
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    config = config or load_tariff_config()
    coverage = config.get("coverage") or {}
    coverage_label = str(coverage.get("label") or "Cobertura urbana ACME")
    point_count = len(_coverage_points(config))
    source = str(coverage.get("source") or "poligono operativo")

    if fulfillment_type == "pickup":
        return {
            "status": "pickup",
            "label": "Recojo en tienda",
            "detail": "No aplica cobertura de delivery.",
            "is_out_of_city": False,
        }

    inside = point_in_coverage_polygon(lat, lng, config)
    if inside is None:
        return {
            "status": "unknown",
            "label": "Cobertura por confirmar",
            "detail": "No se recibieron coordenadas suficientes para validar la cobertura urbana.",
            "is_out_of_city": False,
        }

    if inside:
        return {
            "status": "inside",
            "label": "Dentro de cobertura urbana",
            "detail": f"Destino dentro de {coverage_label}, definido por {point_count} puntos limite del KML.",
            "is_out_of_city": False,
        }

    return {
        "status": "outside",
        "label": "Fuera de cobertura urbana",
        "detail": f"Destino fuera de {coverage_label} ({source}); se cotiza con Zona D por kilometraje.",
        "is_out_of_city": True,
    }


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(a))


def _lima_hour() -> int:
    return datetime.now(LIMA).hour


def _with_morning_discount(fee: float, pricing: dict[str, Any]) -> float:
    """Rebaja de la mañana: antes de `until_hour` los precios menores a `below`
    bajan `amount`, sin pasar de `min`."""
    promo = pricing.get("morning_discount") or {}
    amount = _number(promo.get("amount"))
    if amount <= 0 or _lima_hour() >= _number(promo.get("until_hour")):
        return fee
    if fee >= _number(promo.get("below"), math.inf):
        return fee
    return min(fee, max(fee - amount, _number(promo.get("min"))))


def sector_fee_for_point(
    lat: float | None,
    lng: float | None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Precio por sector del dueño: el del punto de referencia mas cercano."""
    cfg = config or load_tariff_config()
    pricing = cfg.get("sector_pricing") or {}
    if not pricing.get("enabled") or lat is None or lng is None:
        return None
    best: dict[str, Any] | None = None
    best_km = math.inf
    for raw in pricing.get("points") or []:
        p_lat = _number(raw.get("lat"), math.nan)
        p_lng = _number(raw.get("lng"), math.nan)
        if not math.isfinite(p_lat) or not math.isfinite(p_lng):
            continue
        km = _haversine_km(float(lat), float(lng), p_lat, p_lng)
        if km < best_km:
            best_km = km
            best = raw
    if best is None:
        return None
    return {
        "fee": _with_morning_discount(
            _number(best.get("fee"), _number(pricing.get("center_fee"), 7.0)), pricing
        ),
        "sector": str(best.get("sector") or "Centro"),
        "distance_km": round(best_km, 3),
    }


def extract_zone_code(value: str | None) -> str | None:
    normalized = (value or "").strip().upper()
    if normalized in {"A", "B", "C", "D"}:
        return normalized
    match = re.search(r"\bZONA\s*([ABCD])\b", normalized)
    return match.group(1) if match else None


def round_money(amount: float, increment: float, mode: str) -> float:
    if increment <= 0:
        return round(amount, 2)
    scaled = amount / increment
    if mode == "up":
        rounded = math.ceil(scaled) * increment
    elif mode == "down":
        rounded = math.floor(scaled) * increment
    else:
        rounded = round(scaled) * increment
    return round(rounded + 1e-9, 2)


def _zone_from_config(config: dict[str, Any], code: str) -> dict[str, Any] | None:
    for zone in config.get("zones", []):
        if str(zone.get("code", "")).upper() == code:
            return dict(zone)
    return None


def _detect_zone_code(
    *,
    distance_km: float,
    requested_zone: str | None,
    is_out_of_city: bool,
    config: dict[str, Any],
) -> str:
    manual_code = extract_zone_code(requested_zone)
    if is_out_of_city or manual_code == "D":
        return "D"
    if manual_code in {"A", "B", "C"}:
        return manual_code

    for zone in config.get("zones", []):
        code = str(zone.get("code", "")).upper()
        if code == "D":
            continue
        max_distance = zone.get("max_distance_km")
        if max_distance is not None and distance_km <= _number(max_distance):
            return code
    return "D"


def calculate_courier_tariff(
    *,
    distance_km: float,
    zone: str | None = None,
    weight_kg: float = 1.0,
    service_type: str = "normal",
    is_difficult_zone: bool = False,
    is_out_of_city: bool = False,
    wait_or_second_visit: bool = False,
    fulfillment_type: str = "delivery",
    zone_overrides: dict[str, TariffZoneOverride] | None = None,
    destination_lat: float | None = None,
    destination_lng: float | None = None,
    origin_lat: float | None = None,
    origin_lng: float | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # config: la del JSON con lo que el dueño cambio desde el admin encima
    # (services_pricing.tariff_config). Sin ella, el JSON tal cual.
    config = config or load_tariff_config()
    if fulfillment_type == "pickup":
        return {
            "tarifa_base": 0.0,
            "recargos": [],
            "recargos_total": 0.0,
            "tarifa_final": 0.0,
            "zona_codigo": "PICKUP",
            "zona_aplicada": "Recojo en tienda",
            "zona_id": None,
            "detalle_calculo": "Recojo sin tarifa courier",
        }

    distance = max(0.0, _number(distance_km))
    weight = max(0.0, _number(weight_kg, 1.0))
    service = (service_type or "normal").strip().lower()
    overrides = zone_overrides or {}
    zone_code = _detect_zone_code(
        distance_km=distance,
        requested_zone=zone,
        is_out_of_city=is_out_of_city,
        config=config,
    )
    zone_config = _zone_from_config(config, zone_code) or {}
    override = overrides.get(zone_code)

    # Dentro de la ciudad manda el precio por sector del dueño, salvo que se
    # pida una zona a mano. Fuera de cobertura sigue la Zona D por kilometro.
    dest_sector = None
    if zone_code != "D" and not extract_zone_code(zone):
        dest_sector = sector_fee_for_point(destination_lat, destination_lng, config)

    if zone_code == "D":
        outside_cfg = config.get("outside_city", {})
        base_fee = _number(outside_cfg.get("base_fee"), _number(zone_config.get("base_fee"), 10.0))
        per_km = _number(outside_cfg.get("cost_per_km"), 2.0)
        tariff_base = base_fee + (distance * per_km)
    elif dest_sector:
        tariff_base = dest_sector["fee"]
    else:
        base_fee = override.base_fee if override and override.base_fee is not None else zone_config.get("base_fee")
        tariff_base = _number(base_fee, 0.0)

    zone_label = override.label if override else str(zone_config.get("label") or f"Zona {zone_code}")
    detail = str(zone_config.get("description") or zone_config.get("name") or zone_label)
    if dest_sector:
        zone_code = "S"
        zone_label = f"Sector {dest_sector['sector']}"
        detail = f"Precio por sector del dueño: {dest_sector['sector']} S/ {dest_sector['fee']:.2f}"
        origin_sector = None
        if point_in_coverage_polygon(origin_lat, origin_lng, config):
            origin_sector = sector_fee_for_point(origin_lat, origin_lng, config)
        if origin_sector and origin_sector["fee"] > tariff_base:
            tariff_base = origin_sector["fee"]
            zone_label = f"Sector {origin_sector['sector']} (local)"
            detail = (
                f"El local esta en {origin_sector['sector']} (S/ {origin_sector['fee']:.2f}), "
                f"mas que el destino {dest_sector['sector']} (S/ {dest_sector['fee']:.2f}); se cobra el mayor"
            )
    surcharges: list[dict[str, Any]] = []

    service_rate = _number((config.get("service_surcharges") or {}).get(service), 0.0)
    if service_rate > 0:
        surcharges.append({
            "code": "service_express" if service == "express" else f"service_{service}",
            "label": f"Servicio {service}",
            "amount": round(tariff_base * service_rate, 2),
        })

    weight_cfg = config.get("weight", {})
    included_kg = _number(weight_cfg.get("included_kg"), 2.0)
    if weight > included_kg:
        step = max(_number(weight_cfg.get("step_kg"), 1.0), 0.01)
        fee_per_step = _number(weight_cfg.get("fee_per_step"), 0.0)
        steps = math.ceil((weight - included_kg) / step)
        surcharges.append({
            "code": "heavy_package",
            "label": "Paquete pesado",
            "amount": round(steps * fee_per_step, 2),
        })

    if is_difficult_zone:
        surcharges.append({
            "code": "difficult_zone",
            "label": "Zona alta o dificil acceso",
            "amount": _number(config.get("difficult_zone_fee"), 3.0),
        })

    if wait_or_second_visit:
        surcharges.append({
            "code": "second_visit",
            "label": "Espera o segunda visita",
            "amount": _number(config.get("wait_or_second_visit_fee"), 3.0),
        })

    surcharges_total = round(sum(_number(item.get("amount")) for item in surcharges), 2)
    raw_total = tariff_base + surcharges_total
    final_total = round_money(
        raw_total,
        _number(config.get("rounding_increment"), 0.5),
        str(config.get("rounding_mode") or "nearest"),
    )

    return {
        "tarifa_base": round(tariff_base, 2),
        "recargos": surcharges,
        "recargos_total": surcharges_total,
        "tarifa_final": final_total,
        "zona_codigo": zone_code,
        "zona_aplicada": zone_label,
        "zona_id": override.zone_id if override and not dest_sector else None,
        "detalle_calculo": detail,
    }
