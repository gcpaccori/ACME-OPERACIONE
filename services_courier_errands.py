"""Recojos (encargos): llevar algo de un punto a otro dentro de la cobertura.

No hay productos ni local del catalogo. Se cobra el servicio de envio (precio
por sector, el mayor entre origen y destino) con el recargo de recojos, y
encima los mismos conceptos que un pedido normal segun Cobros del admin.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from services_courier_quote import calculate_distance_km
from services_courier_tariffs import calculate_courier_tariff, point_in_coverage_polygon

# Comercio de servicio creado por sql/2026-10-10_recojos_comercio.sql (app cliente).
ERRAND_BRANCH_ID = "00000000-ac3e-4ec0-0000-000000000002"

# Debe coincidir con lib/shared/utils/pickup_pricing.dart de la app cliente.
PEAK_SURCHARGE = 0.60
OFF_PEAK_SURCHARGE = 0.50

# Dos marcas mas cerca que esto son el mismo sitio (margen del GPS).
MIN_SEPARATION_M = 30

_LIMA = timezone(timedelta(hours=-5))  # Peru no cambia de hora.


def is_peak(moment: datetime) -> bool:
    """Viernes a domingo de 13:00 a 15:00, y todos los dias de 19:00 a 21:00."""
    local = moment.astimezone(_LIMA)
    if 19 <= local.hour < 21:
        return True
    return local.weekday() in (4, 5, 6) and 13 <= local.hour < 15


def surcharge_rate(moment: datetime) -> float:
    return PEAK_SURCHARGE if is_peak(moment) else OFF_PEAK_SURCHARGE


def errand_fee(
    pickup: tuple[float, float],
    dropoff: tuple[float, float],
    *,
    distance_km: float,
    moment: datetime,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Precio del envio de un recojo.

    ValueError si un punto queda fuera o si recojo y entrega son el mismo.
    """
    if calculate_distance_km(*pickup, *dropoff) * 1000 < MIN_SEPARATION_M:
        raise ValueError("El punto de recojo y el de entrega no pueden ser el mismo.")
    for label, (lat, lng) in (("recojo", pickup), ("entrega", dropoff)):
        if point_in_coverage_polygon(lat, lng, config) is not True:
            raise ValueError(f"El punto de {label} esta fuera de la zona de cobertura.")

    tariff = calculate_courier_tariff(
        distance_km=distance_km,
        origin_lat=pickup[0],
        origin_lng=pickup[1],
        destination_lat=dropoff[0],
        destination_lng=dropoff[1],
        config=config,
    )
    base = float(tariff["tarifa_final"])
    rate = surcharge_rate(moment)
    return {
        "base_fee": round(base, 2),
        "surcharge_rate": rate,
        "fee": round(base * (1 + rate), 2),
        "peak": is_peak(moment),
        "zone_label": str(tariff.get("zona_aplicada") or ""),
    }


def normalize_phone(value: str) -> str:
    """Celular peruano de 9 digitos; acepta espacios y el prefijo +51."""
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 11 and digits.startswith("51"):
        digits = digits[2:]
    if not re.fullmatch(r"9\d{8}", digits):
        raise ValueError("Escribe un celular valido de 9 digitos.")
    return digits


def address_changed(quoted: str, sent: str | None) -> bool:
    """True si al crear el pedido llega una direccion distinta a la cotizada."""
    return sent is not None and sent.strip() != quoted.strip()


def errand_notes(data: dict[str, Any]) -> str:
    """Resumen que ven el repartidor y el panel en las notas del pedido."""
    def place(address: str, reference: str | None) -> str:
        return f"{address} ({reference})" if reference else address

    return "\n".join([
        "RECOJO",
        f"Recoger en: {place(data['pickup_address'], data.get('pickup_reference'))}",
        f"Entrega el paquete: {data['sender_name']} - {data['sender_phone']}",
        f"Que es: {data['item']}",
        f"Llevar a: {place(data['dropoff_address'], data.get('dropoff_reference'))}",
        f"Recibe: {data['recipient_name']} - {data['recipient_phone']}",
    ])
