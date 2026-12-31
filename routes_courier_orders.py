from __future__ import annotations

import logging

from fastapi import APIRouter, Header, HTTPException

from models import CourierCreateOrderRequest, CourierCreateOrderResponse
from services_courier_errands import ERRAND_BRANCH_ID
from services_facturas import FacturaError, facturas_disponibles, revisar_pedido_de_factura
from services_courier_orders import SupabaseOrderError, SupabaseOrderService
from services_yape_propio import YapePropioError, exigir_receptor_vivo
from services_supabase_auth import SupabaseAuthError, verify_supabase_user
from services_pagos_pausa import estado as estado_pagos, exigir_pagos_activos

router = APIRouter(prefix="/api/courier", tags=["courier-orders"])
logger = logging.getLogger(__name__)


@router.get("/checkout-status")
def checkout_status():
    """Publico: dice si el boton Pagar esta activo o pausado desde el admin."""
    return {**estado_pagos(), "facturas": facturas_disponibles()}


def _extract_bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return token.strip()


@router.post("/orders", response_model=CourierCreateOrderResponse)
def create_courier_order(
    payload: CourierCreateOrderRequest,
    authorization: str | None = Header(default=None),
):
    """
    Crear un pedido real a partir de una cotizacion validada.
    Valida que la cotizacion pertenezca al usuario, no haya expirado y su estado sea 'active'.
    """
    exigir_pagos_activos()
    token = _extract_bearer(authorization)
    if not token:
        raise HTTPException(status_code=401, detail="Se requiere Bearer token para crear pedidos.")

    try:
        customer_id = verify_supabase_user(token)
    except SupabaseAuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    try:
        factura = revisar_pedido_de_factura(payload.factura)
    except FacturaError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    supabase = SupabaseOrderService()

    try:
        # Validar que la cotizacion exista, no haya expirado y pertenezca al usuario
        quote = supabase.get_active_quote(payload.quote_id, customer_id, token)
        if not quote:
            raise HTTPException(
                status_code=422,
                detail="La cotizacion no existe, ha expirado o no pertenece al usuario.",
            )

        # Un recojo se crea por su ruta: esta aceptaria cualquier direccion
        # con el precio de los puntos cotizados.
        if (quote.get("pricing_breakdown") or {}).get("errand") or str(quote.get("branch_id")) == ERRAND_BRANCH_ID:
            raise HTTPException(status_code=422, detail="Esta cotizacion es de un recojo.")

        exigir_receptor_vivo(quote.get("payment_method"))

        # Construir datos de entrega
        addr_data: dict | None = None
        if payload.address:
            addr_data = {
                "line1": payload.address.line1,
                "line2": payload.address.line2,
                "reference": payload.address.reference,
                "district": payload.address.district,
                "city": payload.address.city,
                "region": payload.address.region,
                "country": payload.address.country,
                "lat": payload.address.lat,
                "lng": payload.address.lng,
            }

        delivery_data = {
            "fulfillment_type": payload.fulfillment_type,
            "special_instructions": payload.special_instructions,
            "recipient_name": payload.recipient_name,
            "recipient_phone": payload.recipient_phone,
            "address": addr_data,
            "factura": factura,
        }

        # Crear el pedido
        result = supabase.create_order_from_quote(
            quote=quote,
            delivery_data=delivery_data,
            customer_id=customer_id,
            bearer_token=token,
        )

        logger.info(
            "courier_order_created customer=%s order_id=%s order_code=%s total=%.2f",
            customer_id, result["order_id"], result["order_code"], result["total"],
        )

        return CourierCreateOrderResponse(
            order_id=result["order_id"],
            order_code=result["order_code"],
            total=result["total"],
            payment_status="pending",
        )

    except HTTPException:
        raise
    except YapePropioError as exc:
        logger.warning("courier_order_sin_receptor_yape customer=%s quote=%s", customer_id, payload.quote_id)
        raise HTTPException(status_code=exc.status_code, detail=exc.mensaje) from exc
    except SupabaseOrderError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("courier_order_unexpected_error: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error interno al crear el pedido: {exc}") from exc
