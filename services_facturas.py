"""Datos para la factura de un pedido (RUC y razon social del comprador).

Viven en public.pedido_facturacion, una fila por pedido (en uno de varios
locales, el principal). Si el pedido tiene fila, services_boletas emite
factura (serie F...) en vez de boleta; todo lo demas es el mismo camino.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any

import requests

from config import settings

logger = logging.getLogger(__name__)

TABLA = "pedido_facturacion"


class FacturaError(ValueError):
    pass


def ruc_valido(ruc: str) -> bool:
    """11 digitos, prefijo conocido y digito verificador (modulo 11)."""
    if not re.fullmatch(r"(10|15|16|17|20)[0-9]{9}", ruc):
        return False
    suma = sum(int(d) * p for d, p in zip(ruc, (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)))
    return (11 - suma % 11) % 10 == int(ruc[10])


def validar_datos(ruc: Any, razon_social: Any, direccion: Any = None) -> dict[str, str | None]:
    ruc = re.sub(r"\s", "", str(ruc or ""))
    razon = " ".join(str(razon_social or "").split())
    direccion = " ".join(str(direccion or "").split())
    if not ruc_valido(ruc):
        raise FacturaError("El RUC no es valido. Revisa los 11 digitos.")
    if len(razon) < 3:
        raise FacturaError("Escribe la razon social como figura en SUNAT.")
    return {"ruc": ruc, "razon_social": razon[:200], "direccion": direccion[:200] or None}


def revisar_pedido_de_factura(factura: Any) -> dict[str, str | None] | None:
    """Datos validados de la factura que pide el comprador, antes de crear el pedido."""
    if factura is None:
        return None
    if not facturas_disponibles():
        raise FacturaError("Por ahora no estamos emitiendo facturas. Quita el RUC para continuar con boleta.")
    return validar_datos(factura.ruc, factura.razon_social, factura.direccion)


def _headers(prefer: str | None = None) -> dict[str, str]:
    key = settings.supabase_service_role_key or ""
    h = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json"}
    if prefer:
        h["Prefer"] = prefer
    return h


def _url() -> str:
    return f"{settings.supabase_url.rstrip('/')}/rest/v1/{TABLA}"


def _falta_tabla(resp: requests.Response) -> bool:
    return resp.status_code >= 400 and ("PGRST205" in resp.text or "42P01" in resp.text)


def guardar_datos(order_id: str, datos: dict[str, str | None]) -> None:
    resp = requests.post(
        _url(), headers=_headers("resolution=merge-duplicates,return=minimal"), params={"on_conflict": "order_id"},
        json={"order_id": order_id, **datos, "updated_at": datetime.now(timezone.utc).isoformat()}, timeout=10,
    )
    if _falta_tabla(resp):
        raise FacturaError("Falta correr la migracion de facturas en Supabase.")
    if resp.status_code >= 400:
        logger.error("factura: no se guardaron los datos de %s: %s", order_id, resp.text[:300])
        raise FacturaError("No se pudieron guardar los datos de la factura. Intenta de nuevo.")


def datos_de_pedido(order_id: str) -> dict[str, Any] | None:
    """None si el pedido no pidio factura. Si la consulta falla lanza error: es
    mejor reintentar mas tarde que sacarle boleta a quien pidio factura."""
    resp = requests.get(_url(), headers=_headers(), params={
        "select": "ruc,razon_social,direccion", "order_id": f"eq.{order_id}", "limit": "1"}, timeout=10)
    if _falta_tabla(resp):
        return None  # base sin la migracion: solo hay boletas
    if resp.status_code >= 400:
        raise FacturaError(f"No se pudo leer si el pedido lleva factura: {resp.text[:200]}")
    filas = resp.json() or []
    return filas[0] if filas else None


def facturas_disponibles() -> bool:
    """El admin las prendio y hay un servidor que las puede emitir."""
    from services_boletas import boletas_configuradas, emite_en_otro_servidor
    from services_boletas_config import cargar_config

    if not settings.boletas_activas:
        return False
    c = cargar_config()
    return bool(c.get("facturas_activas") and c.get("activas") and (boletas_configuradas() or emite_en_otro_servidor()))
