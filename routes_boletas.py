"""Boletas electronicas de ACME: reintento diario (cron) y acciones del admin."""
from __future__ import annotations

import hmac
import re
import logging
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Response
from pydantic import BaseModel, Field

from config import settings
from routes_admin_pricing import _verificar_admin
from services_boletas import (
    BoletaError, archivo_de_pedido, boleta_de_prueba, boletas_configuradas, emite_en_otro_servidor, emitir_boleta,
    emitir_boleta_si_corresponde, emitir_pendientes, listar_boletas, pedir_al_servidor_de_boletas, pedir_factura,
    reenviar_correo, ya_tiene_boleta,
)
from services_boletas_config import CAMPOS, ConfigError, cargar_config, estado_secretos, guardar_config

router = APIRouter(tags=["boletas"])
logger = logging.getLogger(__name__)


@router.get("/api/boletas/cron")
def cron_boletas(authorization: Optional[str] = Header(default=None)):
    """Vercel Cron (una vez al dia): reintenta las boletas que fallaron y las que faltan."""
    esperado = f"Bearer {settings.cron_secret}"
    if not settings.cron_secret or not hmac.compare_digest(authorization or "", esperado):
        raise HTTPException(status_code=401, detail="No autorizado.")
    resultado = emitir_pendientes()
    logger.info("boletas_cron %s", resultado)
    return resultado


def _verificar_secreto(authorization: Optional[str]) -> None:
    esperado = f"Bearer {settings.cron_secret}"
    if not settings.cron_secret or not hmac.compare_digest(authorization or "", esperado):
        raise HTTPException(status_code=401, detail="No autorizado.")


def _resumen(fila: dict) -> dict:
    return {k: fila.get(k) for k in ("serie", "numero", "status", "total", "sunat_code", "sunat_description", "error",
                                      "customer_email", "email_sent_at", "email_error")}


@router.post("/api/boletas/emitir/{order_id}")
def emitir_desde_otro_servidor(order_id: str, forzar: bool = False, authorization: Optional[str] = Header(default=None)):
    """Lo llama el backend de pagos que no tiene el certificado. `forzar` (solo desde el
    admin de ese backend) la emite sin esperar la entrega."""
    _verificar_secreto(authorization)
    if not boletas_configuradas():
        raise HTTPException(status_code=409, detail="Las boletas estan apagadas o falta el certificado en el servidor de boletas.")
    try:
        fila = emitir_boleta(order_id, sin_esperar_entrega=forzar)
    except BoletaError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not fila:
        return {"status": "no_corresponde"}
    return _resumen(fila)


_ID_PEDIDO = re.compile(r"[0-9a-fA-F-]{8,64}")


@router.post("/api/boletas/pedido-entregado/{order_id}")
def pedido_entregado_aviso(order_id: str):
    """Aviso de la base de datos (trigger) cuando un pedido pasa a entregado.

    No lleva secreto: solo emite la primera vez y el servidor vuelve a revisar
    todo (pagado, entregado, cobros de ACME). Los reintentos quedan para el
    cron diario y el admin, asi nadie puede gastar los intentos desde afuera."""
    if not _ID_PEDIDO.fullmatch(order_id):
        raise HTTPException(status_code=400, detail="Pedido no valido.")
    if not boletas_configuradas() and not emite_en_otro_servidor():
        return {"status": "apagado"}
    if ya_tiene_boleta(order_id):
        return {"status": "ya_tiene"}
    emitir_boleta_si_corresponde(order_id)
    return {"status": "ok"}


@router.post("/api/boletas/emitir-pendientes")
def emitir_pendientes_desde_otro_servidor(authorization: Optional[str] = Header(default=None)):
    _verificar_secreto(authorization)
    return emitir_pendientes()


@router.api_route("/api/boletas/prueba", methods=["GET", "POST"])
def boleta_prueba(para: str, secreto: str = "", authorization: Optional[str] = Header(default=None)):
    """Boleta de ejemplo en el ambiente de pruebas de SUNAT, enviada a `para`. Con CRON_SECRET
    (en Authorization o en ?secreto=). Solo funciona con SUNAT_AMBIENTE=beta."""
    esperado = f"Bearer {settings.cron_secret}"
    dado = authorization or (f"Bearer {secreto}" if secreto else "")
    if not settings.cron_secret or not hmac.compare_digest(dado, esperado):
        raise HTTPException(status_code=401, detail="No autorizado.")
    try:
        return boleta_de_prueba(para.strip())
    except BoletaError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/admin/boletas/emitir-pendientes")
def admin_emitir_pendientes(authorization: Optional[str] = Header(default=None)):
    _verificar_admin(authorization)
    if emite_en_otro_servidor():
        try:
            return pedir_al_servidor_de_boletas("/api/boletas/emitir-pendientes", timeout=55)
        except BoletaError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    return emitir_pendientes()


class PedirFactura(BaseModel):
    pedido: str = Field(..., max_length=64)
    ruc: str = Field(..., max_length=20)
    razon_social: str = Field(..., max_length=200)
    direccion: Optional[str] = Field(default=None, max_length=200)


@router.post("/api/admin/boletas/factura")
def admin_pedir_factura(body: PedirFactura, authorization: Optional[str] = Header(default=None)):
    """Factura para un pedido sin comprobante. Si ya se entrego sale ahora; si no, al entregarlo."""
    _verificar_admin(authorization)
    try:
        r = pedir_factura(body.pedido, body.ruc, body.razon_social, body.direccion)
    except BoletaError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not r["lista"]:
        return {"order_id": r["order_id"], "status": "programada"}
    return {"order_id": r["order_id"], **admin_emitir_boleta(r["order_id"], authorization)}


@router.post("/api/admin/boletas/{order_id}/emitir")
def admin_emitir_boleta(order_id: str, authorization: Optional[str] = Header(default=None)):
    _verificar_admin(authorization)
    if emite_en_otro_servidor():
        try:
            return pedir_al_servidor_de_boletas(f"/api/boletas/emitir/{order_id}?forzar=true")
        except BoletaError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not boletas_configuradas():
        raise HTTPException(status_code=409, detail="Las boletas estan apagadas: faltan BOLETAS_ACTIVAS o los datos de SUNAT (RUC, razon social, certificado, usuario SOL).")
    try:
        fila = emitir_boleta(order_id, sin_esperar_entrega=True)
    except BoletaError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not fila:
        raise HTTPException(status_code=400, detail="Este pedido no lleva boleta de ACME (no esta pagado o no tiene cobros de ACME).")
    return {k: fila.get(k) for k in ("serie", "numero", "status", "total", "sunat_code", "sunat_description", "error", "customer_email", "email_sent_at", "email_error")}


# ---------------------------------------------------------------------------
# Seccion "Boletas" del admin
# ---------------------------------------------------------------------------

class GuardarConfigBoletas(BaseModel):
    config: dict


class Reenviar(BaseModel):
    para: Optional[str] = Field(default=None, max_length=200)


class Prueba(BaseModel):
    para: str = Field(..., max_length=200)


def _config_publica() -> dict:
    c = cargar_config(forzar=True)
    return {
        "config": {k: c.get(k) for k in CAMPOS},
        "guardada": c.get("_guardada", False),
        "updated_at": c.get("_updated_at"),
        "updated_by": c.get("_updated_by"),
        "secretos": {**estado_secretos(), "remoto": settings.boletas_remoto_url if emite_en_otro_servidor() else ""},
        "funcionando": boletas_configuradas()
        or bool(emite_en_otro_servidor() and settings.boletas_activas and c.get("activas")),
    }


@router.get("/api/admin/boletas/config")
def admin_config_boletas(authorization: Optional[str] = Header(default=None)):
    _verificar_admin(authorization)
    return _config_publica()


@router.put("/api/admin/boletas/config")
def admin_guardar_config_boletas(body: GuardarConfigBoletas, authorization: Optional[str] = Header(default=None)):
    user_id = _verificar_admin(authorization)
    try:
        guardar_config(body.config, user_id)
    except ConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("boletas_config_guardada por=%s campos=%s", user_id, sorted(body.config.keys()))
    return _config_publica()


@router.get("/api/admin/boletas")
def admin_listar_boletas(
    estado: Optional[str] = None, buscar: Optional[str] = None, limite: int = 50, offset: int = 0,
    authorization: Optional[str] = Header(default=None),
):
    _verificar_admin(authorization)
    if estado and estado not in ("emitida", "pendiente", "error", "rechazada", "anulada"):
        raise HTTPException(status_code=400, detail="Estado no valido.")
    try:
        return listar_boletas(estado, buscar, limite, offset)
    except BoletaError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/api/admin/boletas/prueba")
def admin_boleta_prueba(body: Prueba, authorization: Optional[str] = Header(default=None)):
    _verificar_admin(authorization)
    try:
        return boleta_de_prueba(body.para.strip())
    except BoletaError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/admin/boletas/{order_id}/reenviar")
def admin_reenviar_boleta(order_id: str, body: Reenviar, authorization: Optional[str] = Header(default=None)):
    _verificar_admin(authorization)
    try:
        return reenviar_correo(order_id, body.para)
    except BoletaError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/admin/boletas/{order_id}/archivo/{tipo}")
def admin_archivo_boleta(order_id: str, tipo: str, authorization: Optional[str] = Header(default=None)):
    _verificar_admin(authorization)
    if tipo not in ("pdf", "xml", "cdr"):
        raise HTTPException(status_code=400, detail="Tipo no valido: pdf, xml o cdr.")
    try:
        nombre, contenido, mime = archivo_de_pedido(order_id, tipo)
    except BoletaError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(content=contenido, media_type=mime, headers={"Content-Disposition": f'attachment; filename="{nombre}"'})
