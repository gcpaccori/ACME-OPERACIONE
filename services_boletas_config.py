"""Configuracion de las boletas que se maneja desde el admin.

Vive en public.boletas_config (fila "global"). Lo que no este guardado ahi
sale de las variables de entorno, asi un backend sin la tabla sigue igual.

Los secretos (certificado, clave SOL, clave del correo) NO van en la tabla:
quedan solo en las variables de entorno del servidor. El admin solo ve si
estan puestos o no.

BOLETAS_ACTIVAS (entorno) es el interruptor maestro del servidor: si esta en
false, ese servidor no emite aunque el admin las tenga prendidas. Sirve para
que los despliegues de prueba nunca emitan boletas reales.
"""
from __future__ import annotations

import base64
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

import requests

from config import settings

logger = logging.getLogger(__name__)

TABLA = "boletas_config"
FILA = "global"
_CACHE_SEG = 60
_cache: dict[str, Any] = {"t": 0.0, "valor": None}

MOMENTOS = ("entrega", "pago")


# campo -> valor por defecto (de las variables de entorno)
def _por_defecto() -> dict[str, Any]:
    return {
        "activas": bool(settings.boletas_activas),
        "ambiente": settings.sunat_ambiente if settings.sunat_ambiente in ("beta", "produccion") else "beta",
        "serie": settings.boleta_serie or "B001",
        # Facturas: el cliente puede pedirla con su RUC al comprar.
        "facturas_activas": False,
        "serie_factura": "F001",
        "desde": settings.boletas_desde.strip() or None,
        "momento": settings.boletas_momento if settings.boletas_momento in MOMENTOS else "entrega",
        "ruc": settings.sunat_ruc,
        "razon_social": settings.sunat_razon_social,
        "nombre_comercial": settings.sunat_nombre_comercial,
        "direccion": settings.sunat_direccion,
        "ubigeo": settings.sunat_ubigeo,
        "departamento": settings.sunat_departamento,
        "provincia": settings.sunat_provincia,
        "distrito": settings.sunat_distrito,
        "correo_remitente": settings.correo_remitente,
        "correo_responder_a": settings.correo_responder_a,
        "nota_correo": "Los productos del pedido tienen su propia boleta, emitida por el local.",
    }


CAMPOS = tuple(_por_defecto().keys())
# Se pueden dejar vacios desde el admin; los demas, vacios, toman lo del entorno.
OPCIONALES = ("desde", "correo_responder_a", "nota_correo")


class ConfigError(ValueError):
    pass


def _headers(prefer: str | None = None) -> dict[str, str]:
    key = settings.supabase_service_role_key or ""
    h = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json"}
    if prefer:
        h["Prefer"] = prefer
    return h


def _url() -> str:
    return f"{settings.supabase_url.rstrip('/')}/rest/v1/{TABLA}"


def _leer_fila() -> dict[str, Any] | None:
    if not settings.supabase_url or not settings.supabase_service_role_key:
        return None
    try:
        resp = requests.get(_url(), headers=_headers(), params={"id": f"eq.{FILA}", "limit": "1"}, timeout=8)
    except Exception as exc:  # sin red: se usa lo del entorno
        logger.warning("boletas_config_fetch_failed error=%s", exc)
        return None
    if resp.status_code >= 400:
        logger.warning("boletas_config_unavailable status=%s body=%s", resp.status_code, resp.text[:200])
        return None
    rows = resp.json() or []
    return rows[0] if rows else None


def cargar_config(forzar: bool = False) -> dict[str, Any]:
    """Config efectiva: lo guardado en el admin encima de lo del entorno."""
    ahora = time.monotonic()
    if not forzar and _cache["valor"] is not None and ahora - _cache["t"] < _CACHE_SEG:
        return dict(_cache["valor"])
    base = _por_defecto()
    fila = _leer_fila()
    guardada = bool(fila)
    if fila:
        for k in CAMPOS:
            v = fila.get(k)
            if k in OPCIONALES and k in fila:
                # Guardado vacio = vacio a proposito (sin nota, sin fecha de corte).
                base[k] = (v or None) if k == "desde" else (v or "")
            elif v is not None and v != "":
                base[k] = v
    base["_guardada"] = guardada
    base["_updated_at"] = (fila or {}).get("updated_at")
    base["_updated_by"] = (fila or {}).get("updated_by")
    _cache.update(t=ahora, valor=base)
    return dict(base)


def limpiar_cache() -> None:
    _cache.update(t=0.0, valor=None)


def validar(cambios: dict[str, Any]) -> dict[str, Any]:
    limpio: dict[str, Any] = {}
    for k, v in cambios.items():
        if k not in CAMPOS:
            continue
        if isinstance(v, str):
            v = v.strip()
        limpio[k] = v
    if "activas" in limpio:
        limpio["activas"] = bool(limpio["activas"])
    if "ambiente" in limpio and limpio["ambiente"] not in ("beta", "produccion"):
        raise ConfigError("El ambiente debe ser 'beta' (pruebas) o 'produccion'.")
    if "momento" in limpio and limpio["momento"] not in MOMENTOS:
        raise ConfigError("La boleta sale al entregar el pedido ('entrega') o al confirmarse el pago ('pago').")
    if "serie" in limpio:
        limpio["serie"] = str(limpio["serie"] or "").upper()
        if not re.fullmatch(r"B[A-Z0-9]{3}", limpio["serie"]):
            raise ConfigError("La serie de boletas es B y 3 letras o numeros, por ejemplo B001.")
    if "facturas_activas" in limpio:
        limpio["facturas_activas"] = bool(limpio["facturas_activas"])
    if "serie_factura" in limpio:
        limpio["serie_factura"] = str(limpio["serie_factura"] or "").upper()
        if not re.fullmatch(r"F[A-Z0-9]{3}", limpio["serie_factura"]):
            raise ConfigError("La serie de facturas es F y 3 letras o numeros, por ejemplo F001.")
    if "ruc" in limpio and not re.fullmatch(r"(10|15|17|20)\d{9}", str(limpio["ruc"] or "")):
        raise ConfigError("El RUC debe tener 11 digitos.")
    if "ubigeo" in limpio and limpio["ubigeo"] and not re.fullmatch(r"\d{6}", str(limpio["ubigeo"])):
        raise ConfigError("El ubigeo tiene 6 digitos.")
    if "desde" in limpio:
        if limpio["desde"]:
            try:
                datetime.fromisoformat(str(limpio["desde"]).replace("Z", "+00:00"))
            except ValueError as exc:
                raise ConfigError("La fecha 'desde' no es valida.") from exc
        else:
            limpio["desde"] = None
    for k in ("correo_remitente", "correo_responder_a"):
        if limpio.get(k) and "@" not in str(limpio[k]):
            raise ConfigError("El correo no es valido.")
    for k in ("razon_social", "nombre_comercial", "direccion"):
        if k in limpio and not limpio[k]:
            raise ConfigError("La razon social, el nombre comercial y la direccion no pueden quedar vacios.")
    return limpio


def guardar_config(cambios: dict[str, Any], user_id: str) -> dict[str, Any]:
    limpio = validar(cambios)
    fila = {"id": FILA, **limpio, "updated_by": user_id, "updated_at": datetime.now(timezone.utc).isoformat()}
    resp = requests.post(
        _url(), headers=_headers("resolution=merge-duplicates,return=representation"),
        params={"on_conflict": "id"}, json=fila, timeout=10,
    )
    if resp.status_code >= 400:
        if "boletas_config" in resp.text and ("does not exist" in resp.text or "PGRST205" in resp.text):
            raise ConfigError("Falta crear la tabla boletas_config: corre la migracion de boletas en Supabase.")
        if "facturas_activas" in resp.text or "serie_factura" in resp.text:
            raise ConfigError("Falta correr la migracion de facturas en Supabase.")
        raise ConfigError(f"No se pudo guardar: {resp.text[:300]}")
    limpiar_cache()
    return cargar_config(forzar=True)


def estado_secretos() -> dict[str, Any]:
    """Que secretos tiene puestos este servidor (sin mostrarlos)."""
    cert: dict[str, Any] = {"puesto": bool(settings.sunat_certificado_base64)}
    if settings.sunat_certificado_base64:
        try:
            from cryptography import x509
            from cryptography.hazmat.primitives.serialization import pkcs12

            _, c, _ = pkcs12.load_key_and_certificates(
                base64.b64decode(settings.sunat_certificado_base64),
                (settings.sunat_certificado_clave or "").encode() or None,
            )
            if c is not None:
                cn = c.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
                cert.update(
                    titular=cn[0].value if cn else "",
                    vence=c.not_valid_after_utc.date().isoformat(),
                )
        except Exception as exc:
            cert["error"] = f"No se pudo abrir el certificado: {str(exc)[:120]}"
    return {
        "interruptor_servidor": bool(settings.boletas_activas),
        "certificado": cert,
        "usuario_sol": bool(settings.sunat_usuario_sol and settings.sunat_clave_sol),
        "correo": bool(settings.smtp_host and settings.smtp_user and settings.smtp_password),
        "correo_servidor": settings.smtp_host or "",
    }
