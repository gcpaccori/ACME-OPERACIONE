"""Recojos (encargos): cotizar y crear el pedido. El pago usa /payments."""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Header, HTTPException

from models import (
    CourierCreateOrderResponse,
    CourierErrandOrderRequest,
    CourierErrandQuoteRequest,
    CourierErrandQuoteResponse,
)
from services_courier_errands import (
    ERRAND_BRANCH_ID,
    address_changed,
    errand_fee,
    errand_notes,
    normalize_phone,
)
from services_facturas import revisar_pedido_de_factura
from services_courier_orders import SupabaseOrderError, SupabaseOrderService
from services_courier_quote import SupabaseQuoteError, SupabaseQuoteService, calculate_road_distance_km
from services_pagos_pausa import exigir_pagos_activos
from services_pricing import (
    compute_order_pricing,
    load_pricing_config_with_version,
    pricing_breakdown,
    tariff_config,
)
from services_yape_propio import YapePropioError, exigir_receptor_vivo
from services_supabase_auth import SupabaseAuthError, verify_supabase_user

router = APIRouter(prefix="/api/courier/errands", tags=["courier-errands"])
logger = logging.getLogger(__name__)


def _user(authorization: str | None) -> tuple[str, str]:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="Inicia sesion para pedir un recojo.")
    try:
        return verify_supabase_user(token.strip()), token.strip()
    except SupabaseAuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


@router.post("/quote", response_model=CourierErrandQuoteResponse)
def quote_errand(payload: CourierErrandQuoteRequest, authorization: str | None = Header(default=None)):
    customer_id, token = _user(authorization)
    pricing, version = load_pricing_config_with_version()
    pickup = (payload.pickup_lat, payload.pickup_lng)
    dropoff = (payload.dropoff_lat, payload.dropoff_lng)
    distance = calculate_road_distance_km(*pickup, *dropoff)

    try:
        fee = errand_fee(
            pickup, dropoff,
            distance_km=distance,
            moment=datetime.now(timezone.utc),
            config=tariff_config(pricing),
        )
        priced = compute_order_pricing(
            pricing,
            lines=[],
            delivery_fee=fee["fee"],
            payment_method=payload.payment_method,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    service_fee = priced["service_fee"]
    processing = priced["gateway"]
    processing_fee = float(priced["gateway_fee"])
    # Igual que en /quote: con Yape directo la comision viaja en service_fee.
    if processing.get("provider") == "yape_propio" and processing_fee > 0:
        service_fee = round(service_fee + processing_fee, 2)
        processing_fee = 0.0

    # Los puntos quedan en la cotizacion: el pedido no puede cambiarlos despues
    # de haber puesto precio.
    breakdown = {
        **pricing_breakdown(priced, version),
        "errand": {
            "pickup_lat": pickup[0],
            "pickup_lng": pickup[1],
            "dropoff_lat": dropoff[0],
            "dropoff_lng": dropoff[1],
            "pickup_address": payload.pickup_address,
            "dropoff_address": payload.dropoff_address,
            "surcharge_rate": fee["surcharge_rate"],
        },
    }
    try:
        quote = SupabaseQuoteService().save_quote(
            customer_id=customer_id,
            branch_id=ERRAND_BRANCH_ID,
            subtotal=0.0,
            discount=0.0,
            service_fee=service_fee,
            service_fee_rate=min(9.9999, round(priced["service_fee_rate"], 4)) if priced["service_fee"] > 0 else 0.0,
            delivery_fee=priced["delivery_fee"],
            tip_amount=0.0,
            total=priced["total"],
            distance_km=distance,
            payment_method=payload.payment_method,
            fulfillment_type="delivery",
            items_snapshot=[],
            taxable_base=float(priced["taxable_base"]),
            igv_rate=float(priced["igv_rate"]),
            igv_amount=float(priced["igv_amount"]),
            payment_processing_fee=processing_fee,
            payment_processing_rate=float(processing["rate"]),
            payment_processing_fixed=float(processing["fixed"]),
            payment_processing_provider=str(processing["provider"]),
            payment_processing_note=str(processing.get("note") or ""),
            payment_processing_tax_amount=float(processing["tax_amount"]),
            pricing_version=version,
            pricing_breakdown=breakdown,
            bearer_token=token,
        )
    except SupabaseQuoteError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return CourierErrandQuoteResponse(
        quote_id=str(quote["id"]),
        delivery_fee=priced["delivery_fee"],
        fees=round(priced["total"] - priced["delivery_fee"], 2),
        total=priced["total"],
        peak=fee["peak"],
        surcharge_rate=fee["surcharge_rate"],
        zone_label=fee["zone_label"],
        expires_at=str(quote.get("expires_at", "")),
    )


@router.post("/orders", response_model=CourierCreateOrderResponse)
def create_errand_order(payload: CourierErrandOrderRequest, authorization: str | None = Header(default=None)):
    exigir_pagos_activos()
    customer_id, token = _user(authorization)
    data = payload.model_dump()
    try:
        data["sender_phone"] = normalize_phone(data["sender_phone"])
        data["recipient_phone"] = normalize_phone(data["recipient_phone"])
        factura = revisar_pedido_de_factura(payload.factura)
    except ValueError as exc:  # FacturaError tambien es ValueError
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    orders = SupabaseOrderService()
    try:
        quote = orders.get_active_quote(payload.quote_id, customer_id, token)
        errand = ((quote or {}).get("pricing_breakdown") or {}).get("errand")
        if not quote or not errand or str(quote.get("branch_id")) != ERRAND_BRANCH_ID:
            raise HTTPException(status_code=422, detail="El precio vencio. Vuelve a cotizar el recojo.")

        for key in ("pickup_address", "dropoff_address"):
            if not errand.get(key) or address_changed(errand[key], data.get(key)):
                raise HTTPException(status_code=422, detail="La direccion cambio. Vuelve a cotizar el recojo.")
            data[key] = errand[key]

        exigir_receptor_vivo(quote.get("payment_method"))

        result = orders.create_order_from_quote(
            quote=quote,
            delivery_data={
                "fulfillment_type": "delivery",
                "special_instructions": errand_notes(data),
                "recipient_name": data["recipient_name"],
                "recipient_phone": data["recipient_phone"],
                "factura": factura,
                # Va en la misma fila de entrega: sin esto el repartidor
                # seria enviado a la sucursal y no al punto de recojo.
                "extra_detail": {
                    "pickup_lat": errand["pickup_lat"],
                    "pickup_lng": errand["pickup_lng"],
                    "pickup_address": data["pickup_address"],
                    "pickup_reference": data.get("pickup_reference"),
                    "pickup_item": data["item"],
                    "pickup_contact_name": data["sender_name"],
                    "pickup_contact_phone": data["sender_phone"],
                },
                "address": {
                    "line1": data["dropoff_address"],
                    "reference": data.get("dropoff_reference"),
                    "district": "Huancavelica",
                    "city": "Huancavelica",
                    "region": "Huancavelica",
                    "country": "Peru",
                    "lat": errand["dropoff_lat"],
                    "lng": errand["dropoff_lng"],
                },
            },
            customer_id=customer_id,
            bearer_token=token,
        )
    except YapePropioError as exc:
        logger.warning("errand_order_sin_receptor_yape customer=%s quote=%s", customer_id, payload.quote_id)
        raise HTTPException(status_code=exc.status_code, detail=exc.mensaje) from exc
    except SupabaseOrderError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    logger.info("errand_order_created customer=%s order_id=%s", customer_id, result["order_id"])
    return CourierCreateOrderResponse(
        order_id=result["order_id"],
        order_code=result["order_code"],
        total=result["total"],
        payment_status="pending",
    )
