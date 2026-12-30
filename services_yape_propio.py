"""Cliente de la pasarela Yape propia (repo acme-yape).

acme-yape abre una sesion con un monto unico por pedido, detecta el yapeo con
el celular receptor y, cuando la sesion queda pagada, avisa a
/api/webhooks/yape-propio con un aviso firmado (HMAC-SHA256 de
"timestamp.cuerpo" con YAPE_PROPIO_WEBHOOK_SECRETO).
"""
from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any

import requests

from config import METODO_YAPE_DIRECTO, settings, yape_propio_configurado

# Un aviso firmado vale unos minutos, para que no se pueda reenviar despues.
MAX_DESFASE_SEGUNDOS = 300


class YapePropioError(Exception):
    def __init__(self, status_code: int, mensaje: str, codigo: str | None = None):
        super().__init__(mensaje)
        self.status_code = status_code
        self.mensaje = mensaje
        self.codigo = codigo


def abrir_sesion(referencia: str, cliente_id: str | None, monto_centimos: int,
                 nombre_pagador: str | None = None, nombre_cuenta: str | None = None) -> dict[str, Any]:
    """Abre (o reusa) la sesion de cobro del pedido en acme-yape."""
    try:
        resp = requests.post(
            f"{settings.yape_propio_url.rstrip('/')}/v1/sesiones",
            headers={"X-Api-Key": settings.yape_propio_api_key},
            json={"referencia": referencia, "cliente_id": cliente_id, "monto_centimos": monto_centimos,
                  "nombre_pagador": (nombre_pagador or "").strip() or None,
                  "nombre_cuenta": (nombre_cuenta or "").strip() or None},
            timeout=10,
        )
    except requests.RequestException as exc:
        raise YapePropioError(502, "El pago con Yape no esta disponible por ahora. Intenta en un momento.") from exc

    if resp.status_code < 300:
        return resp.json()

    try:
        detalle = resp.json().get("detail")
    except ValueError:
        detalle = None
    if isinstance(detalle, dict):
        raise YapePropioError(resp.status_code, str(detalle.get("mensaje") or "No se pudo abrir el pago con Yape."),
                              detalle.get("codigo"))
    raise YapePropioError(502 if resp.status_code >= 500 else resp.status_code,
                          str(detalle or "No se pudo abrir el pago con Yape."))


def _llamar(metodo: str, ruta: str, **kwargs) -> dict[str, Any]:
    try:
        resp = requests.request(metodo, f"{settings.yape_propio_url.rstrip('/')}{ruta}",
                                headers={"X-Api-Key": settings.yape_propio_api_key}, timeout=10, **kwargs)
    except requests.RequestException as exc:
        raise YapePropioError(502, "El pago con Yape no esta disponible por ahora. Intenta en un momento.") from exc
    if resp.status_code < 300:
        return resp.json()
    raise YapePropioError(502 if resp.status_code >= 500 else resp.status_code,
                          "No se pudo consultar el reclamo de tu pago con Yape.")


def exigir_receptor_vivo(metodo: str | None) -> None:
    """Antes de crear el pedido: con Yape directo, el celular que recibe los yapeos debe estar conectado.

    Si no, el pedido quedaria sin poder pagarse, porque ya no puede cambiar de medio de pago.
    """
    if metodo != METODO_YAPE_DIRECTO or not yape_propio_configurado():
        return
    mensaje = "Yape directo no esta disponible en este momento. Elige otra forma de pago."
    try:
        estado = _llamar("GET", "/v1/estado")
    except (YapePropioError, ValueError) as exc:
        raise YapePropioError(503, mensaje, "receptor_fuera_de_linea") from exc
    if not estado.get("receptor_vivo"):
        raise YapePropioError(503, mensaje, "receptor_fuera_de_linea")


def ver_sesion(sesion_id: str) -> dict[str, Any]:
    """Estado del cobro: si sigue abierto (tambien mientras espera al celular caido), pagado o con un yapeo por verificar."""
    try:
        return _llamar("GET", f"/v1/sesiones/{sesion_id}")
    except YapePropioError as exc:
        raise YapePropioError(exc.status_code, "No pudimos revisar tu pago con Yape. Intenta en un momento.") from exc


def cancelar_sesion(sesion_id: str) -> dict[str, Any]:
    """Libera el monto del cobro: un yapeo que llegue despues ya no paga este pedido."""
    try:
        return _llamar("POST", f"/v1/sesiones/{sesion_id}/cancelar")
    except YapePropioError as exc:
        raise YapePropioError(exc.status_code, "No pudimos cerrar tu pago con Yape. Intenta en un momento.") from exc


def estado_reclamo(referencia: str) -> dict[str, Any]:
    """Si el pedido puede reclamar un yapeo no reconocido, o como quedo su reclamo."""
    return _llamar("GET", "/v1/reclamos", params={"referencia": referencia})


def reclamar(referencia: str, codigo: str | None, monto_centimos: int, ip: str | None,
             nombre_titular: str | None = None) -> dict[str, Any]:
    """Un solo reclamo por pedido: monto de la constancia y su codigo, o el nombre del titular."""
    return _llamar("POST", "/v1/reclamos", json={"referencia": referencia, "codigo": codigo,
                                                  "nombre_titular": nombre_titular,
                                                  "monto_centimos": monto_centimos, "ip": ip})


def firma_valida(timestamp: str | None, firma: str | None, cuerpo: bytes, ahora: float | None = None) -> bool:
    secreto = settings.yape_propio_webhook_secreto
    if not secreto or not timestamp or not firma:
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs((ahora if ahora is not None else time.time()) - ts) > MAX_DESFASE_SEGUNDOS:
        return False
    esperado = hmac.new(secreto.encode(), timestamp.encode() + b"." + cuerpo, hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperado, firma.lower())


def conciliacion(desde: str, hasta: str) -> dict[str, Any]:
    """Yapeos, cobros y casos abiertos de un periodo, para el panel de admin."""
    try:
        resp = requests.get(f"{settings.yape_propio_url.rstrip('/')}/v1/admin/conciliacion",
                            headers={"X-Api-Key": settings.yape_propio_api_key},
                            params={"desde": desde, "hasta": hasta}, timeout=20)
    except requests.RequestException as exc:
        raise YapePropioError(502, "No se pudo conectar con el servidor de Yape.") from exc
    if resp.status_code < 300:
        return resp.json()
    try:
        detalle = resp.json().get("detail")
    except ValueError:
        detalle = None
    raise YapePropioError(422 if resp.status_code == 422 else 502,
                          str(detalle) if isinstance(detalle, str) else "El servidor de Yape no respondio bien.")
