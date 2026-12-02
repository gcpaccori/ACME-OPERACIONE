"""Boletas electronicas de ACME (SUNAT) con Nubefact.

ACME emite su propia boleta por lo que cobra el en cada pedido pagado:
envio, recargo por varios locales, condicion en productos, tarifa de servicio
y comision de pago, con su IGV. La boleta de los productos la emite el local,
asi que los productos y la propina no van.

Nubefact firma la boleta, la manda a SUNAT y le envia el PDF y el XML al
correo del comprador (enviar_automaticamente_al_cliente), asi que no hace
falta otro servicio de correo.

Flujo:
1. El pago se confirma (Izipay, Yape, Culqi...) -> release_paid_order llama
   a emitir_boleta_si_corresponde(order_id).
2. public.reservar_boleta() le da al pedido su numero de la serie (una sola
   vez: si se repite, devuelve la misma boleta). Solo pedidos pagados.
3. Se manda a Nubefact y se guarda el resultado en public.boletas.
4. Si Nubefact falla, la boleta queda en "error" y el cron diario la reintenta
   con el mismo numero.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

from config import settings

logger = logging.getLogger(__name__)

LIMA_TZ = timezone(timedelta(hours=-5))
TIPO_BOLETA = 2
# Nubefact: "El documento indicado ya existe en NubeFacT".
NUBEFACT_YA_EXISTE = 23
MAX_INTENTOS = 8

# Conceptos del desglose (pricing_breakdown.concepts) que cobra ACME y como
# salen en la boleta. Los que tienen IGV en la configuracion de cobros.
CONCEPTOS_ACME: dict[str, tuple[str, str]] = {
    "delivery": ("DELIVERY-FEE", "Servicio logístico de envío"),
    "multi_store": ("MULTI-STORE-FEE", "Recargo por pedido de varios locales"),
    "product_markup": ("SERVICE-MARKUP", "Servicio de gestión de compra"),
    "service_fee": ("SERVICE-FEE", "Tarifa de servicio"),
    "gateway": ("PAYMENT-FEE", "Comisión por medio de pago"),
}
CON_IGV_EN_COBROS = ("delivery", "multi_store", "product_markup", "service_fee")


class BoletaError(Exception):
    pass


def boletas_configuradas() -> bool:
    return bool(settings.boletas_activas and settings.nubefact_ruta and settings.nubefact_token)


# ---------------------------------------------------------------------------
# Supabase (clave de servicio)
# ---------------------------------------------------------------------------

def _headers(prefer: str | None = None) -> dict[str, str]:
    key = settings.supabase_service_role_key or ""
    h = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json"}
    if prefer:
        h["Prefer"] = prefer
    return h


def _rest(path: str) -> str:
    return f"{settings.supabase_url.rstrip('/')}/rest/v1/{path}"


def _sb_get(table: str, params: dict[str, str]) -> list[dict[str, Any]]:
    resp = requests.get(_rest(table), headers=_headers(), params=params, timeout=10)
    if resp.status_code >= 400:
        raise BoletaError(f"Supabase {table}: {resp.text[:300]}")
    return resp.json() or []


def _sb_patch(table: str, params: dict[str, str], data: dict[str, Any]) -> None:
    resp = requests.patch(_rest(table), headers=_headers("return=minimal"), params=params, json=data, timeout=10)
    if resp.status_code >= 400:
        raise BoletaError(f"Supabase {table}: {resp.text[:300]}")


def _reservar(order_id: str) -> dict[str, Any]:
    resp = requests.post(
        _rest("rpc/reservar_boleta"),
        headers=_headers(),
        json={"p_order_id": order_id, "p_serie": settings.boleta_serie},
        timeout=10,
    )
    if resp.status_code >= 400:
        raise BoletaError(f"No se pudo reservar el numero de boleta: {resp.text[:300]}")
    data = resp.json()
    return data[0] if isinstance(data, list) else data


# ---------------------------------------------------------------------------
# Armado de la boleta
# ---------------------------------------------------------------------------

def _r2(x: float) -> float:
    return round(float(x) + 1e-9, 2)


def lineas_acme(breakdown: dict[str, Any], igv_rate: float = 0.18) -> list[dict[str, Any]]:
    """Lineas de la boleta a partir del desglose guardado en el pedido.

    Cada linea lleva lo que el cliente pago por ese concepto, con IGV
    incluido. En cobros con IGV "encima" el IGV se reparte entre los
    conceptos que lo llevan, igual que en services_pricing.
    """
    concepts = {c.get("key"): float(c.get("amount") or 0) for c in breakdown.get("concepts") or []}
    igv_total = _r2(concepts.get("igv", 0.0))
    total = _r2(breakdown.get("total") or 0)
    acme_keys = [k for k in CONCEPTOS_ACME if concepts.get(k, 0) > 0]
    suma_sin_igv = _r2(sum(v for k, v in concepts.items() if k != "igv"))
    # IGV "encima" si el total del pedido lo suma aparte.
    igv_encima = igv_total > 0 and abs(_r2(suma_sin_igv + igv_total) - total) <= 0.02

    brutos = {k: concepts[k] for k in acme_keys}
    if igv_encima:
        gravados = [k for k in CON_IGV_EN_COBROS if k in brutos]
        base = sum(brutos[k] for k in gravados)
        if base > 0:
            reparto = {k: _r2(igv_total * brutos[k] / base) for k in gravados}
            mayor = max(gravados, key=lambda k: brutos[k])
            reparto[mayor] = _r2(reparto[mayor] + igv_total - sum(reparto.values()))
            for k in gravados:
                brutos[k] = brutos[k] + reparto[k]

    lineas = []
    for k in acme_keys:
        precio = _r2(brutos[k])
        if precio <= 0:
            continue
        valor = _r2(precio / (1 + igv_rate))
        igv = _r2(precio - valor)
        codigo, descripcion = CONCEPTOS_ACME[k]
        lineas.append({"key": k, "codigo": codigo, "descripcion": descripcion, "precio": precio, "valor": valor, "igv": igv})
    return lineas


def _cliente(profile: dict[str, Any] | None) -> dict[str, str]:
    profile = profile or {}
    dni = re.sub(r"\D", "", str(profile.get("dni") or ""))
    nombre = " ".join(str(profile.get("full_name") or "").split())[:100]
    if len(dni) == 8:
        return {"tipo": "1", "numero": dni, "nombre": nombre or "CLIENTE", "email": str(profile.get("email") or "")}
    # Sin DNI: "varios" (ventas menores a S/ 700, que es el caso de ACME).
    return {"tipo": "-", "numero": "-", "nombre": nombre or "CLIENTES VARIOS", "email": str(profile.get("email") or "")}


def armar_payload(boleta: dict[str, Any], lineas: list[dict[str, Any]], cliente: dict[str, str],
                  fecha: datetime, order_id: str, igv_rate: float = 0.18) -> dict[str, Any]:
    gravada = _r2(sum(l["valor"] for l in lineas))
    igv = _r2(sum(l["igv"] for l in lineas))
    total = _r2(sum(l["precio"] for l in lineas))
    return {
        "operacion": "generar_comprobante",
        "tipo_de_comprobante": TIPO_BOLETA,
        "serie": boleta["serie"],
        "numero": int(boleta["numero"]),
        "sunat_transaction": 1,
        "cliente_tipo_de_documento": cliente["tipo"],
        "cliente_numero_de_documento": cliente["numero"],
        "cliente_denominacion": cliente["nombre"],
        "cliente_direccion": "",
        "cliente_email": cliente["email"],
        "cliente_email_1": "",
        "cliente_email_2": "",
        "fecha_de_emision": fecha.astimezone(LIMA_TZ).strftime("%d-%m-%Y"),
        "fecha_de_vencimiento": "",
        "moneda": 1,
        "tipo_de_cambio": "",
        "porcentaje_de_igv": round(igv_rate * 100, 2),
        "descuento_global": "",
        "total_descuento": "",
        "total_anticipo": "",
        "total_gravada": gravada,
        "total_inafecta": "",
        "total_exonerada": "",
        "total_igv": igv,
        "total_gratuita": "",
        "total_otros_cargos": "",
        "total": total,
        "percepcion_tipo": "",
        "percepcion_base_imponible": "",
        "total_percepcion": "",
        "total_incluido_percepcion": "",
        "detraccion": False,
        "observaciones": f"Pedido {order_id[:8].upper()}. Los productos tienen su propia boleta del local.",
        "documento_que_se_modifica_tipo": "",
        "documento_que_se_modifica_serie": "",
        "documento_que_se_modifica_numero": "",
        "tipo_de_nota_de_credito": "",
        "tipo_de_nota_de_debito": "",
        "enviar_automaticamente_a_la_sunat": True,
        "enviar_automaticamente_al_cliente": bool(cliente["email"]),
        "codigo_unico": order_id,
        "condiciones_de_pago": "",
        "medio_de_pago": "",
        "placa_vehiculo": "",
        "orden_compra_servicio": "",
        "tabla_personalizada_codigo": "",
        "formato_de_pdf": "",
        "items": [
            {
                "unidad_de_medida": "ZZ",
                "codigo": l["codigo"],
                "descripcion": l["descripcion"],
                "cantidad": 1,
                "valor_unitario": l["valor"],
                "precio_unitario": l["precio"],
                "descuento": "",
                "subtotal": l["valor"],
                "tipo_de_igv": 1,
                "igv": l["igv"],
                "total": l["precio"],
                "anticipo_regularizacion": False,
                "anticipo_documento_serie": "",
                "anticipo_documento_numero": "",
            }
            for l in lineas
        ],
    }


# ---------------------------------------------------------------------------
# Nubefact
# ---------------------------------------------------------------------------

def _nubefact(payload: dict[str, Any]) -> dict[str, Any]:
    resp = requests.post(
        settings.nubefact_ruta,
        headers={"Authorization": f'Token token="{settings.nubefact_token}"', "Content-Type": "application/json"},
        json=payload,
        timeout=25,
    )
    try:
        data = resp.json()
    except ValueError:
        data = {"errors": resp.text[:500]}
    if resp.status_code >= 400 and not data.get("errors"):
        data["errors"] = f"HTTP {resp.status_code}"
    return data


def _consultar(serie: str, numero: int) -> dict[str, Any]:
    return _nubefact({"operacion": "consultar_comprobante", "tipo_de_comprobante": TIPO_BOLETA, "serie": serie, "numero": numero})


# ---------------------------------------------------------------------------
# Emision
# ---------------------------------------------------------------------------

def _pedido_con_desglose(order_id: str) -> dict[str, Any] | None:
    """El pedido que lleva el cobro. En uno de varios locales, el principal."""
    cols = "id,customer_id,payment_status,total,igv_rate,pricing_breakdown,order_group_id,updated_at"
    rows = _sb_get("orders", {"select": cols, "id": f"eq.{order_id}", "limit": "1"})
    if not rows:
        return None
    order = rows[0]
    if not order.get("pricing_breakdown") and order.get("order_group_id"):
        anchor = _sb_get("orders", {
            "select": cols,
            "order_group_id": f"eq.{order['order_group_id']}",
            "pricing_breakdown": "not.is.null",
            "limit": "1",
        })
        if anchor:
            order = anchor[0]
    return order


def emitir_boleta(order_id: str) -> dict[str, Any] | None:
    """Emite (o reintenta) la boleta del pedido. Devuelve la fila de boletas, o None si no corresponde."""
    order = _pedido_con_desglose(order_id)
    if not order:
        logger.warning("boleta: pedido %s no existe", order_id)
        return None
    if str(order.get("payment_status") or "") != "paid":
        logger.info("boleta: pedido %s no esta pagado, no se emite", order_id)
        return None
    breakdown = order.get("pricing_breakdown") or {}
    if not breakdown.get("concepts"):
        logger.info("boleta: pedido %s sin desglose de cobro (anterior al historial), no se emite", order["id"])
        return None
    igv_rate = float(order.get("igv_rate") or settings.igv_rate or 0.18)
    lineas = lineas_acme(breakdown, igv_rate)
    if not lineas:
        logger.info("boleta: pedido %s no tiene cobros de ACME (todo es del local)", order["id"])
        return None

    order_id = str(order["id"])
    boleta = _reservar(order_id)
    if boleta.get("status") in ("emitida", "anulada"):
        return boleta
    if int(boleta.get("attempts") or 0) >= MAX_INTENTOS:
        logger.error("boleta %s-%s: se agotaron los reintentos", boleta.get("serie"), boleta.get("numero"))
        return boleta

    profiles = _sb_get("profiles", {"select": "full_name,email,dni", "user_id": f"eq.{order.get('customer_id')}", "limit": "1"}) \
        if order.get("customer_id") else []
    cliente = _cliente(profiles[0] if profiles else None)
    fecha = datetime.now(timezone.utc)
    payload = armar_payload(boleta, lineas, cliente, fecha, order_id, igv_rate)

    try:
        resp = _nubefact(payload)
        if resp.get("errors") and resp.get("codigo") == NUBEFACT_YA_EXISTE:
            resp = _consultar(boleta["serie"], int(boleta["numero"]))
    except requests.RequestException as exc:
        resp = {"errors": f"Nubefact no respondio: {exc}"}

    ok = not resp.get("errors") and bool(resp.get("enlace") or resp.get("enlace_del_pdf"))
    now = datetime.now(timezone.utc).isoformat()
    cambios: dict[str, Any] = {
        "status": "emitida" if ok else "error",
        "attempts": int(boleta.get("attempts") or 0) + 1,
        "total": payload["total"],
        "total_gravada": payload["total_gravada"],
        "total_igv": payload["total_igv"],
        "customer_email": cliente["email"] or None,
        "customer_name": cliente["nombre"],
        "customer_doc_type": cliente["tipo"],
        "customer_doc_number": cliente["numero"],
        "items": payload["items"],
        "request_json": payload,
        "response_json": resp,
        "error": None if ok else str(resp.get("errors"))[:1000],
        "updated_at": now,
    }
    if ok:
        cambios.update({
            "pdf_url": resp.get("enlace_del_pdf"),
            "xml_url": resp.get("enlace_del_xml"),
            "enlace": resp.get("enlace"),
            "sunat_accepted": resp.get("aceptada_por_sunat"),
            "sunat_description": resp.get("sunat_description"),
            "emitted_at": now,
        })
    _sb_patch("boletas", {"id": f"eq.{boleta['id']}"}, cambios)
    if ok:
        logger.info("boleta emitida %s-%s pedido=%s total=%s", boleta["serie"], boleta["numero"], order_id, payload["total"])
    else:
        logger.error("boleta con error %s-%s pedido=%s: %s", boleta["serie"], boleta["numero"], order_id, cambios["error"])
    return {**boleta, **cambios}


def emitir_boleta_si_corresponde(order_id: str) -> None:
    """Para llamar cuando se confirma un pago. Nunca rompe el flujo del pago."""
    if not boletas_configuradas():
        return
    try:
        emitir_boleta(order_id)
    except Exception as exc:  # el cron diario la reintenta
        logger.error("boleta: no se pudo emitir para %s: %s", order_id, exc, exc_info=True)


def emitir_pendientes(limite: int = 40) -> dict[str, Any]:
    """Reintento: boletas en error/pendiente y pedidos pagados sin boleta."""
    resultado = {"revisados": 0, "emitidas": 0, "con_error": 0, "omitidos": 0}
    if not boletas_configuradas():
        resultado["apagado"] = True
        return resultado

    ids: list[str] = [
        str(r["order_id"]) for r in _sb_get("boletas", {
            "select": "order_id", "status": "in.(pendiente,error)",
            "attempts": f"lt.{MAX_INTENTOS}", "order": "created_at.asc", "limit": str(limite),
        })
    ]
    params = {
        "select": "id", "payment_status": "eq.paid", "pricing_breakdown": "not.is.null",
        "order": "updated_at.desc", "limit": "200",
    }
    desde = settings.boletas_desde.strip()
    params["updated_at"] = f"gte.{desde}" if desde else f"gte.{(datetime.now(timezone.utc) - timedelta(days=3)).date().isoformat()}"
    pagados = [str(r["id"]) for r in _sb_get("orders", params)]
    if pagados:
        con_boleta = {
            str(r["order_id"]) for r in _sb_get("boletas", {"select": "order_id", "order_id": f"in.({','.join(pagados)})"})
        }
        ids += [oid for oid in pagados if oid not in con_boleta]

    for oid in ids[:limite]:
        resultado["revisados"] += 1
        try:
            fila = emitir_boleta(oid)
        except Exception as exc:
            logger.error("boleta: reintento fallo para %s: %s", oid, exc)
            resultado["con_error"] += 1
            continue
        if not fila:
            resultado["omitidos"] += 1
        elif fila.get("status") == "emitida":
            resultado["emitidas"] += 1
        else:
            resultado["con_error"] += 1
    return resultado
