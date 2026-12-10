"""Boletas electronicas de ACME, directo a SUNAT (sin OSE ni PSE).

ACME emite su propia boleta por lo que cobra el en cada pedido pagado:
envio, recargo por varios locales, condicion en productos, tarifa de servicio
y comision de pago, con su IGV. La boleta de los productos la emite el local,
asi que los productos y la propina no van.

Flujo:
1. El pago se confirma (Izipay, Yape, Culqi...) -> release_paid_order llama
   a emitir_boleta_si_corresponde(order_id).
2. public.reservar_boleta() le da al pedido su numero de la serie (una sola
   vez: si se repite, devuelve la misma boleta). Solo pedidos pagados.
3. Se arma el XML (UBL 2.1), se firma con el certificado de ACME y se manda a
   SUNAT (services_sunat). El XML firmado se guarda: un reintento manda el
   mismo, asi SUNAT nunca recibe dos versiones del mismo numero.
4. Aceptada: se le manda al comprador el PDF y el XML por correo.
5. Si SUNAT o el correo fallan, el cron diario reintenta.
"""
from __future__ import annotations

import base64
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

import services_sunat as sunat
from config import settings

logger = logging.getLogger(__name__)

LIMA_TZ = timezone(timedelta(hours=-5))
MAX_INTENTOS = 8
# SUNAT: "El comprobante fue registrado previamente con otros datos" / ya informado.
YA_REGISTRADA = (1032, 1033)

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
    return bool(
        settings.boletas_activas and settings.sunat_ruc and settings.sunat_razon_social
        and settings.sunat_certificado_base64 and (settings.sunat_ambiente == "beta" or settings.sunat_usuario_sol)
    )


def emisor() -> sunat.Emisor:
    return sunat.Emisor(
        ruc=settings.sunat_ruc, razon_social=settings.sunat_razon_social,
        nombre_comercial=settings.sunat_nombre_comercial, direccion=settings.sunat_direccion,
        ubigeo=settings.sunat_ubigeo, departamento=settings.sunat_departamento,
        provincia=settings.sunat_provincia, distrito=settings.sunat_distrito,
    )


def _credenciales_sunat() -> tuple[str, str, str]:
    if settings.sunat_ambiente == "produccion":
        return sunat.URL_PRODUCCION, settings.sunat_ruc + settings.sunat_usuario_sol, settings.sunat_clave_sol
    return sunat.URL_BETA, settings.sunat_ruc + "MODDATOS", "moddatos"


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
    email = str(profile.get("email") or "").strip()
    if len(dni) == 8:
        return {"tipo": "1", "numero": dni, "nombre": nombre or "CLIENTE", "email": email}
    # Sin DNI: "varios" (ventas menores a S/ 700, que es el caso de ACME).
    return {"tipo": "0", "numero": "-", "nombre": nombre or "CLIENTES VARIOS", "email": email}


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


def _firmar(boleta: dict[str, Any], lineas: list[dict[str, Any]], cliente: dict[str, str], igv_rate: float) -> dict[str, Any]:
    """Arma y firma el XML (solo la primera vez; los reintentos mandan el mismo)."""
    ahora = datetime.now(LIMA_TZ)
    root = sunat.armar_boleta_xml(
        emisor(), boleta["serie"], int(boleta["numero"]), ahora.strftime("%Y-%m-%d"), ahora.strftime("%H:%M:%S"),
        cliente, lineas, igv_pct=round(igv_rate * 100, 2),
    )
    key_pem, cert_pem = sunat.cargar_certificado(
        base64.b64decode(settings.sunat_certificado_base64), settings.sunat_certificado_clave
    )
    xml, digest = sunat.firmar_xml(root, key_pem, cert_pem)
    return {
        "xml_firmado": xml.decode("utf-8"),
        "hash": digest,
        "issue_date": ahora.strftime("%Y-%m-%d"),
        "total": _r2(sum(l["precio"] for l in lineas)),
        "total_gravada": _r2(sum(l["valor"] for l in lineas)),
        "total_igv": _r2(sum(l["igv"] for l in lineas)),
        "customer_email": cliente["email"] or None,
        "customer_name": cliente["nombre"],
        "customer_doc_type": cliente["tipo"],
        "customer_doc_number": cliente["numero"],
        "items": lineas,
    }


def _enviar_correo(boleta: dict[str, Any]) -> dict[str, Any]:
    from services_boleta_pdf import generar_pdf
    from services_correo import correo_configurado, enviar_correo

    if not boleta.get("customer_email"):
        return {"email_error": "El pedido no tiene correo."}
    if not correo_configurado():
        return {"email_error": "Falta configurar el correo de salida (SMTP)."}
    em = emisor()
    serie, numero = boleta["serie"], int(boleta["numero"])
    fecha_iso = str(boleta.get("issue_date") or "")
    fecha = "/".join(reversed(fecha_iso.split("-"))) if fecha_iso else ""
    pdf = generar_pdf(
        emisor={"ruc": em.ruc, "razon_social": em.razon_social, "nombre_comercial": em.nombre_comercial, "direccion": em.direccion},
        serie=serie, numero=numero, fecha=fecha,
        cliente={"tipo": boleta["customer_doc_type"], "numero": boleta["customer_doc_number"], "nombre": boleta["customer_name"]},
        lineas=boleta["items"], gravada=boleta["total_gravada"], igv=boleta["total_igv"], total=boleta["total"],
        letras=sunat.monto_en_letras(boleta["total"]),
        qr=sunat.texto_qr(em.ruc, serie, numero, boleta["total_igv"], boleta["total"], fecha_iso,
                          boleta["customer_doc_type"], boleta["customer_doc_number"], boleta.get("hash") or ""),
        hash_=boleta.get("hash") or "",
        observaciones="Los productos del pedido tienen su propia boleta, emitida por el local.",
    )
    nombre = sunat.nombre_archivo(em.ruc, serie, numero)
    texto = (
        f"Hola {boleta['customer_name']},\n\nGracias por tu compra en {em.nombre_comercial}. "
        f"Te enviamos tu boleta electrónica {serie}-{numero} por S/ {boleta['total']:.2f} "
        "(envío, tarifa de servicio y comisión de pago). La boleta de los productos la emite el local.\n\n"
        f"{em.razon_social} - RUC {em.ruc}"
    )
    html = (
        f"<p>Hola {boleta['customer_name']},</p><p>Gracias por tu compra en <b>{em.nombre_comercial}</b>. "
        f"Adjuntamos tu boleta electrónica <b>{serie}-{numero}</b> por <b>S/ {boleta['total']:.2f}</b> "
        "(envío, tarifa de servicio y comisión de pago). La boleta de los productos la emite el local.</p>"
        f"<p style='color:#666;font-size:12px'>{em.razon_social} · RUC {em.ruc}</p>"
    )
    try:
        enviar_correo(
            boleta["customer_email"], f"Tu boleta electrónica {serie}-{numero} - {em.nombre_comercial}", texto, html,
            [(f"{nombre}.pdf", pdf, "application/pdf"), (f"{nombre}.xml", boleta["xml_firmado"].encode("utf-8"), "application/xml")],
        )
    except Exception as exc:
        logger.error("boleta %s-%s: no se pudo enviar el correo: %s", serie, numero, exc)
        return {"email_error": str(exc)[:500]}
    return {"email_sent_at": datetime.now(timezone.utc).isoformat(), "email_error": None}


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
    if boleta.get("status") in ("anulada", "rechazada"):
        return boleta
    cambios: dict[str, Any] = {}

    if boleta.get("status") != "emitida":
        if int(boleta.get("attempts") or 0) >= MAX_INTENTOS:
            logger.error("boleta %s-%s: se agotaron los reintentos", boleta.get("serie"), boleta.get("numero"))
            return boleta
        if not boleta.get("xml_firmado"):
            profiles = _sb_get("profiles", {"select": "full_name,email,dni", "user_id": f"eq.{order.get('customer_id')}", "limit": "1"}) \
                if order.get("customer_id") else []
            cambios.update(_firmar(boleta, lineas, _cliente(profiles[0] if profiles else None), igv_rate))
            boleta = {**boleta, **cambios}
        url, usuario, clave = _credenciales_sunat()
        nombre = sunat.nombre_archivo(settings.sunat_ruc, boleta["serie"], int(boleta["numero"]))
        try:
            r = sunat.enviar_a_sunat(url, usuario, clave, nombre, boleta["xml_firmado"].encode("utf-8"))
        except Exception as exc:
            r = {"estado": "error", "codigo": 0, "descripcion": f"SUNAT no respondio: {exc}", "notas": [], "cdr_b64": None}
        if r["codigo"] in YA_REGISTRADA:
            r["estado"] = "aceptada"  # mismo XML ya enviado antes (p. ej. se corto la respuesta)
        estado = {"aceptada": "emitida", "observada": "emitida", "rechazada": "rechazada"}.get(r["estado"], "error")
        cambios.update({
            "status": estado,
            "attempts": int(boleta.get("attempts") or 0) + 1,
            "sunat_code": r["codigo"],
            "sunat_description": (r["descripcion"] + (" | " + " | ".join(r["notas"]) if r["notas"] else ""))[:1000],
            "sunat_accepted": estado == "emitida",
            "cdr_b64": r.get("cdr_b64") or boleta.get("cdr_b64"),
            "error": None if estado == "emitida" else r["descripcion"][:1000],
            "emitted_at": datetime.now(timezone.utc).isoformat() if estado == "emitida" else None,
        })
        boleta = {**boleta, **cambios}
        if estado == "emitida":
            logger.info("boleta aceptada por SUNAT %s-%s pedido=%s total=%s", boleta["serie"], boleta["numero"], order_id, boleta.get("total"))
        else:
            logger.error("boleta %s %s-%s pedido=%s: %s", estado, boleta["serie"], boleta["numero"], order_id, r["descripcion"])

    if boleta.get("status") == "emitida" and not boleta.get("email_sent_at"):
        cambios.update(_enviar_correo(boleta))
        boleta = {**boleta, **cambios}

    if cambios:
        cambios["updated_at"] = datetime.now(timezone.utc).isoformat()
        _sb_patch("boletas", {"id": f"eq.{boleta['id']}"}, cambios)
    return boleta


def emitir_boleta_si_corresponde(order_id: str) -> None:
    """Para llamar cuando se confirma un pago. Nunca rompe el flujo del pago."""
    if not boletas_configuradas():
        return
    try:
        emitir_boleta(order_id)
    except Exception as exc:  # el cron diario la reintenta
        logger.error("boleta: no se pudo emitir para %s: %s", order_id, exc, exc_info=True)


def emitir_pendientes(limite: int = 40) -> dict[str, Any]:
    """Reintento: boletas sin aceptar, correos sin enviar y pedidos pagados sin boleta."""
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
    ids += [
        str(r["order_id"]) for r in _sb_get("boletas", {
            "select": "order_id", "status": "eq.emitida", "email_sent_at": "is.null",
            "customer_email": "not.is.null", "order": "created_at.asc", "limit": str(limite),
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

    vistos: set[str] = set()
    for oid in ids:
        if oid in vistos or len(vistos) >= limite:
            continue
        vistos.add(oid)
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


def boleta_de_prueba(para: str) -> dict[str, Any]:
    """Solo en ambiente beta: emite una boleta de ejemplo (no toca pedidos ni la
    tabla de boletas) en el ambiente de pruebas de SUNAT y la manda a `para`.
    Sirve para comprobar certificado, usuario y correo sin datos reales."""
    import random

    if settings.sunat_ambiente != "beta":
        raise BoletaError("La boleta de prueba solo funciona con SUNAT_AMBIENTE=beta.")
    breakdown = {
        "total": 30 + 4 + 3.6 + 1.37 + 1.2,
        "concepts": [
            {"key": "products", "amount": 30}, {"key": "delivery", "amount": 4},
            {"key": "service_fee", "amount": 3.6}, {"key": "igv", "amount": 1.37},
            {"key": "gateway", "amount": 1.2},
        ],
    }
    lineas = lineas_acme(breakdown, 0.18)
    boleta: dict[str, Any] = {"serie": settings.boleta_serie, "numero": random.randint(900000, 999999)}
    boleta.update(_firmar(boleta, lineas, {"tipo": "0", "numero": "-", "nombre": "CLIENTE DE PRUEBA", "email": para}, 0.18))
    url, usuario, clave = _credenciales_sunat()
    r = sunat.enviar_a_sunat(url, usuario, clave,
                             sunat.nombre_archivo(settings.sunat_ruc, boleta["serie"], int(boleta["numero"])),
                             boleta["xml_firmado"].encode("utf-8"))
    resultado = {"serie": boleta["serie"], "numero": boleta["numero"], "sunat": r["estado"], "sunat_descripcion": r["descripcion"]}
    if r["estado"] in ("aceptada", "observada"):
        resultado.update(_enviar_correo(boleta))
    return resultado
