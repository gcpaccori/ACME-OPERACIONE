"""Interruptor para pausar las compras (el boton "Pagar") desde el admin.

Vive en public.system_settings, clave "pagos_pausados", con value_json:
    {"pausado": true, "mensaje": "Pagos pausados temporalmente..."}

Si la fila no existe, las compras quedan PAUSADAS (se pidio pausarlas hasta
nuevo aviso). Para reactivarlas basta guardar {"pausado": false} desde el
admin (Sistema > Pagos) o con:
    insert into public.system_settings (key, value_json)
    values ('pagos_pausados', '{"pausado": false}')
    on conflict (key) do update set value_json = excluded.value_json;
"""
from __future__ import annotations

import logging
import time
from typing import Any

import requests

from config import settings

logger = logging.getLogger(__name__)

CLAVE = "pagos_pausados"
# Solo la web (acmepedidos.com): oculta el boton Pagar alli, la app sigue normal.
# El servidor NO la hace cumplir, para que la app pueda comprar.
CLAVE_WEB = "compras_web_pausadas"
WEB_PAUSADA_SI_NO_HAY_FILA = True
MENSAJE_POR_DEFECTO = "Pagos pausados temporalmente. Vuelve a intentarlo más tarde."
PAUSADO_SI_NO_HAY_FILA = True
_CACHE_SEG = 20
_cache: dict[str, Any] = {"t": 0.0, "valor": None}


def _leer(clave: str = CLAVE) -> dict[str, Any] | None:
    if not settings.supabase_url or not settings.supabase_service_role_key:
        return None
    key = settings.supabase_service_role_key
    try:
        resp = requests.get(
            f"{settings.supabase_url.rstrip('/')}/rest/v1/system_settings",
            headers={"apikey": key, "Authorization": f"Bearer {key}", "Accept": "application/json"},
            params={"key": f"eq.{clave}", "select": "value_json", "limit": "1"},
            timeout=6,
        )
    except Exception as exc:
        logger.warning("pagos_pausa_fetch_failed error=%s", exc)
        return None
    if resp.status_code >= 400:
        logger.warning("pagos_pausa_unavailable status=%s body=%s", resp.status_code, resp.text[:200])
        return None
    filas = resp.json() or []
    if not filas:
        return None
    valor = filas[0].get("value_json")
    return valor if isinstance(valor, dict) else {"pausado": bool(valor)}


def estado() -> dict[str, Any]:
    """{"pausado": bool (web y app), "web_pausado": bool (solo web), "mensaje": str}"""
    ahora = time.monotonic()
    if _cache["valor"] is not None and ahora - _cache["t"] < _CACHE_SEG:
        return dict(_cache["valor"])
    fila = _leer(CLAVE)
    pausado = PAUSADO_SI_NO_HAY_FILA if fila is None else bool(fila.get("pausado"))
    mensaje = str((fila or {}).get("mensaje") or "").strip() or MENSAJE_POR_DEFECTO
    fila_web = _leer(CLAVE_WEB)
    web_pausado = WEB_PAUSADA_SI_NO_HAY_FILA if fila_web is None else bool(fila_web.get("pausado"))
    if web_pausado and not pausado:
        mensaje = str((fila_web or {}).get("mensaje") or "").strip() or MENSAJE_POR_DEFECTO
    valor = {"pausado": pausado, "web_pausado": pausado or web_pausado, "mensaje": mensaje}
    _cache.update(t=ahora, valor=valor)
    return dict(valor)


def exigir_pagos_activos() -> None:
    """Corta la compra con 503 si los pagos estan pausados."""
    from fastapi import HTTPException

    e = estado()
    if e["pausado"]:
        raise HTTPException(status_code=503, detail=e["mensaje"])
