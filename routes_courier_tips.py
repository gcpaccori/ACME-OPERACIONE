"""Propinas despues de la entrega: el cliente califica su pedido entregado y
puede dejarle propina al repartidor, por Yape directo, tarjeta o Yape por Culqi.

Ver services_courier_tips para las reglas de cobro y acreditacion.
"""
from __future__ import annotations

import logging
import time
import uuid

from fastapi import APIRouter, Header, HTTPException

import services_courier_tips as tips
import services_yape_propio
from config import METODO_YAPE_DIRECTO, culqi_configured, settings, yape_propio_aplica
from models import (
    CourierTipChargeRequest,
    CourierTipChargeResponse,
    CourierTipOrderRequest,
    CourierTipOrderResponse,
    CourierTipSyncRequest,
    CourierTipSyncResponse,
)
from routes_courier_payments import (
    CULQI_MAX_ORDER_AMOUNT,
    bearer_token,
    culqi_service,
    customer_identity,
    orden_culqi_reutilizable,
    require_order_owner,
)
from services_courier_payments import SupabaseCourierError, SupabaseCourierPayments
from services_courier_quote import calculate_payment_processing_fee
from services_pagos_pausa import exigir_pagos_activos
from services_yape_propio import YapePropioError

router = APIRouter(prefix="/api/courier/payments/tip", tags=["courier-tips"])
logger = logging.getLogger(__name__)


def _pedido_del_cliente(supabase: SupabaseCourierPayments, order_id: str, token: str | None) -> dict:
    if not token:
        raise HTTPException(status_code=401, detail="Inicia sesion para dejar propina.")
    try:
        uuid.UUID(order_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Pedido no encontrado.") from exc
    try:
        order = supabase.get_order(order_id, token)
    except SupabaseCourierError as exc:
        raise HTTPException(status_code=404, detail="Pedido no encontrado.") from exc
    require_order_owner(token, order)
    return order


def _comision(monto: float, metodo: str) -> float:
    if metodo == METODO_YAPE_DIRECTO:
        return float(calculate_payment_processing_fee(monto, METODO_YAPE_DIRECTO)["fee"])
    return float(calculate_payment_processing_fee(monto, metodo, provider="culqi")["fee"])


def _validar_monto(monto_centimos: int, metodo: str) -> None:
    minimo = tips.PROPINA_MIN_YAPE_DIRECTO_CENTIMOS if metodo == METODO_YAPE_DIRECTO else tips.PROPINA_MIN_CULQI_CENTIMOS
    if monto_centimos < minimo:
        medio = "Yape directo" if metodo == METODO_YAPE_DIRECTO else "tarjeta o Yape"
        raise HTTPException(status_code=400, detail=f"La propina minima con {medio} es S/ {minimo / 100:.2f}.")
    if monto_centimos > tips.PROPINA_MAX_CENTIMOS:
        raise HTTPException(status_code=400, detail=f"La propina maxima es S/ {tips.PROPINA_MAX_CENTIMOS / 100:.2f}.")


@router.post("/order", response_model=CourierTipOrderResponse)
def abrir_propina(payload: CourierTipOrderRequest, authorization: str | None = Header(default=None)):
    """
    Abre (o reusa) el cobro de la propina de un pedido entregado. Con tarjeta o
    Yape devuelve una orden Culqi para el Checkout (la tarjeta se cobra luego
    con /tip/charge); con Yape directo, la sesion de acme-yape con el monto
    exacto a yapear.
    """
    exigir_pagos_activos()
    started_at = time.perf_counter()
    token = bearer_token(authorization)
    supabase = SupabaseCourierPayments()
    order = _pedido_del_cliente(supabase, payload.order_id, token)
    order_id = str(order["id"])
    # El boton unico de Culqi se cobra como tarjeta: las propinas ya van por Culqi.
    metodo = "card" if payload.payment_method == "culqi" else payload.payment_method

    if order.get("status") != "delivered":
        raise HTTPException(status_code=409, detail="Solo puedes dejar propina cuando tu pedido ya fue entregado.")
    if order.get("is_settled"):
        raise HTTPException(status_code=409, detail="Este pedido ya se cerro; ya no se puede dejar propina.")

    monto = round(float(payload.monto), 2)
    monto_centimos = tips.centimos(monto)
    _validar_monto(monto_centimos, metodo)

    try:
        viva = tips.sincronizar(supabase, supabase.get_live_tip(order_id))
        if viva and viva.get("status") == "pagada":
            raise HTTPException(status_code=409, detail="Ya dejaste propina en este pedido. ¡Gracias!")
        if float(order.get("tip_amount") or 0) > 0:
            raise HTTPException(status_code=409, detail="Este pedido ya tiene propina.")

        comision = round(_comision(monto, metodo), 2)
        total = monto_centimos + tips.centimos(comision)

        if metodo == METODO_YAPE_DIRECTO:
            if not yape_propio_aplica(metodo, total):
                raise HTTPException(status_code=503, detail="Yape directo no esta disponible ahora. Elige otro medio de pago.")
            provider = "yape_propio"
        else:
            if not culqi_configured():
                raise HTTPException(status_code=503, detail="El pago con tarjeta o Yape no esta disponible ahora.")
            if total > CULQI_MAX_ORDER_AMOUNT:
                raise HTTPException(status_code=400, detail="El monto excede el limite permitido por Culqi.")
            provider = "culqi"

        tip = None
        if viva and viva.get("status") == "pendiente":
            misma = (
                tips.centimos(viva.get("amount")) == monto_centimos
                and tips.centimos(viva.get("fee_amount")) == tips.centimos(comision)
                and viva.get("payment_method") == metodo
            )
            if misma:
                tip = viva
            elif not tips.anular(supabase, viva, f"El cliente cambio a S/ {monto:.2f} con {metodo}"):
                # Se pago mientras tanto.
                if (supabase.get_tip(str(viva["id"])) or {}).get("status") == "pagada":
                    raise HTTPException(status_code=409, detail="Ya dejaste propina en este pedido. ¡Gracias!")
                raise HTTPException(status_code=409, detail="Tu propina anterior cambio de estado. Intenta de nuevo.")
        if tip is None:
            tip = supabase.insert_tip(
                {
                    "order_id": order_id,
                    "customer_id": order.get("customer_id"),
                    "driver_id": order.get("current_driver_id"),
                    "amount": monto,
                    "fee_amount": comision,
                    "payment_method": metodo,
                    "provider": provider,
                }
            )
        tip_id = str(tip["id"])

        if provider == "yape_propio":
            respuesta = _abrir_yape(supabase, order, tip, total, payload.nombre_pagador_yape, token)
        else:
            respuesta = _abrir_culqi(supabase, order, tip, total, payload, token)
        logger.info(
            "propina_abierta tip=%s pedido=%s metodo=%s propina=%s comision=%s elapsed_ms=%s",
            tip_id, order_id, metodo, monto, comision, int((time.perf_counter() - started_at) * 1000),
        )
        return respuesta
    except HTTPException:
        raise
    except SupabaseCourierError as exc:
        detalle = str(exc)
        if "order_tips_una_por_pedido" in detalle or "duplicate key" in detalle:
            raise HTTPException(status_code=409, detail="Ya hay una propina en curso para este pedido. Intenta de nuevo.") from exc
        raise HTTPException(status_code=500, detail=detalle) from exc


def _abrir_yape(supabase, order: dict, tip: dict, total: int, nombre_pagador: str | None, token: str) -> CourierTipOrderResponse:
    tip_id = str(tip["id"])
    nombre_cuenta = None
    try:
        nombre_cuenta = (supabase.get_profile(order.get("customer_id"), token) or {}).get("full_name")
    except SupabaseCourierError:
        pass
    try:
        sesion = services_yape_propio.abrir_sesion(
            tip_id, str(order.get("customer_id") or "") or None, total,
            nombre_pagador=nombre_pagador, nombre_cuenta=nombre_cuenta,
        )
    except YapePropioError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.mensaje) from exc
    if tip.get("external_reference") != sesion["sesion_id"]:
        supabase.update_tip(tip_id, {"external_reference": sesion["sesion_id"]}, only_status=("pendiente",))
    return CourierTipOrderResponse(
        tip_id=tip_id,
        courier_order_id=str(order["id"]),
        order_id=sesion["sesion_id"],
        provider="yape_propio",
        propina=float(tip["amount"]),
        comision=float(tip.get("fee_amount") or 0),
        monto_centimos=int(sesion.get("monto_centimos") or total),
        mensaje="Yapea el monto exacto antes de que termine el tiempo.",
        yape_propio={**sesion, "api_url": settings.yape_propio_url.rstrip("/")},
    )


def _abrir_culqi(supabase, order: dict, tip: dict, total: int, payload: CourierTipOrderRequest, token: str) -> CourierTipOrderResponse:
    tip_id = str(tip["id"])
    referencia_previa = str(tip.get("external_reference") or "").strip()
    culqi_order_id = None
    if referencia_previa.startswith("ord_") and orden_culqi_reutilizable(culqi_service.obtener_orden(referencia_previa), total):
        culqi_order_id = referencia_previa
    if not culqi_order_id:
        perfil = None
        if not (payload.email_cliente and payload.nombre_cliente):
            perfil = supabase.get_profile(order.get("customer_id"), token)
        email, nombre, telefono = customer_identity(payload.email_cliente, payload.nombre_cliente, perfil)
        result = culqi_service.crear_orden_checkout(
            pedido_id=tips.referencia_culqi(tip_id),
            monto=total,
            email=email,
            nombre=nombre,
            telefono=payload.telefono_cliente or telefono,
            descripcion=f"Propina pedido ACME #{order.get('order_code') or order['id']}",
        )
        if not result.get("exito"):
            status_code = 400 if result.get("error_tipo") in ("validation", "parameter_error") else 502
            raise HTTPException(status_code=status_code, detail=result.get("mensaje", "No se pudo abrir el pago de la propina."))
        culqi_order_id = result["order_id"]
        supabase.update_tip(tip_id, {"external_reference": culqi_order_id}, only_status=("pendiente",))
    return CourierTipOrderResponse(
        tip_id=tip_id,
        courier_order_id=str(order["id"]),
        order_id=culqi_order_id,
        provider="culqi",
        propina=float(tip["amount"]),
        comision=float(tip.get("fee_amount") or 0),
        monto_centimos=total,
        mensaje="Orden de propina lista",
    )


@router.post("/charge", response_model=CourierTipChargeResponse)
def cobrar_propina(payload: CourierTipChargeRequest, authorization: str | None = Header(default=None)):
    """
    Cobra con tarjeta la propina abierta con /tip/order. Como el cobro de
    pedidos, no se corta por la pausa de pagos: el cliente ya empezo a pagar.
    Si la tarjeta se rechaza la propina sigue pendiente para intentar otra.
    """
    token = bearer_token(authorization)
    supabase = SupabaseCourierPayments()
    order = _pedido_del_cliente(supabase, payload.order_id, token)
    order_id = str(order["id"])
    try:
        tip = supabase.get_tip(payload.tip_id) if _es_uuid(payload.tip_id) else None
        if not tip or str(tip.get("order_id")) != order_id:
            raise HTTPException(status_code=404, detail="Propina no encontrada.")
        if tip.get("status") == "pagada":
            tips.acreditar(supabase, tip)
            return CourierTipChargeResponse(
                exito=True, tip_id=str(tip["id"]), courier_order_id=order_id, status="pagada",
                transaccion_id=tip.get("provider_transaction_id"), mensaje="Propina ya pagada. ¡Gracias!",
            )
        if tip.get("status") != "pendiente" or tip.get("provider") != "culqi":
            raise HTTPException(status_code=409, detail="Esta propina ya no se puede pagar. Vuelve a elegir el monto.")

        perfil = None
        if not (payload.email_cliente and payload.nombre_cliente):
            perfil = supabase.get_profile(order.get("customer_id"), token)
        email, nombre, _telefono = customer_identity(payload.email_cliente, payload.nombre_cliente, perfil)
        total = tips.total_centimos(tip)
        result = culqi_service.procesar_pago(
            token=payload.token,
            monto=total,
            email=email,
            descripcion=f"Propina ACME #{order.get('order_code') or order_id} - {nombre}",
            referencia=tips.referencia_culqi(str(tip["id"])),
        )
        transaccion_id = result.get("transaccion_id")
        if not result.get("exito"):
            logger.info("propina_tarjeta_rechazada tip=%s pedido=%s", tip["id"], order_id)
            return CourierTipChargeResponse(
                exito=False, tip_id=str(tip["id"]), courier_order_id=order_id, status="pendiente",
                transaccion_id=transaccion_id, mensaje=result.get("mensaje") or "No se pudo cobrar la propina.",
            )
        estado = tips.confirmar(supabase, tip, pagado_centimos=total, provider_transaction_id=transaccion_id,
                                origen="tip.charge")
        if estado != "pagada":
            # Se cobro, pero no se pudo guardar o acreditar: queda en el log y
            # /tip/sync lo reintenta.
            logger.error("propina_cobrada_sin_acreditar tip=%s pedido=%s cargo=%s", tip["id"], order_id, transaccion_id)
        return CourierTipChargeResponse(
            exito=True, tip_id=str(tip["id"]), courier_order_id=order_id, status="pagada",
            transaccion_id=transaccion_id, mensaje="¡Gracias! Tu propina llegara completa al repartidor.",
        )
    except HTTPException:
        raise
    except SupabaseCourierError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/sync", response_model=CourierTipSyncResponse)
def sincronizar_propina(payload: CourierTipSyncRequest, authorization: str | None = Header(default=None)):
    """
    Respaldo de los webhooks: consulta en Culqi o acme-yape si la propina
    pendiente ya se pago y la aplica, y si ya estaba pagada pero no se sumo al
    pedido, reintenta sumarla. La app lo llama mientras espera el pago.
    """
    token = bearer_token(authorization)
    supabase = SupabaseCourierPayments()
    order = _pedido_del_cliente(supabase, payload.order_id, token)
    order_id = str(order["id"])
    try:
        tip = tips.sincronizar(supabase, supabase.get_live_tip(order_id))
        estado_pedido = supabase.get_order_tip_state(order_id) or {}
    except SupabaseCourierError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return CourierTipSyncResponse(
        courier_order_id=order_id,
        tip_id=str(tip["id"]) if tip else None,
        status=tip.get("status") if tip else None,
        propina=float(tip.get("amount") or 0) if tip else None,
        tip_amount=float(estado_pedido.get("tip_amount") or 0),
    )


def _es_uuid(valor: str) -> bool:
    try:
        uuid.UUID(valor)
    except ValueError:
        return False
    return True
