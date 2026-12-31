"""Emision directa a SUNAT (SEE - Del Contribuyente), sin OSE ni PSE.

1. armar_boleta_xml(): la boleta (InvoiceTypeCode 03) o factura (01) en UBL 2.1.
   El tipo sale de la serie: B... es boleta, F... es factura.
2. firmar_xml(): firma XMLDSig con el certificado digital de ACME (.pfx).
3. enviar_a_sunat(): zip + SOAP sendBill al servicio de SUNAT; SUNAT
   responde con la constancia (CDR): aceptada, aceptada con
   observaciones o rechazada.

Ambiente "beta" (pruebas de SUNAT) acepta cualquier certificado y el usuario
MODDATOS; "produccion" usa el usuario SOL secundario y el certificado
registrado en SOL.
"""
from __future__ import annotations

import base64
import io
import re
import zipfile
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import requests
from lxml import etree

URL_BETA = "https://e-beta.sunat.gob.pe/ol-ti-itcpfegem-beta/billService"
URL_PRODUCCION = "https://e-factura.sunat.gob.pe/ol-ti-itcpfegem/billService"

NS = {
    None: "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2",
    "cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
    "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
    "ds": "http://www.w3.org/2000/09/xmldsig#",
    "ext": "urn:oasis:names:specification:ubl:schema:xsd:CommonExtensionComponents-2",
}
CAC, CBC, DS, EXT = (f"{{{NS[k]}}}" for k in ("cac", "cbc", "ds", "ext"))
C14N_INCLUSIVE = "http://www.w3.org/TR/2001/REC-xml-c14n-20010315"


@dataclass
class Emisor:
    ruc: str
    razon_social: str
    nombre_comercial: str
    direccion: str
    ubigeo: str
    departamento: str
    provincia: str
    distrito: str


def tipo_de_serie(serie: str) -> str:
    """Codigo SUNAT del comprobante: 01 factura, 03 boleta."""
    return "01" if str(serie).upper().startswith("F") else "03"


def _m(x: Any) -> str:
    return str(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------------------
# Monto en letras (leyenda 1000)
# ---------------------------------------------------------------------------

_UNI = ["", "UNO", "DOS", "TRES", "CUATRO", "CINCO", "SEIS", "SIETE", "OCHO", "NUEVE", "DIEZ", "ONCE", "DOCE",
        "TRECE", "CATORCE", "QUINCE", "DIECISEIS", "DIECISIETE", "DIECIOCHO", "DIECINUEVE", "VEINTE",
        "VEINTIUNO", "VEINTIDOS", "VEINTITRES", "VEINTICUATRO", "VEINTICINCO", "VEINTISEIS", "VEINTISIETE",
        "VEINTIOCHO", "VEINTINUEVE"]
_DEC = ["", "", "", "TREINTA", "CUARENTA", "CINCUENTA", "SESENTA", "SETENTA", "OCHENTA", "NOVENTA"]
_CEN = ["", "CIENTO", "DOSCIENTOS", "TRESCIENTOS", "CUATROCIENTOS", "QUINIENTOS", "SEISCIENTOS",
        "SETECIENTOS", "OCHOCIENTOS", "NOVECIENTOS"]


def _hasta_999(n: int) -> str:
    if n == 0:
        return ""
    if n == 100:
        return "CIEN"
    c, r = divmod(n, 100)
    partes = [_CEN[c]] if c else []
    if r < 30:
        partes.append(_UNI[r])
    else:
        d, u = divmod(r, 10)
        partes.append(_DEC[d] + (f" Y {_UNI[u]}" if u else ""))
    return " ".join(p for p in partes if p)


def numero_a_letras(n: int) -> str:
    if n == 0:
        return "CERO"
    millones, resto = divmod(n, 1_000_000)
    miles, unidades = divmod(resto, 1000)
    partes = []
    if millones:
        partes.append("UN MILLON" if millones == 1 else f"{_hasta_999(millones)} MILLONES")
    if miles:
        partes.append("MIL" if miles == 1 else f"{_hasta_999(miles)} MIL")
    if unidades:
        partes.append(_hasta_999(unidades))
    return " ".join(partes)


def monto_en_letras(total: Any) -> str:
    d = Decimal(_m(total))
    enteros = int(d)
    centimos = int((d - enteros) * 100)
    return f"{numero_a_letras(enteros)} Y {centimos:02d}/100 SOLES"


# ---------------------------------------------------------------------------
# XML UBL 2.1
# ---------------------------------------------------------------------------

def _el(parent, tag: str, text: Any = None, **attrs) -> etree._Element:
    e = etree.SubElement(parent, tag, {k: str(v) for k, v in attrs.items()})
    if text is not None:
        e.text = str(text)
    return e


def _tax_scheme(parent) -> None:
    ts = _el(parent, CAC + "TaxScheme")
    _el(ts, CBC + "ID", "1000")
    _el(ts, CBC + "Name", "IGV")
    _el(ts, CBC + "TaxTypeCode", "VAT")


def armar_boleta_xml(emisor: Emisor, serie: str, numero: int, fecha: str, hora: str,
                     cliente: dict[str, str], lineas: list[dict[str, Any]], igv_pct: float = 18.0) -> etree._Element:
    """lineas: [{codigo, descripcion, valor, igv, precio}] (cantidad 1, montos en soles)."""
    root = etree.Element("Invoice", nsmap=NS)
    ext = _el(_el(_el(root, EXT + "UBLExtensions"), EXT + "UBLExtension"), EXT + "ExtensionContent")
    # Lugar de la firma (signxml la completa aqui).
    etree.SubElement(ext, DS + "Signature", Id="placeholder")

    gravada = sum(Decimal(_m(l["valor"])) for l in lineas)
    igv = sum(Decimal(_m(l["igv"])) for l in lineas)
    total = sum(Decimal(_m(l["precio"])) for l in lineas)

    _el(root, CBC + "UBLVersionID", "2.1")
    _el(root, CBC + "CustomizationID", "2.0")
    _el(root, CBC + "ID", f"{serie}-{numero}")
    _el(root, CBC + "IssueDate", fecha)
    _el(root, CBC + "IssueTime", hora)
    _el(root, CBC + "InvoiceTypeCode", tipo_de_serie(serie), listID="0101")
    _el(root, CBC + "Note", monto_en_letras(total), languageLocaleID="1000")
    _el(root, CBC + "DocumentCurrencyCode", "PEN")

    sig = _el(root, CAC + "Signature")
    _el(sig, CBC + "ID", emisor.ruc)
    sp = _el(sig, CAC + "SignatoryParty")
    _el(_el(sp, CAC + "PartyIdentification"), CBC + "ID", emisor.ruc)
    _el(_el(sp, CAC + "PartyName"), CBC + "Name", emisor.razon_social)
    _el(_el(_el(sig, CAC + "DigitalSignatureAttachment"), CAC + "ExternalReference"), CBC + "URI", "#SIGN-ACME")

    party = _el(_el(root, CAC + "AccountingSupplierParty"), CAC + "Party")
    _el(_el(party, CAC + "PartyIdentification"), CBC + "ID", emisor.ruc, schemeID="6")
    if emisor.nombre_comercial:
        _el(_el(party, CAC + "PartyName"), CBC + "Name", emisor.nombre_comercial)
    legal = _el(party, CAC + "PartyLegalEntity")
    _el(legal, CBC + "RegistrationName", emisor.razon_social)
    addr = _el(legal, CAC + "RegistrationAddress")
    _el(addr, CBC + "ID", emisor.ubigeo)
    _el(addr, CBC + "AddressTypeCode", "0000")
    _el(addr, CBC + "CityName", emisor.provincia)
    _el(addr, CBC + "CountrySubentity", emisor.departamento)
    _el(addr, CBC + "District", emisor.distrito)
    _el(_el(addr, CAC + "AddressLine"), CBC + "Line", emisor.direccion)
    _el(_el(addr, CAC + "Country"), CBC + "IdentificationCode", "PE")

    cust = _el(_el(root, CAC + "AccountingCustomerParty"), CAC + "Party")
    _el(_el(cust, CAC + "PartyIdentification"), CBC + "ID", cliente["numero"], schemeID=cliente["tipo"])
    cust_legal = _el(cust, CAC + "PartyLegalEntity")
    _el(cust_legal, CBC + "RegistrationName", cliente["nombre"])
    if cliente.get("direccion"):
        _el(_el(_el(cust_legal, CAC + "RegistrationAddress"), CAC + "AddressLine"), CBC + "Line", cliente["direccion"])

    if tipo_de_serie(serie) == "01":
        # Obligatorio en facturas. El pedido ya esta pagado: siempre contado.
        pago = _el(root, CAC + "PaymentTerms")
        _el(pago, CBC + "ID", "FormaPago")
        _el(pago, CBC + "PaymentMeansID", "Contado")

    tt = _el(root, CAC + "TaxTotal")
    _el(tt, CBC + "TaxAmount", _m(igv), currencyID="PEN")
    st = _el(tt, CAC + "TaxSubtotal")
    _el(st, CBC + "TaxableAmount", _m(gravada), currencyID="PEN")
    _el(st, CBC + "TaxAmount", _m(igv), currencyID="PEN")
    _tax_scheme(_el(st, CAC + "TaxCategory"))

    mt = _el(root, CAC + "LegalMonetaryTotal")
    _el(mt, CBC + "LineExtensionAmount", _m(gravada), currencyID="PEN")
    _el(mt, CBC + "TaxInclusiveAmount", _m(total), currencyID="PEN")
    _el(mt, CBC + "PayableAmount", _m(total), currencyID="PEN")

    for i, l in enumerate(lineas, start=1):
        il = _el(root, CAC + "InvoiceLine")
        _el(il, CBC + "ID", i)
        _el(il, CBC + "InvoicedQuantity", "1", unitCode="ZZ")
        _el(il, CBC + "LineExtensionAmount", _m(l["valor"]), currencyID="PEN")
        acp = _el(_el(il, CAC + "PricingReference"), CAC + "AlternativeConditionPrice")
        _el(acp, CBC + "PriceAmount", _m(l["precio"]), currencyID="PEN")
        _el(acp, CBC + "PriceTypeCode", "01")
        ltt = _el(il, CAC + "TaxTotal")
        _el(ltt, CBC + "TaxAmount", _m(l["igv"]), currencyID="PEN")
        lst = _el(ltt, CAC + "TaxSubtotal")
        _el(lst, CBC + "TaxableAmount", _m(l["valor"]), currencyID="PEN")
        _el(lst, CBC + "TaxAmount", _m(l["igv"]), currencyID="PEN")
        cat = _el(lst, CAC + "TaxCategory")
        _el(cat, CBC + "Percent", f"{igv_pct:g}")
        _el(cat, CBC + "TaxExemptionReasonCode", "10")  # gravado - operacion onerosa
        _tax_scheme(cat)
        item = _el(il, CAC + "Item")
        _el(item, CBC + "Description", l["descripcion"])
        _el(_el(item, CAC + "SellersItemIdentification"), CBC + "ID", l["codigo"])
        _el(_el(il, CAC + "Price"), CBC + "PriceAmount", _m(l["valor"]), currencyID="PEN")
    return root


# ---------------------------------------------------------------------------
# Firma
# ---------------------------------------------------------------------------

def cargar_certificado(pfx: bytes, clave: str) -> tuple[bytes, bytes]:
    """Devuelve (llave privada PEM, certificado PEM) del .pfx / .p12."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.serialization import pkcs12

    key, cert, _ = pkcs12.load_key_and_certificates(pfx, clave.encode() if clave else None)
    if key is None or cert is None:
        raise ValueError("El certificado no trae la llave privada o el certificado.")
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return key_pem, cert.public_bytes(serialization.Encoding.PEM)


def firmar_xml(root: etree._Element, key_pem: bytes, cert_pem: bytes) -> tuple[bytes, str]:
    """Firma la boleta (firma envuelta en ExtensionContent). Devuelve (xml, digest) ; el digest es el hash de la boleta."""
    from signxml import XMLSigner

    signer = XMLSigner(c14n_algorithm=C14N_INCLUSIVE)
    firmado = signer.sign(root, key=key_pem, cert=cert_pem.decode())
    firma = firmado.find(f".//{DS}Signature")
    firma.set("Id", "SIGN-ACME")
    digest = firmado.findtext(f".//{DS}DigestValue") or ""
    xml = etree.tostring(firmado, xml_declaration=True, encoding="UTF-8")
    return xml, digest


# ---------------------------------------------------------------------------
# Envio (sendBill)
# ---------------------------------------------------------------------------

def nombre_archivo(ruc: str, serie: str, numero: int) -> str:
    return f"{ruc}-{tipo_de_serie(serie)}-{serie}-{numero}"


def _zip(nombre: str, xml: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{nombre}.xml", xml)
    return buf.getvalue()


def _soap(usuario: str, clave: str, nombre_zip: str, contenido_b64: str) -> str:
    from xml.sax.saxutils import escape

    return (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:ser="http://service.sunat.gob.pe" '
        'xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">'
        "<soapenv:Header><wsse:Security><wsse:UsernameToken>"
        f"<wsse:Username>{escape(usuario)}</wsse:Username><wsse:Password>{escape(clave)}</wsse:Password>"
        "</wsse:UsernameToken></wsse:Security></soapenv:Header>"
        f"<soapenv:Body><ser:sendBill><fileName>{nombre_zip}</fileName><contentFile>{contenido_b64}</contentFile>"
        "</ser:sendBill></soapenv:Body></soapenv:Envelope>"
    )


def enviar_a_sunat(url: str, usuario: str, clave: str, nombre: str, xml: bytes, timeout: int = 30) -> dict[str, Any]:
    """Manda la boleta y lee la CDR. Devuelve {estado, codigo, descripcion, notas, cdr_b64}.

    estado: aceptada | observada (aceptada con observaciones) | rechazada | error (reintentar).
    """
    cuerpo = _soap(usuario, clave, f"{nombre}.zip", base64.b64encode(_zip(nombre, xml)).decode())
    resp = requests.post(url, data=cuerpo.encode("utf-8"), timeout=timeout,
                         headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": "urn:sendBill"})
    doc = etree.fromstring(resp.content)
    fault = doc.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault")
    if fault is not None:
        faultcode = fault.findtext("faultcode") or ""
        mensaje = (fault.findtext("faultstring") or "").strip()
        m = re.search(r"(\d{4})", faultcode) or re.search(r"^(\d{4})", mensaje)
        codigo = int(m.group(1)) if m else 0
        return {"estado": clasificar(codigo), "codigo": codigo, "descripcion": mensaje or faultcode, "notas": [], "cdr_b64": None}
    app = doc.findtext(".//applicationResponse")
    if not app:
        return {"estado": "error", "codigo": 0, "descripcion": f"Respuesta inesperada de SUNAT (HTTP {resp.status_code})", "notas": [], "cdr_b64": None}
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(app))) as z:
        cdr_xml = next(z.read(n) for n in z.namelist() if n.lower().endswith(".xml"))
    cdr = etree.fromstring(cdr_xml)
    codigo = int(cdr.findtext(f".//{CAC}DocumentResponse/{CAC}Response/{CBC}ResponseCode") or 0)
    descripcion = cdr.findtext(f".//{CAC}DocumentResponse/{CAC}Response/{CBC}Description") or ""
    notas = [n.text for n in cdr.findall(f"{CBC}Note") if n.text]
    estado = "observada" if codigo == 0 and notas else clasificar(codigo)
    return {"estado": estado, "codigo": codigo, "descripcion": descripcion, "notas": notas, "cdr_b64": app}


def clasificar(codigo: int) -> str:
    """Codigos de SUNAT: 0 aceptada; 100-1999 excepcion (reintentar); 2000-3999 rechazada; 4000+ observada."""
    if codigo == 0:
        return "aceptada"
    if codigo >= 4000:
        return "observada"
    if 2000 <= codigo < 4000:
        return "rechazada"
    return "error"


def texto_qr(emisor_ruc: str, serie: str, numero: int, igv: Any, total: Any, fecha: str,
             cliente_tipo: str, cliente_numero: str, digest: str) -> str:
    """Contenido del QR de la representacion impresa (formato SUNAT)."""
    return "|".join([emisor_ruc, tipo_de_serie(serie), serie, str(numero), _m(igv), _m(total), fecha, cliente_tipo, cliente_numero, digest]) + "|"
