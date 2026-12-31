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
from html import escape as html_escape
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

import services_sunat as sunat
from config import settings
from services_boletas_config import cargar_config
from services_facturas import FacturaError, datos_de_pedido, guardar_datos, validar_datos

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
    # No sale en su propia linea: se suma a la tarifa de servicio (ver lineas_acme).
    "product_markup": ("SERVICE-FEE", "Tarifa de servicio"),
    "weather": ("WEATHER-FEE", "Recargo por lluvia o festividad"),
    "service_fee": ("SERVICE-FEE", "Tarifa de servicio"),
    "gateway": ("PAYMENT-FEE", "Comisión por medio de pago"),
}
CON_IGV_EN_COBROS = ("delivery", "multi_store", "product_markup", "weather", "service_fee")


class BoletaError(Exception):
    pass


def boletas_configuradas() -> bool:
    """Prendidas en el admin, permitido en este servidor (BOLETAS_ACTIVAS) y con lo necesario."""
    if not settings.boletas_activas:  # sin tocar la red: el pago no espera
        return False
    c = cargar_config()
    return bool(
        c["activas"] and c["ruc"] and c["razon_social"]
        and settings.sunat_certificado_base64
        and (c["ambiente"] == "beta" or (settings.sunat_usuario_sol and settings.sunat_clave_sol))
    )


def emisor() -> sunat.Emisor:
    c = cargar_config()
    return sunat.Emisor(
        ruc=c["ruc"], razon_social=c["razon_social"],
        nombre_comercial=c["nombre_comercial"], direccion=c["direccion"],
        ubigeo=c["ubigeo"], departamento=c["departamento"],
        provincia=c["provincia"], distrito=c["distrito"],
    )


def _credenciales_sunat() -> tuple[str, str, str]:
    c = cargar_config()
    if c["ambiente"] == "produccion":
        return sunat.URL_PRODUCCION, c["ruc"] + settings.sunat_usuario_sol, settings.sunat_clave_sol
    return sunat.URL_BETA, c["ruc"] + "MODDATOS", "moddatos"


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


def _reservar(order_id: str, serie: str) -> dict[str, Any]:
    resp = requests.post(
        _rest("rpc/reservar_boleta"),
        headers=_headers(),
        json={"p_order_id": order_id, "p_serie": serie},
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

    La condicion en productos (product_markup) es ingreso de ACME y el cliente
    la pago dentro del precio del producto, asi que tiene que estar en la
    boleta, pero sin linea propia: va sumada a la tarifa de servicio.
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

    condicion = brutos.pop("product_markup", 0.0)
    if condicion > 0:
        brutos["service_fee"] = brutos.get("service_fee", 0.0) + condicion

    lineas = []
    for k in (k for k in CONCEPTOS_ACME if k in brutos):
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


def _cliente_factura(datos: dict[str, Any], profile: dict[str, Any] | None) -> dict[str, str]:
    return {"tipo": "6", "numero": datos["ruc"], "nombre": datos["razon_social"],
            "direccion": datos.get("direccion") or "", "email": str((profile or {}).get("email") or "").strip()}


def es_factura(boleta: dict[str, Any]) -> bool:
    return sunat.tipo_de_serie(boleta.get("serie") or "") == "01"


# ---------------------------------------------------------------------------
# Emision
# ---------------------------------------------------------------------------

def _pedido_con_desglose(order_id: str) -> dict[str, Any] | None:
    """El pedido que lleva el cobro. En uno de varios locales, el principal."""
    cols = "id,customer_id,payment_status,status,total,igv_rate,pricing_breakdown,order_group_id,updated_at"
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


ENTREGADO = "delivered"
# Estados en los que el pedido ya no avanza mas.
ESTADOS_FINALES = {"delivered", "cancelled", "failed", "rejected"}


def pedido_entregado(order: dict[str, Any]) -> bool:
    """Fin del flujo: el pedido se entrego. En uno de varios locales, cuando ya no
    queda ninguno en camino y al menos uno se entrego."""
    if not order.get("order_group_id"):
        return str(order.get("status") or "") == ENTREGADO
    grupo = _sb_get("orders", {"select": "status", "order_group_id": f"eq.{order['order_group_id']}"})
    estados = [str(r.get("status") or "") for r in grupo] or [str(order.get("status") or "")]
    return ENTREGADO in estados and all(e in ESTADOS_FINALES for e in estados)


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


def emisor_de_xml(xml_firmado: str | None) -> sunat.Emisor:
    """El emisor tal como quedo en el XML firmado (lo que acepto SUNAT). Si el
    admin cambia los datos despues, las boletas viejas no cambian."""
    actual = emisor()
    if not xml_firmado:
        return actual
    try:
        from lxml import etree

        root = etree.fromstring(xml_firmado.encode("utf-8"))
        ns = {"cac": sunat.CAC.strip("{}"), "cbc": sunat.CBC.strip("{}")}
        party = root.find("cac:AccountingSupplierParty/cac:Party", ns)

        def txt(path: str, defecto: str) -> str:
            el = party.find(path, ns) if party is not None else None
            return el.text if el is not None and el.text else defecto

        return sunat.Emisor(
            ruc=txt("cac:PartyIdentification/cbc:ID", actual.ruc),
            razon_social=txt("cac:PartyLegalEntity/cbc:RegistrationName", actual.razon_social),
            nombre_comercial=txt("cac:PartyName/cbc:Name", actual.nombre_comercial),
            direccion=txt("cac:PartyLegalEntity/cac:RegistrationAddress/cac:AddressLine/cbc:Line", actual.direccion),
            ubigeo=txt("cac:PartyLegalEntity/cac:RegistrationAddress/cbc:ID", actual.ubigeo),
            departamento=txt("cac:PartyLegalEntity/cac:RegistrationAddress/cbc:CountrySubentity", actual.departamento),
            provincia=txt("cac:PartyLegalEntity/cac:RegistrationAddress/cbc:CityName", actual.provincia),
            distrito=txt("cac:PartyLegalEntity/cac:RegistrationAddress/cbc:District", actual.distrito),
        )
    except Exception as exc:
        logger.warning("boleta: no se pudo leer el emisor del XML: %s", exc)
        return actual


def _direccion_cliente(xml_firmado: str | None) -> str:
    if not xml_firmado:
        return ""
    from lxml import etree

    ruta = "/".join(sunat.CAC + t for t in (
        "AccountingCustomerParty", "Party", "PartyLegalEntity", "RegistrationAddress", "AddressLine"))
    return etree.fromstring(xml_firmado.encode("utf-8")).findtext(f"{ruta}/{sunat.CBC}Line") or ""


def pdf_de_boleta(boleta: dict[str, Any]) -> tuple[str, bytes]:
    """(nombre de archivo sin extension, PDF) de una boleta ya firmada."""
    from services_boleta_pdf import generar_pdf

    em = emisor_de_xml(boleta.get("xml_firmado"))
    serie, numero = boleta["serie"], int(boleta["numero"])
    fecha_iso = str(boleta.get("issue_date") or "")
    fecha = "/".join(reversed(fecha_iso.split("-"))) if fecha_iso else ""
    pdf = generar_pdf(
        emisor={"ruc": em.ruc, "razon_social": em.razon_social, "nombre_comercial": em.nombre_comercial, "direccion": em.direccion},
        serie=serie, numero=numero, fecha=fecha,
        cliente={"tipo": boleta["customer_doc_type"], "numero": boleta["customer_doc_number"], "nombre": boleta["customer_name"],
                 "direccion": _direccion_cliente(boleta.get("xml_firmado"))},
        lineas=boleta["items"], gravada=float(boleta["total_gravada"]), igv=float(boleta["total_igv"]), total=float(boleta["total"]),
        letras=sunat.monto_en_letras(float(boleta["total"])),
        qr=sunat.texto_qr(em.ruc, serie, numero, float(boleta["total_igv"]), float(boleta["total"]), fecha_iso,
                          boleta["customer_doc_type"], boleta["customer_doc_number"], boleta.get("hash") or ""),
        hash_=boleta.get("hash") or "",
        observaciones=str(cargar_config().get("nota_correo") or ""),
    )
    return sunat.nombre_archivo(em.ruc, serie, numero), pdf


_PASARELAS = {
    "yape_directo": "Yape directo (al número de ACME)",
    "izipay": "Izipay",
    "culqi_yape": "Yape por Culqi",
    "culqi_card": "Tarjeta por Culqi",
}


def pasarela_del_pedido(order_id: str) -> tuple[str | None, str | None]:
    """(pasarela en palabras simples, codigo de referencia) del pago del pedido.

    Un Yape puede entrar por Culqi (cae en la cuenta de Culqi) o directo al
    numero de ACME; el correo lo dice para que el pago se busque donde es.
    Si algo falla devuelve (None, None) y el correo sale igual.
    """
    try:
        orders = _sb_get("orders", {"select": "pricing_breakdown,payment_processing_provider",
                                    "id": f"eq.{order_id}", "limit": "1"})
        order = orders[0] if orders else {}
        key = str(((order.get("pricing_breakdown") or {}).get("gateway") or {}).get("key") or "")
        pagos = _sb_get("payments", {"select": "id,provider,status,external_reference",
                                     "order_id": f"eq.{order_id}", "order": "requested_at.desc"})
        pago = next((p for p in pagos if p.get("status") in ("paid", "captured", "succeeded", "approved")),
                    pagos[0] if pagos else {})
        provider = str(pago.get("provider") or order.get("payment_processing_provider") or "").lower()

        if provider == "yape_propio":
            nombre = _PASARELAS["yape_directo"]
        elif provider in ("izipay", "izipay_sdk"):
            nombre = "Izipay"
        elif provider == "culqi":
            nombre = _PASARELAS.get(key, "Culqi") if key.startswith("culqi") else "Culqi"
        else:
            nombre = _PASARELAS.get(key) or (provider or None)

        referencia = None
        if pago.get("id"):
            txs = _sb_get("payment_transactions", {"select": "provider_transaction_id,response_json,transaction_type",
                                                   "payment_id": f"eq.{pago['id']}", "order": "created_at.desc"})
            # Una devolucion se guarda en el mismo pago: su id no es la referencia del cobro.
            txs = [t for t in txs if str(t.get("transaction_type") or "").lower() not in ("refund", "devolucion")]
            for tx in txs:
                ref = (tx.get("response_json") or {}).get("reference_code") if isinstance(tx.get("response_json"), dict) else None
                if ref:
                    referencia = str(ref)
                    break
            if not referencia:
                referencia = next((str(t["provider_transaction_id"]) for t in txs if t.get("provider_transaction_id")), None)
        referencia = referencia or (str(pago.get("external_reference")) if pago.get("external_reference") else None)
        return nombre, referencia
    except Exception as exc:
        logger.warning("boleta: no se pudo leer la pasarela del pedido %s: %s", order_id, exc)
        return None, None


def _enviar_correo(boleta: dict[str, Any], para: str | None = None) -> dict[str, Any]:
    from services_correo import correo_configurado, enviar_correo

    destino = (para or boleta.get("customer_email") or "").strip()
    if not destino:
        return {"email_error": "El pedido no tiene correo."}
    if not correo_configurado():
        return {"email_error": "Falta configurar el correo de salida (SMTP)."}
    em = emisor_de_xml(boleta.get("xml_firmado"))
    c = cargar_config()
    serie, numero = boleta["serie"], int(boleta["numero"])
    total = float(boleta["total"])
    nombre, pdf = pdf_de_boleta(boleta)
    pasarela, referencia = pasarela_del_pedido(str(boleta.get("order_id") or ""))
    pago_txt = pago_html = ""
    if pasarela:
        ref_txt = f" (referencia {referencia})" if referencia else ""
        pago_txt = f"Pagaste con {pasarela}{ref_txt}.\n\n"
        ref_html = f" (referencia <code>{html_escape(referencia)}</code>)" if referencia else ""
        pago_html = f"<p>Pagaste con <b>{html_escape(pasarela)}</b>{ref_html}.</p>"
    tipo = "factura" if es_factura(boleta) else "boleta"
    # La razon social la escribe el comprador: se escapa en el HTML.
    nombre_html = html_escape(str(boleta["customer_name"] or ""))
    texto = (
        f"Hola {boleta['customer_name']},\n\nGracias por tu compra en {em.nombre_comercial}. "
        f"Te enviamos tu {tipo} electrónica {serie}-{numero} por S/ {total:.2f} "
        "(envío, tarifa de servicio y comisión de pago). El comprobante de los productos lo emite el local.\n\n"
        f"{pago_txt}"
        f"{em.razon_social} - RUC {em.ruc}"
    )
    html = (
        f"<p>Hola {nombre_html},</p><p>Gracias por tu compra en <b>{em.nombre_comercial}</b>. "
        f"Adjuntamos tu {tipo} electrónica <b>{serie}-{numero}</b> por <b>S/ {total:.2f}</b> "
        "(envío, tarifa de servicio y comisión de pago). El comprobante de los productos lo emite el local.</p>"
        f"{pago_html}"
        f"<p style='color:#666;font-size:12px'>{em.razon_social} · RUC {em.ruc}</p>"
    )
    try:
        enviar_correo(
            destino, f"Tu {tipo} electrónica {serie}-{numero} - {em.nombre_comercial}", texto, html,
            [(f"{nombre}.pdf", pdf, "application/pdf"), (f"{nombre}.xml", boleta["xml_firmado"].encode("utf-8"), "application/xml")],
            remitente=c.get("correo_remitente") or None, responder_a=c.get("correo_responder_a") or None,
        )
    except Exception as exc:
        logger.error("boleta %s-%s: no se pudo enviar el correo: %s", serie, numero, exc)
        return {"email_error": str(exc)[:500]}
    return {"email_sent_at": datetime.now(timezone.utc).isoformat(), "email_error": None}


def emitir_boleta(order_id: str, sin_esperar_entrega: bool = False) -> dict[str, Any] | None:
    """Emite (o reintenta) la boleta del pedido. Devuelve la fila de boletas, o None si no corresponde.

    Con momento "entrega" (por defecto) solo sale cuando el pedido ya se entrego;
    `sin_esperar_entrega` lo salta (el admin la emite a mano)."""
    order = _pedido_con_desglose(order_id)
    if not order:
        logger.warning("boleta: pedido %s no existe", order_id)
        return None
    if pedido_cancelado(order):
        return _frenar_boleta_de_cancelado(order)
    if str(order.get("payment_status") or "") != "paid":
        logger.info("boleta: pedido %s no esta pagado, no se emite", order_id)
        return None
    if not sin_esperar_entrega and cargar_config().get("momento") != "pago" and not pedido_entregado(order):
        logger.info("boleta: pedido %s todavia no se entrega, la boleta sale al entregarlo", order_id)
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
    factura = datos_de_pedido(order_id)
    boleta = _reservar(order_id, cargar_config()["serie_factura" if factura else "serie"])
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
            perfil = profiles[0] if profiles else None
            if es_factura(boleta) and not factura:
                raise BoletaError("La factura no tiene RUC guardado.")
            # Manda la serie ya reservada: un numero de boleta nunca sale con datos de factura.
            cliente = _cliente_factura(factura, perfil) if es_factura(boleta) else _cliente(perfil)
            cambios.update(_firmar(boleta, lineas, cliente, igv_rate))
            boleta = {**boleta, **cambios}
        url, usuario, clave = _credenciales_sunat()
        nombre = sunat.nombre_archivo(emisor().ruc, boleta["serie"], int(boleta["numero"]))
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


def emite_en_otro_servidor() -> bool:
    """Este servidor no tiene el certificado pero sabe a que servidor pedirle la boleta."""
    return bool(settings.boletas_remoto_url and settings.boletas_remoto_secreto and not settings.sunat_certificado_base64)


def pedir_al_servidor_de_boletas(ruta: str, timeout: float = 25) -> dict[str, Any]:
    """POST al servidor que emite (ruta como "/api/boletas/emitir/<id>")."""
    try:
        resp = requests.post(
            f"{settings.boletas_remoto_url}{ruta}",
            headers={"Authorization": f"Bearer {settings.boletas_remoto_secreto}"},
            timeout=timeout,
        )
    except Exception as exc:
        raise BoletaError(f"El servidor de boletas no respondio: {exc}") from exc
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code >= 400:
        detalle = data.get("detail") if isinstance(data, dict) else None
        raise BoletaError(str(detalle or f"El servidor de boletas respondio {resp.status_code}."))
    return data if isinstance(data, dict) else {}


def emitir_boleta_si_corresponde(order_id: str) -> None:
    """Para llamar cuando se confirma un pago o se entrega el pedido. Nunca rompe ese flujo:
    si todavia no corresponde (p. ej. falta entregar), no hace nada."""
    if settings.boletas_activas and emite_en_otro_servidor():
        try:
            pedir_al_servidor_de_boletas(f"/api/boletas/emitir/{order_id}")
        except Exception as exc:  # el cron diario del otro servidor la reintenta
            logger.error("boleta: el servidor de boletas no la emitio para %s: %s", order_id, exc)
        return
    if not boletas_configuradas():
        return
    try:
        emitir_boleta(order_id)
    except Exception as exc:  # el cron diario la reintenta
        logger.error("boleta: no se pudo emitir para %s: %s", order_id, exc, exc_info=True)


CANCELADOS = {"cancelled", "failed", "rejected"}
REEMBOLSADOS = {"refunded", "partially_refunded"}
NOTA_CANCELADO = ("Pedido cancelado o reembolsado: no se envía a SUNAT ni al cliente. "
                  "Si SUNAT ya la había aceptado, hay que anularla.")


def pedido_cancelado(order: dict[str, Any]) -> bool:
    """Cancelado o reembolsado: nunca lleva boleta de ACME."""
    return (str(order.get("status") or "") in CANCELADOS
            or str(order.get("payment_status") or "") in REEMBOLSADOS)


def _frenar_boleta_de_cancelado(order: dict[str, Any]) -> dict[str, Any] | None:
    """No se manda nada. Si quedo una boleta sin aceptar, se marca anulada para que
    ni el reintento diario ni el boton del admin la vuelvan a enviar."""
    filas = _sb_get("boletas", {"select": "*", "order_id": f"eq.{order['id']}", "limit": "1"})
    if not filas:
        logger.info("boleta: pedido %s cancelado, no se emite", order["id"])
        return None
    boleta = filas[0]
    if boleta.get("status") in ("pendiente", "error"):
        cambios = {"status": "anulada", "error": NOTA_CANCELADO,
                   "updated_at": datetime.now(timezone.utc).isoformat()}
        _sb_patch("boletas", {"id": f"eq.{boleta['id']}"}, cambios)
        boleta = {**boleta, **cambios}
        logger.warning("boleta %s-%s: pedido %s cancelado, se frena", boleta.get("serie"), boleta.get("numero"), order["id"])
    return boleta


def ya_tiene_boleta(order_id: str) -> bool:
    order = _pedido_con_desglose(order_id)
    oid = str(order["id"]) if order else order_id
    return bool(_sb_get("boletas", {"select": "id", "order_id": f"eq.{oid}", "limit": "1"}))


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
    if cargar_config().get("momento") != "pago":
        # Solo los ya entregados (o de varios locales, que se revisan por grupo):
        # los que siguen en camino o se cancelaron no deben ocupar la tanda.
        params["or"] = "(status.eq.delivered,order_group_id.not.is.null)"
    desde = str(cargar_config()["desde"] or "").strip()
    params["updated_at"] = f"gte.{desde}" if desde else f"gte.{(datetime.now(timezone.utc) - timedelta(days=3)).date().isoformat()}"
    pagados = [str(r["id"]) for r in _sb_get("orders", params)]
    if pagados:
        con_boleta = {
            str(r["order_id"]) for r in _sb_get("boletas", {"select": "order_id", "order_id": f"in.({','.join(pagados)})"})
        }
        ids += [oid for oid in pagados if oid not in con_boleta]

    vistos: set[str] = set()
    intentados = 0
    for oid in ids:
        if oid in vistos or intentados >= limite:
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
            resultado["omitidos"] += 1  # no cuenta para la tanda: todavia no corresponde
            continue
        intentados += 1
        if fila.get("status") == "emitida":
            resultado["emitidas"] += 1
        else:
            resultado["con_error"] += 1
    return resultado


def boleta_de_prueba(para: str) -> dict[str, Any]:
    """Solo en ambiente beta: emite una boleta de ejemplo (no toca pedidos ni la
    tabla de boletas) en el ambiente de pruebas de SUNAT y la manda a `para`.
    Sirve para comprobar certificado, usuario y correo sin datos reales."""
    import random

    if cargar_config()["ambiente"] != "beta":
        raise BoletaError("La boleta de prueba solo funciona en el ambiente de pruebas (beta) de SUNAT.")
    breakdown = {
        "total": 30 + 4 + 3.6 + 1.37 + 1.2,
        "concepts": [
            {"key": "products", "amount": 30}, {"key": "delivery", "amount": 4},
            {"key": "service_fee", "amount": 3.6}, {"key": "igv", "amount": 1.37},
            {"key": "gateway", "amount": 1.2},
        ],
    }
    lineas = lineas_acme(breakdown, 0.18)
    boleta: dict[str, Any] = {"serie": cargar_config()["serie"], "numero": random.randint(900000, 999999)}
    boleta.update(_firmar(boleta, lineas, {"tipo": "0", "numero": "-", "nombre": "CLIENTE DE PRUEBA", "email": para}, 0.18))
    url, usuario, clave = _credenciales_sunat()
    r = sunat.enviar_a_sunat(url, usuario, clave,
                             sunat.nombre_archivo(emisor().ruc, boleta["serie"], int(boleta["numero"])),
                             boleta["xml_firmado"].encode("utf-8"))
    resultado = {"serie": boleta["serie"], "numero": boleta["numero"], "sunat": r["estado"], "sunat_descripcion": r["descripcion"]}
    if r["estado"] in ("aceptada", "observada"):
        resultado.update(_enviar_correo(boleta))
    return resultado


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------

def pedir_factura(pedido: str, ruc: str, razon_social: str, direccion: str | None = None) -> dict[str, Any]:
    """El admin le pone RUC a un pedido (id o numero de pedido) que todavia no tiene
    comprobante. No emite: devuelve {order_id, lista} y `lista` dice si ya toca emitir."""
    try:
        datos = validar_datos(ruc, razon_social, direccion)
    except FacturaError as exc:
        raise BoletaError(str(exc)) from exc
    pedido = (pedido or "").strip().lstrip("#")
    if re.fullmatch(r"[0-9]{1,12}", pedido):
        filas = _sb_get("orders", {"select": "id", "order_code": f"eq.{pedido}", "limit": "1"})
        order = _pedido_con_desglose(str(filas[0]["id"])) if filas else None
    elif re.fullmatch(r"[0-9a-fA-F-]{36}", pedido):
        order = _pedido_con_desglose(pedido)
    else:
        raise BoletaError("Escribe el numero del pedido.")
    if not order:
        raise BoletaError("No existe ese pedido.")
    if pedido_cancelado(order):
        raise BoletaError("El pedido esta cancelado o reembolsado: no lleva factura.")
    if not (order.get("pricing_breakdown") or {}).get("concepts"):
        raise BoletaError("Este pedido no tiene desglose de cobro, no se puede facturar.")
    order_id = str(order["id"])
    previa = _sb_get("boletas", {"select": "serie,numero", "order_id": f"eq.{order_id}", "limit": "1"})
    if previa:
        raise BoletaError(f"El pedido ya tiene el comprobante {previa[0]['serie']}-{previa[0]['numero']}; "
                          "no se puede cambiar por una factura desde aqui.")
    try:
        guardar_datos(order_id, datos)
    except FacturaError as exc:
        raise BoletaError(str(exc)) from exc
    lista = str(order.get("payment_status") or "") == "paid" and (
        cargar_config().get("momento") == "pago" or pedido_entregado(order))
    return {"order_id": order_id, "lista": lista}


COLUMNAS_LISTA = (
    "id,order_id,serie,numero,status,issue_date,total,total_gravada,total_igv,customer_name,"
    "customer_doc_type,customer_doc_number,customer_email,sunat_code,sunat_description,error,"
    "attempts,email_sent_at,email_error,emitted_at,created_at,items"
)


def listar_boletas(estado: str | None = None, buscar: str | None = None, limite: int = 50, desde_fila: int = 0) -> dict[str, Any]:
    params = {"select": COLUMNAS_LISTA, "order": "created_at.desc", "limit": str(max(1, min(limite, 200))),
              "offset": str(max(0, desde_fila))}
    if estado:
        params["status"] = f"eq.{estado}"
    q = (buscar or "").strip()
    if q:
        m = re.fullmatch(r"([BF][A-Z0-9]{3})-?0*(\d+)", q.upper())
        if m:
            params["serie"] = f"eq.{m.group(1)}"
            params["numero"] = f"eq.{int(m.group(2))}"
        elif re.fullmatch(r"[0-9a-fA-F-]{36}", q):
            params["order_id"] = f"eq.{q}"
        else:
            seguro = re.sub(r"[^\w@.\- ]", "", q)[:60]
            params["or"] = f"(customer_name.ilike.*{seguro}*,customer_email.ilike.*{seguro}*,customer_doc_number.ilike.*{seguro}*)"
    filas = _sb_get("boletas", params)
    resumen: dict[str, int] = {}
    for est in ("emitida", "pendiente", "error", "rechazada", "anulada"):
        resp = requests.get(_rest("boletas"), headers=_headers("count=exact"),
                            params={"select": "id", "status": f"eq.{est}", "limit": "1"}, timeout=10)
        rango = resp.headers.get("Content-Range", "") if resp.status_code < 400 else ""
        resumen[est] = int(rango.split("/")[-1]) if "/" in rango and rango.split("/")[-1].isdigit() else 0
    sin_correo = requests.get(_rest("boletas"), headers=_headers("count=exact"),
                              params={"select": "id", "status": "eq.emitida", "email_sent_at": "is.null", "limit": "1"}, timeout=10)
    rango = sin_correo.headers.get("Content-Range", "") if sin_correo.status_code < 400 else ""
    resumen["sin_correo"] = int(rango.split("/")[-1]) if "/" in rango and rango.split("/")[-1].isdigit() else 0
    return {"items": filas, "resumen": resumen}


def _boleta_de_pedido(order_id: str) -> dict[str, Any]:
    filas = _sb_get("boletas", {"select": "*", "order_id": f"eq.{order_id}", "limit": "1"})
    if not filas:
        raise BoletaError("Este pedido no tiene boleta.")
    return filas[0]


def reenviar_correo(order_id: str, para: str | None = None) -> dict[str, Any]:
    """Vuelve a mandar la boleta (al comprador, o a otro correo si se indica)."""
    boleta = _boleta_de_pedido(order_id)
    if boleta.get("status") != "emitida":
        raise BoletaError("Solo se puede reenviar una boleta aceptada por SUNAT.")
    para = (para or "").strip() or None
    if para and "@" not in para:
        raise BoletaError("El correo no es valido.")
    resultado = _enviar_correo(boleta, para)
    if not para or para.lower() == str(boleta.get("customer_email") or "").lower():
        _sb_patch("boletas", {"id": f"eq.{boleta['id']}"}, {**resultado, "updated_at": datetime.now(timezone.utc).isoformat()})
    if resultado.get("email_error"):
        raise BoletaError(f"No se pudo enviar: {resultado['email_error']}")
    return {"enviado_a": para or boleta.get("customer_email"), **resultado}


def archivo_de_pedido(order_id: str, tipo: str) -> tuple[str, bytes, str]:
    """(nombre, contenido, mime) del PDF, XML o CDR de la boleta del pedido."""
    boleta = _boleta_de_pedido(order_id)
    if not boleta.get("xml_firmado"):
        raise BoletaError("La boleta todavia no se armo.")
    nombre = sunat.nombre_archivo(emisor_de_xml(boleta["xml_firmado"]).ruc, boleta["serie"], int(boleta["numero"]))
    if tipo == "xml":
        return f"{nombre}.xml", boleta["xml_firmado"].encode("utf-8"), "application/xml"
    if tipo == "cdr":
        if not boleta.get("cdr_b64"):
            raise BoletaError("SUNAT todavia no devolvio la constancia (CDR).")
        return f"R-{nombre}.zip", base64.b64decode(boleta["cdr_b64"]), "application/zip"
    nombre, pdf = pdf_de_boleta(boleta)
    return f"{nombre}.pdf", pdf, "application/pdf"
