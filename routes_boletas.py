"""Boletas electronicas de ACME: reintento diario (cron) y acciones del admin."""
from __future__ import annotations

import hmac
import logging
from typing import Optional

from fastapi import APIRouter, Header, HTTPException

from config import settings
from routes_admin_pricing import _verificar_admin
from services_boletas import BoletaError, boleta_de_prueba, boletas_configuradas, emitir_boleta, emitir_pendientes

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
    return emitir_pendientes()


@router.post("/api/admin/boletas/{order_id}/emitir")
def admin_emitir_boleta(order_id: str, authorization: Optional[str] = Header(default=None)):
    _verificar_admin(authorization)
    if not boletas_configuradas():
        raise HTTPException(status_code=409, detail="Las boletas estan apagadas: faltan BOLETAS_ACTIVAS o los datos de SUNAT (RUC, razon social, certificado, usuario SOL).")
    try:
        fila = emitir_boleta(order_id)
    except BoletaError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not fila:
        raise HTTPException(status_code=400, detail="Este pedido no lleva boleta de ACME (no esta pagado o no tiene cobros de ACME).")
    return {k: fila.get(k) for k in ("serie", "numero", "status", "total", "sunat_code", "sunat_description", "error", "customer_email", "email_sent_at", "email_error")}
