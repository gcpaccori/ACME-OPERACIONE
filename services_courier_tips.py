"""Propinas que el cliente deja despues de la entrega.

Son un cobro aparte del pedido: no cambian orders.total. El cliente paga la
propina mas la comision del medio de pago (calculate_payment_processing_fee),
asi al repartidor le llega completa. Cuando la pasarela confirma el cobro, la
propina (sin la comision) se pone en orders.tip_amount, que es de donde sale
la propina del repartidor en su liquidacion.

Estados de order_tips: pendiente -> pagada | fallida | anulada. Hay a lo mas
una propina viva (pendiente o pagada) por pedido (indice unico parcial).

Referencias con que se reconoce una propina en los avisos de las pasarelas:
  - Culqi: metadata pedido_id / referencia = "propina-<id de la propina>".
  - Yape directo (acme-yape): la sesion se abre con referencia = id de la propina.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from services_courier_payments import SupabaseCourierError, SupabaseCourierPayments

logger = logging.getLogger(__name__)

REFERENCIA_PREFIJO = "propina-"

# Limites del monto de la propina (lo que recibe el repartidor), en centimos.
PROPINA_MIN_CULQI_CENTIMOS = 600
PROPINA_MIN_YAPE_DIRECTO_CENTIMOS = 100
PROPINA_MAX_CENTIMOS = 10000

ESTADOS_VIVOS = ("pendiente", "pagada")


def referencia_culqi(tip_id: str) -> str:
    return f"{REFERENCIA_PREFIJO}{tip_id}"


def tip_id_de_referencia(referencia: str | None) -> str | None:
    raw = str(referencia or "").strip()
    if raw.startswith(REFERENCIA_PREFIJO):
        return raw[len(REFERENCIA_PREFIJO):] or None
    return None


def centimos(monto: Any) -> int:
    return int(round(float(monto or 0) * 100))


def total_centimos(tip: dict[str, Any]) -> int:
    """Lo que paga el cliente: propina + comision."""
    return centimos(tip.get("amount")) + centimos(tip.get("fee_amount"))


def _ahora() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Acreditar en el pedido
# ---------------------------------------------------------------------------

def acreditar(supabase: SupabaseCourierPayments, tip: dict[str, Any]) -> bool:
    """
    Pone la propina pagada en orders.tip_amount. Es idempotente: solo escribe
    si el pedido sigue con tip_amount = 0, asi que se puede repetir desde la
    sincronizacion, un webhook repetido o /tip/order hasta que quede. Devuelve
    True si el pedido ya tiene la propina (ahora o de antes).
    """
    order_id = str(tip["order_id"])
    monto = round(float(tip.get("amount") or 0), 2)
    try:
        if supabase.credit_order_tip(order_id, monto):
            logger.info("propina_acreditada tip=%s pedido=%s monto=%s", tip.get("id"), order_id, monto)
            estado = supabase.get_order_tip_state(order_id) or {}
            if estado.get("is_settled"):
                # El repartidor ya se liquido sin esta propina: hay que pagarsela aparte.
                logger.error(
                    "propina_tras_liquidacion tip=%s pedido=%s monto=%s repartidor=%s: pagar aparte",
                    tip.get("id"), order_id, monto, estado.get("current_driver_id") or tip.get("driver_id"),
                )
            return True
        estado = supabase.get_order_tip_state(order_id) or {}
    except SupabaseCourierError as exc:
        logger.error("propina_acreditar_fallo tip=%s pedido=%s: %s", tip.get("id"), order_id, exc)
        return False
    actual = round(float(estado.get("tip_amount") or 0), 2)
    if actual == monto:
        return True
    logger.error(
        "propina_acreditar_conflicto tip=%s pedido=%s propina=%s tip_amount_actual=%s",
        tip.get("id"), order_id, monto, actual,
    )
    return False


# ---------------------------------------------------------------------------
# Confirmar, marcar fallida, anular
# ---------------------------------------------------------------------------

def confirmar(
    supabase: SupabaseCourierPayments,
    tip: dict[str, Any],
    *,
    pagado_centimos: int,
    provider_transaction_id: str | None,
    origen: str,
) -> str | None:
    """
    Aplica un cobro confirmado por la pasarela. Devuelve "pagada" si la
    propina quedo pagada y acreditada, o None si no correspondia (monto
    distinto) o no se pudo guardar, para que el aviso se reintente.

    El paso a pagada es condicional (solo desde pendiente), asi el cobro con
    tarjeta y el webhook no la suman dos veces. Si el pago llega a una
    propina anulada o fallida (el cliente cambio el monto y pago la orden
    anterior), se revive si el pedido no tiene otra propina pagada.
    """
    tip_id = str(tip["id"])
    esperado = total_centimos(tip)
    if esperado <= 0 or int(pagado_centimos) != esperado:
        logger.error(
            "propina_monto_no_coincide tip=%s origen=%s esperado=%s pagado=%s",
            tip_id, origen, esperado, pagado_centimos,
        )
        return None

    cambios = {"status": "pagada", "paid_at": _ahora()}
    if provider_transaction_id:
        cambios["provider_transaction_id"] = provider_transaction_id
    try:
        filas = supabase.update_tip(tip_id, cambios, only_status=("pendiente",))
        if not filas:
            actual = supabase.get_tip(tip_id) or tip
            estado = actual.get("status")
            if estado in ("anulada", "fallida"):
                filas = _revivir(supabase, actual, cambios, origen)
                if not filas:
                    return None
            elif estado != "pagada":
                return None
            tip = actual
        else:
            tip = filas[0]
            logger.info("propina_pagada tip=%s pedido=%s origen=%s", tip_id, tip.get("order_id"), origen)
    except SupabaseCourierError as exc:
        logger.error("propina_confirmar_fallo tip=%s origen=%s: %s", tip_id, origen, exc)
        return None

    return "pagada" if acreditar(supabase, tip) else None


def _revivir(
    supabase: SupabaseCourierPayments, tip: dict[str, Any], cambios: dict[str, Any], origen: str
) -> list[dict[str, Any]]:
    """Llego el pago de una propina que ya no era la viva del pedido."""
    tip_id = str(tip["id"])
    order_id = str(tip["order_id"])
    viva = supabase.get_live_tip(order_id)
    if viva and viva.get("status") == "pagada":
        logger.error(
            "propina_pago_doble tip=%s pedido=%s origen=%s: el pedido ya tiene la propina %s pagada; devolver este cobro",
            tip_id, order_id, origen, viva.get("id"),
        )
        return []
    if viva:
        # La que se abrio despues sigue sin pagarse: se anula para que esta
        # (que si se pago) ocupe su lugar.
        if not supabase.update_tip(str(viva["id"]), {"status": "anulada", "nota": f"Reemplazada por {tip_id}, que se pago"},
                                   only_status=("pendiente",)):
            otra = supabase.get_tip(str(viva["id"])) or {}
            if otra.get("status") == "pagada":
                logger.error("propina_pago_doble tip=%s pedido=%s origen=%s: devolver este cobro", tip_id, order_id, origen)
                return []
        _cerrar_sesion_yape(viva)
    filas = supabase.update_tip(tip_id, cambios, only_status=("anulada", "fallida"))
    if filas:
        logger.warning("propina_revivida tip=%s pedido=%s origen=%s", tip_id, order_id, origen)
    return filas


def marcar_fallida(supabase: SupabaseCourierPayments, tip: dict[str, Any], nota: str | None = None) -> None:
    try:
        supabase.update_tip(str(tip["id"]), {"status": "fallida", "nota": nota}, only_status=("pendiente",))
    except SupabaseCourierError as exc:
        logger.warning("propina_fallida_no_guardada tip=%s: %s", tip.get("id"), exc)


def anular(supabase: SupabaseCourierPayments, tip: dict[str, Any], nota: str) -> bool:
    """Anula una propina pendiente (el cliente eligio otro monto o medio). Devuelve si la anulo."""
    filas = supabase.update_tip(str(tip["id"]), {"status": "anulada", "nota": nota}, only_status=("pendiente",))
    if filas:
        _cerrar_sesion_yape(tip)
    return bool(filas)


def _cerrar_sesion_yape(tip: dict[str, Any]) -> None:
    """Libera el monto en acme-yape: un yapeo que llegue despues ya no paga esa propina."""
    if tip.get("provider") != "yape_propio" or not tip.get("external_reference"):
        return
    import services_yape_propio

    try:
        sesion = services_yape_propio.ver_sesion(str(tip["external_reference"]))
        if sesion.get("estado") == "abierta" and not sesion.get("declaro_pago") and not int(sesion.get("abonado_centimos") or 0):
            services_yape_propio.cancelar_sesion(str(tip["external_reference"]))
    except Exception as exc:
        logger.warning("propina_sesion_yape_no_cerrada tip=%s: %s", tip.get("id"), exc)


# ---------------------------------------------------------------------------
# Avisos de las pasarelas
# ---------------------------------------------------------------------------

def propina_de_aviso(
    supabase: SupabaseCourierPayments, verified: dict[str, Any], object_id: str, provider: str
) -> dict[str, Any] | None:
    """
    Reconoce si un aviso ya verificado (Culqi o Yape directo) es de una
    propina y la devuelve. Se llama antes de tocar ningun pedido.
    """
    metadata = verified.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}
    referencia = str(metadata.get("pedido_id") or metadata.get("order_id") or metadata.get("referencia") or "").strip()
    tip_id = tip_id_de_referencia(referencia)
    if tip_id:
        return supabase.get_tip(tip_id)
    if provider == "yape_propio" and referencia:
        # Yape directo: la sesion se abre con el id de la propina como referencia.
        tip = supabase.get_tip(referencia) if _parece_uuid(referencia) else None
        if tip:
            return tip
    if object_id and provider == "culqi":
        return supabase.find_tip_by_reference(object_id)
    return None


def aplicar_aviso(
    supabase: SupabaseCourierPayments,
    tip: dict[str, Any],
    new_status: str,
    verified: dict[str, Any],
    origen: str,
) -> str | None:
    """Aplica a la propina el estado que confirmo la pasarela. Devuelve "paid" si quedo pagada."""
    if new_status == "paid":
        resultado = confirmar(
            supabase,
            tip,
            pagado_centimos=int(verified.get("amount") or 0),
            provider_transaction_id=str(verified.get("transaction_uuid") or verified.get("id") or "") or None,
            origen=origen,
        )
        return "paid" if resultado == "pagada" else None
    if new_status in ("failed", "expired") and tip.get("status") == "pendiente":
        if tip.get("provider") == "culqi" and str(tip.get("external_reference") or "") != str(verified.get("id") or ""):
            # Un cargo con tarjeta rechazado no cierra la orden Culqi de la
            # propina: el cliente puede pagarla todavia con Yape.
            return None
        marcar_fallida(supabase, tip, f"{origen}: {new_status}")
        return "failed"
    return None


def _parece_uuid(valor: str) -> bool:
    import uuid

    try:
        uuid.UUID(valor)
    except ValueError:
        return False
    return True


# ---------------------------------------------------------------------------
# Sincronizacion (respaldo de los webhooks)
# ---------------------------------------------------------------------------

def sincronizar(supabase: SupabaseCourierPayments, tip: dict[str, Any] | None) -> dict[str, Any] | None:
    """
    Si la propina sigue pendiente, consulta la pasarela (orden Culqi o sesion
    de acme-yape) y aplica el pago si ya se hizo. Si ya esta pagada, reintenta
    acreditarla en el pedido. Devuelve la propina como quedo.
    """
    if not tip:
        return None
    if tip.get("status") == "pagada":
        acreditar(supabase, tip)
        return tip
    if tip.get("status") != "pendiente":
        return tip

    referencia = str(tip.get("external_reference") or "").strip()
    if tip.get("provider") == "culqi" and referencia.startswith("ord_"):
        from services_culqi import CulqiService

        consulta = CulqiService().obtener_orden(referencia)
        if consulta.get("exito"):
            verified = consulta.get("respuesta_completa") or {}
            estado = str(verified.get("state") or consulta.get("estado") or "").lower()
            if estado == "paid":
                confirmar(supabase, tip, pagado_centimos=int(verified.get("amount") or consulta.get("monto_centimos") or 0),
                          provider_transaction_id=referencia, origen="tip.sync.culqi")
            elif estado == "expired":
                marcar_fallida(supabase, tip, "tip.sync.culqi: expired")
        else:
            logger.warning("propina_sync_culqi_sin_respuesta tip=%s: %s", tip.get("id"), consulta.get("mensaje"))
    elif tip.get("provider") == "yape_propio" and referencia:
        import services_yape_propio
        from services_yape_propio import YapePropioError

        try:
            sesion = services_yape_propio.ver_sesion(referencia)
        except YapePropioError as exc:
            logger.warning("propina_sync_yape_sin_respuesta tip=%s: %s", tip.get("id"), exc.mensaje)
            sesion = {}
        if sesion.get("estado") == "pagada" and str(sesion.get("referencia") or tip["id"]) == str(tip["id"]):
            base = sesion.get("monto_base_centimos")
            confirmar(supabase, tip, pagado_centimos=int(base if base is not None else total_centimos(tip)),
                      provider_transaction_id=referencia, origen="tip.sync.yape_propio")
    return supabase.get_tip(str(tip["id"])) or tip
