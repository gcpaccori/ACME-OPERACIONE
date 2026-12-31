from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4
import logging

import requests

from services_courier_quote import calculate_multi_store_surcharge
from services_facturas import FacturaError, guardar_datos
from config import settings

logger = logging.getLogger(__name__)


class SupabaseOrderError(Exception):
    pass


# El pedido se paga antes de despacharse: nace esperando pago y el backend lo
# pasa a "placed" recien cuando el pago se confirma (ver release_paid_order).
AWAITING_PAYMENT_STATUS = "pending_payment"


class SupabaseOrderService:
    """Persistencia de pedidos courier sobre tablas Supabase."""

    def __init__(self) -> None:
        if not settings.supabase_url:
            raise SupabaseOrderError("Falta SUPABASE_URL en el backend.")

        self.base_url = f"{settings.supabase_url.rstrip('/')}/rest/v1"
        self.api_key = settings.supabase_service_role_key or settings.supabase_key or settings.supabase_anon_jwt
        self.default_bearer = settings.supabase_service_role_key or settings.supabase_anon_jwt or settings.supabase_key

        if not self.api_key:
            raise SupabaseOrderError("Falta SUPABASE_SERVICE_ROLE_KEY o SUPABASE_ANON_KEY para Supabase.")

    def _headers(self, bearer_token: str | None = None, prefer: str | None = None) -> dict[str, str]:
        token = settings.supabase_service_role_key or bearer_token or self.default_bearer
        headers = {
            "apikey": self.api_key,
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if prefer:
            headers["Prefer"] = prefer
        return headers

    def _request(
        self,
        method: str,
        table: str,
        *,
        bearer_token: str | None = None,
        params: dict[str, str] | None = None,
        json: Any | None = None,
        prefer: str | None = None,
    ) -> Any:
        response = requests.request(
            method,
            f"{self.base_url}/{table}",
            headers=self._headers(bearer_token, prefer),
            params=params,
            json=json,
            timeout=15,
        )
        if response.status_code >= 400:
            detail = response.text[:500]
            raise SupabaseOrderError(f"Supabase {table} devolvio {response.status_code}: {detail}")

        if not response.text:
            return None
        return response.json()

    def get_active_quote(self, quote_id: str, customer_id: str, bearer_token: str | None = None) -> dict[str, Any] | None:
        now_iso = datetime.now(timezone.utc).isoformat()
        rows = self._request(
            "GET",
            "order_quotes",
            bearer_token=bearer_token,
            params={
                "select": "*",
                "id": f"eq.{quote_id}",
                "customer_id": f"eq.{customer_id}",
                "status": "eq.active",
                "expires_at": f"gt.{now_iso}",
                "limit": "1",
            },
        )
        return rows[0] if rows else None

    def get_branch(self, branch_id: str, bearer_token: str | None = None) -> dict[str, Any]:
        rows = self._request(
            "GET",
            "merchant_branches",
            bearer_token=bearer_token,
            params={
                "select": "id,merchant_id",
                "id": f"eq.{branch_id}",
                "limit": "1",
            },
        )
        if not rows:
            raise SupabaseOrderError(f"Sucursal '{branch_id}' no encontrada en Supabase.")
        return rows[0]

    def create_order_from_quote(
        self,
        quote: dict[str, Any],
        delivery_data: dict[str, Any],
        customer_id: str,
        bearer_token: str | None = None,
    ) -> dict[str, Any]:
        """
        Crea el pedido completo en Supabase a partir de una cotizacion validada.
        Escribe contra el esquema real de Supabase. La secuencia de order_code
        vive como DEFAULT en orders, asi que el backend no calcula correlativos.
        """
        now = datetime.now(timezone.utc).isoformat()
        fulfillment_type = delivery_data.get("fulfillment_type", "delivery")
        branch_id = str(quote.get("branch_id") or "")
        if not branch_id:
            raise SupabaseOrderError("La cotizacion no tiene branch_id.")

        branch = self.get_branch(branch_id, bearer_token)
        merchant_id = str(branch.get("merchant_id") or "")
        if not merchant_id:
            raise SupabaseOrderError(f"La sucursal '{branch_id}' no tiene merchant_id.")

        address_id: str | None = None
        addr = delivery_data.get("address")
        if fulfillment_type == "delivery" and addr:
            address_id = str(uuid4())
            addr_payload = {
                "id": address_id,
                "line1": addr.get("line1", ""),
                "line2": addr.get("line2"),
                "reference": addr.get("reference"),
                "district": addr.get("district"),
                "city": addr.get("city"),
                "region": addr.get("region"),
                "country": addr.get("country", "Peru"),
                "lat": addr.get("lat"),
                "lng": addr.get("lng"),
            }
            try:
                self._request(
                    "POST",
                    "addresses",
                    bearer_token=bearer_token,
                    json=addr_payload,
                    prefer="return=minimal",
                )
            except SupabaseOrderError as exc:
                logger.warning("No se pudo crear la direccion: %s", exc)
                address_id = None

        # Pedido con productos de varios locales: se arma con el modelo de
        # order_groups. Cada local recibe su pedido con sus productos; el ancla
        # (group_position = 1, el primer local) lleva el envio con su recargo y
        # los cargos de ACME, y el grupo se cobra entero en un solo pago.
        items_by_branch: dict[str, list[dict[str, Any]]] = {branch_id: []}
        for item in quote.get("items_snapshot") or []:
            items_by_branch.setdefault(str(item.get("branch_id") or branch_id), []).append(item)
        branch_subtotals = {
            bid: round(sum(float(i.get("line_total", 0) or 0) for i in rows), 2)
            for bid, rows in items_by_branch.items()
        }
        quote_total = float(quote.get("total", 0) or 0)
        group_id: str | None = None
        if len(items_by_branch) > 1:
            main_subtotal = branch_subtotals[branch_id]
            extras_total = round(sum(v for bid, v in branch_subtotals.items() if bid != branch_id), 2)
            anchor_total = round(quote_total - extras_total, 2)
            group_id = str(uuid4())
            _, surcharge_rate = calculate_multi_store_surcharge(0, len(items_by_branch))
            self._request(
                "POST",
                "order_groups",
                bearer_token=bearer_token,
                json={
                    "id": group_id,
                    "group_code": f"G-{group_id[:8].upper()}",
                    "customer_id": customer_id,
                    # Sin "status": order_groups tiene su propio CHECK de
                    # estados (no acepta "pending_payment" como orders), asi
                    # que se deja el valor por defecto de la tabla hasta que
                    # el pago lo pase a "confirmed".
                    "locals_count": len(items_by_branch),
                    "surcharge_rate": surcharge_rate,
                    "delivery_fee": float(quote.get("delivery_fee", 0) or 0),
                    "total": quote_total,
                    "payment_status": "pending",
                    "created_at": now,
                    "updated_at": now,
                },
                prefer="return=minimal",
            )
        else:
            main_subtotal = float(quote.get("subtotal", 0) or 0)
            anchor_total = quote_total

        order_id = str(uuid4())
        order_payload = {
            "id": order_id,
            "customer_id": customer_id,
            "merchant_id": merchant_id,
            "branch_id": branch_id,
            "status": AWAITING_PAYMENT_STATUS,
            "payment_status": "pending",
            "subtotal": main_subtotal,
            "products_total": main_subtotal,
            "discount_total": float(quote.get("discount", 0) or 0),
            "delivery_fee": float(quote.get("delivery_fee", 0) or 0),
            "service_fee": float(quote.get("service_fee", 0) or 0),
            "service_fee_rate": float(quote.get("service_fee_rate", 0) or 0),
            "tip_amount": float(quote.get("tip_amount", 0) or 0),
            "tax_amount": float(quote.get("igv_amount", quote.get("tax_amount", 0)) or 0),
            "taxable_base": float(quote.get("taxable_base", 0) or 0),
            "igv_rate": float(quote.get("igv_rate", 0.18) or 0.18),
            "igv_amount": float(quote.get("igv_amount", 0) or 0),
            "payment_processing_fee": float(quote.get("payment_processing_fee", 0) or 0),
            "payment_processing_rate": float(quote.get("payment_processing_rate", 0) or 0),
            "payment_processing_fixed": float(quote.get("payment_processing_fixed", 0) or 0),
            "payment_processing_provider": quote.get("payment_processing_provider") or "culqi",
            "payment_processing_note": quote.get("payment_processing_note"),
            "payment_processing_tax_amount": float(quote.get("payment_processing_tax_amount", 0) or 0),
            "total": anchor_total,
            "currency": "PEN",
            "quote_id": quote.get("id"),
            # Solo el pedido principal (el que lleva el total) guarda el desglose.
            "pricing_version": quote.get("pricing_version"),
            "pricing_breakdown": quote.get("pricing_breakdown"),
            "fulfillment_type": fulfillment_type,
            "special_instructions": delivery_data.get("special_instructions"),
            "placed_at": now,
            "created_at": now,
            "updated_at": now,
        }

        if group_id:
            order_payload["order_group_id"] = group_id
            order_payload["group_position"] = 1

        optional_order_columns = {
            "taxable_base",
            "igv_rate",
            "igv_amount",
            "payment_processing_fee",
            "payment_processing_rate",
            "payment_processing_fixed",
            "payment_processing_provider",
            "payment_processing_note",
            "payment_processing_tax_amount",
            "pricing_version",
            "pricing_breakdown",
        }
        def insert_order(payload: dict[str, Any]) -> Any:
            try:
                return self._request(
                    "POST",
                    "orders",
                    bearer_token=bearer_token,
                    json=payload,
                    prefer="return=representation",
                )
            except SupabaseOrderError as exc:
                detail = str(exc).lower()
                if "schema cache" not in detail and "column" not in detail:
                    raise
                legacy_payload = {key: value for key, value in payload.items() if key not in optional_order_columns}
                return self._request(
                    "POST",
                    "orders",
                    bearer_token=bearer_token,
                    json=legacy_payload,
                    prefer="return=representation",
                )

        try:
            order_rows = insert_order(order_payload)
        except SupabaseOrderError as exc:
            detail = str(exc).lower()
            if "invalid input value for enum" not in detail or AWAITING_PAYMENT_STATUS not in detail:
                raise
            # Base sin el estado pending_payment: el pedido queda "placed" con
            # payment_status pendiente y operaciones lo retiene hasta que se pague.
            logger.warning("order_status no tiene '%s'; el pedido se crea como 'placed'.", AWAITING_PAYMENT_STATUS)
            order_payload["status"] = "placed"
            order_rows = insert_order(order_payload)
        created_order = order_rows[0] if order_rows else order_payload
        initial_status = str(created_order.get("status") or order_payload["status"])

        # Antes de marcar la cotizacion como usada: si falla, el cliente puede reintentar.
        if delivery_data.get("factura"):
            try:
                guardar_datos(order_id, delivery_data["factura"])
            except Exception as exc:
                # El pedido quedaria a medias (sin productos ni entrega): se quita.
                for tabla, fila in (("orders", order_id), ("order_groups", group_id)):
                    if not fila:
                        continue
                    try:
                        self._request("DELETE", tabla, bearer_token=bearer_token,
                                      params={"id": f"eq.{fila}"}, prefer="return=minimal")
                    except Exception as borrado:
                        logger.error("factura: no se pudo quitar %s %s a medias: %s", tabla, fila, borrado)
                raise SupabaseOrderError(
                    str(exc) if isinstance(exc, FacturaError) else "No se pudieron guardar los datos de la factura. Intenta de nuevo."
                ) from exc

        order_ids_by_branch: dict[str, str] = {branch_id: order_id}
        extra_branch_ids = [bid for bid in items_by_branch if bid != branch_id]
        for position, extra_branch_id in enumerate(extra_branch_ids, start=2):
            extra_branch = self.get_branch(extra_branch_id, bearer_token)
            extra_merchant_id = str(extra_branch.get("merchant_id") or "")
            if not extra_merchant_id:
                raise SupabaseOrderError(f"La sucursal '{extra_branch_id}' no tiene merchant_id.")
            extra_subtotal = branch_subtotals[extra_branch_id]
            extra_order_id = str(uuid4())
            extra_payload = {
                **{key: 0.0 for key in (
                    "discount_total", "delivery_fee", "service_fee", "service_fee_rate", "tip_amount",
                    "tax_amount", "taxable_base", "igv_amount", "payment_processing_fee",
                    "payment_processing_rate", "payment_processing_fixed", "payment_processing_tax_amount",
                )},
                "id": extra_order_id,
                "customer_id": customer_id,
                "merchant_id": extra_merchant_id,
                "branch_id": extra_branch_id,
                "status": order_payload["status"],
                "payment_status": "pending",
                "subtotal": extra_subtotal,
                "products_total": extra_subtotal,
                "igv_rate": order_payload["igv_rate"],
                "payment_processing_provider": order_payload["payment_processing_provider"],
                "payment_processing_note": None,
                # Solo sus productos: el envio y los cargos van en el ancla.
                "total": extra_subtotal,
                "currency": "PEN",
                "quote_id": quote.get("id"),
                "order_group_id": group_id,
                "group_position": position,
                "fulfillment_type": fulfillment_type,
                "special_instructions": delivery_data.get("special_instructions"),
                "placed_at": now,
                "created_at": now,
                "updated_at": now,
            }
            insert_order(extra_payload)
            order_ids_by_branch[extra_branch_id] = extra_order_id

        items_payload: list[dict[str, Any]] = []
        for item_branch, branch_items in items_by_branch.items():
            for item in branch_items:
                unit_price = float(item.get("unit_price", item.get("customer_unit_price", 0)) or 0)
                items_payload.append({
                    "id": str(uuid4()),
                    "order_id": order_ids_by_branch[item_branch],
                    "product_id": item.get("product_id"),
                    "product_name_snapshot": item.get("product_name_snapshot") or item.get("product_name", ""),
                    "unit_price": unit_price,
                    "quantity": int(item.get("quantity", 1) or 1),
                    "notes": item.get("notes"),
                    "line_total": float(item.get("line_total", 0) or 0),
                    "customer_unit_price": float(item.get("customer_unit_price", unit_price) or 0),
                    "merchant_unit_price": float(item.get("merchant_unit_price", unit_price) or 0),
                    "platform_margin": float(item.get("platform_margin", 0) or 0),
                    "created_at": now,
                })

        if items_payload:
            self._request(
                "POST",
                "order_items",
                bearer_token=bearer_token,
                json=items_payload,
                prefer="return=minimal",
            )

        for group_order_id in order_ids_by_branch.values():
            if fulfillment_type == "delivery" and addr:
                delivery_detail_payload = {
                    "order_id": group_order_id,
                    "address_id": address_id,
                    "address_snapshot": addr.get("line1"),
                    "reference_snapshot": addr.get("reference"),
                    "district_snapshot": addr.get("district"),
                    "city_snapshot": addr.get("city"),
                    "region_snapshot": addr.get("region"),
                    "lat": addr.get("lat"),
                    "lng": addr.get("lng"),
                    "estimated_distance_km": quote.get("distance_km"),
                    "recipient_name": delivery_data.get("recipient_name"),
                    "recipient_phone": delivery_data.get("recipient_phone"),
                    # Columnas propias de un recojo; vacio en un pedido normal.
                    **(delivery_data.get("extra_detail") or {}),
                    "created_at": now,
                    "updated_at": now,
                }
                self._request(
                    "POST",
                    "order_delivery_details",
                    bearer_token=bearer_token,
                    json=delivery_detail_payload,
                    prefer="return=minimal",
                )

            history_payload = {
                "id": str(uuid4()),
                "order_id": group_order_id,
                "from_status": initial_status,
                "to_status": initial_status,
                "actor_user_id": customer_id,
                "actor_type": "customer",
                "note": f"Pedido creado desde cotizacion {quote.get('id')}, esperando pago" + ("" if group_order_id == order_id else " (parte de un pedido con varios locales)"),
                "created_at": now,
            }
            self._request(
                "POST",
                "order_status_history",
                bearer_token=bearer_token,
                json=history_payload,
                prefer="return=minimal",
            )

        self._request(
            "PATCH",
            "order_quotes",
            bearer_token=bearer_token,
            params={"id": f"eq.{quote['id']}"},
            json={"status": "used"},
        )

        return {
            "order_id": order_id,
            "order_code": int(created_order.get("order_code") or 0),
            # Con varios locales se paga el grupo entero, no solo el ancla.
            "total": quote_total if group_id else float(created_order.get("total") or quote.get("total", 0)),
        }
