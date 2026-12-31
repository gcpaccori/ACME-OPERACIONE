"""Representacion impresa de la boleta (PDF A4 con QR), para el correo."""
from __future__ import annotations

import io
from typing import Any

from reportlab.graphics import renderPDF
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib.colors import HexColor, black, white
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

AZUL = HexColor("#0B3D91")


def _m(x: Any) -> str:
    return f"{float(x):,.2f}"


def generar_pdf(*, emisor: dict[str, str], serie: str, numero: int, fecha: str, cliente: dict[str, str],
                lineas: list[dict[str, Any]], gravada: float, igv: float, total: float, letras: str,
                qr: str, hash_: str, observaciones: str = "") -> bytes:
    buf = io.BytesIO()
    factura = serie.upper().startswith("F")
    titulo = "FACTURA ELECTRÓNICA" if factura else "BOLETA ELECTRÓNICA"
    c = canvas.Canvas(buf, pagesize=A4)
    w, h = A4
    x0, x1 = 30, w - 30

    # Cabecera
    c.setFont("Helvetica-Bold", 16)
    c.drawString(x0, h - 60, emisor.get("nombre_comercial") or emisor["razon_social"])
    c.setFont("Helvetica", 9)
    c.drawString(x0, h - 76, emisor["razon_social"])
    c.drawString(x0, h - 89, emisor.get("direccion", "")[:70])
    c.setLineWidth(1.5)
    c.roundRect(w - 230, h - 115, 200, 80, 6)
    c.setFont("Helvetica-Bold", 12)
    c.drawCentredString(w - 130, h - 55, f"R.U.C. N° {emisor['ruc']}")
    c.drawCentredString(w - 130, h - 77, titulo)
    c.drawCentredString(w - 130, h - 99, f"N° {serie}-{numero}")

    # Cliente
    y = h - 140
    c.setFillColor(AZUL)
    c.rect(x0, y, x1 - x0, 16, fill=1, stroke=0)
    c.setFillColor(white)
    c.setFont("Helvetica-Bold", 10)
    c.drawString(x0 + 6, y + 4, "INFORMACIÓN DEL CLIENTE")
    c.setFillColor(black)
    c.setFont("Helvetica", 9)
    doc = "-" if cliente["tipo"] in ("0", "-") else f"{'RUC' if cliente['tipo'] == '6' else 'DNI'} {cliente['numero']}"
    # Una razon social larga ocupa todo el ancho; la fecha y la moneda bajan una linea.
    baja = 14 if factura else 0
    c.drawString(x0 + 6, y - 16, f"Señor(es): {cliente['nombre'][:95]}")
    c.drawString(x0 + 6, y - 30, f"Documento: {doc}")
    c.drawString(x0 + 300, y - 16 - baja, f"Fecha de emisión: {fecha}")
    c.drawString(x0 + 300, y - 30 - baja, "Moneda: SOLES")
    if factura:
        c.drawString(x0 + 6, y - 44, "Forma de pago: Contado")
        if cliente.get("direccion"):
            c.drawString(x0 + 6, y - 58, f"Dirección: {cliente['direccion'][:95]}")
        y -= 28

    # Detalle
    y -= 60
    izq = [(x0 + 3, "CÓDIGO"), (x0 + 95, "DESCRIPCIÓN"), (x0 + 280, "U.M."), (x0 + 310, "CANT.")]
    der = [(x0 + 405, "VALOR UNIT."), (x0 + 470, "PRECIO UNIT."), (x1 - 3, "VALOR VENTA")]
    c.setFillColor(AZUL)
    c.rect(x0, y, x1 - x0, 16, fill=1, stroke=0)
    c.setFillColor(white)
    c.setFont("Helvetica-Bold", 8)
    for cx, t in izq:
        c.drawString(cx, y + 5, t)
    for cx, t in der:
        c.drawRightString(cx, y + 5, t)
    c.setFillColor(black)
    c.setFont("Helvetica", 8.5)
    for l in lineas:
        y -= 16
        c.drawString(x0 + 3, y + 4, l["codigo"])
        c.drawString(x0 + 95, y + 4, l["descripcion"][:40])
        c.drawString(x0 + 280, y + 4, "ZZ")
        c.drawString(x0 + 320, y + 4, "1")
        c.drawRightString(x0 + 405, y + 4, _m(l["valor"]))
        c.drawRightString(x0 + 470, y + 4, _m(l["precio"]))
        c.drawRightString(x1 - 3, y + 4, _m(l["valor"]))
    c.line(x0, y - 2, x1, y - 2)

    # Totales
    y -= 30
    c.setFont("Helvetica-Bold", 9)
    c.drawString(x0, y, f"SON: {letras}")
    ty = y - 20
    filas = [("OP. GRAVADA", gravada), ("OP. INAFECTA", 0), ("OP. EXONERADA", 0), ("OP. GRATUITA", 0),
             ("IGV (18%)", igv), ("IMPORTE TOTAL", total)]
    c.roundRect(x1 - 210, ty - 16 * len(filas) + 8, 210, 16 * len(filas) + 4, 5)
    for i, (t, v) in enumerate(filas):
        c.setFont("Helvetica-Bold" if t == "IMPORTE TOTAL" else "Helvetica", 9)
        c.drawString(x1 - 202, ty - 16 * i, t)
        c.drawString(x1 - 90, ty - 16 * i, "S/")
        c.drawRightString(x1 - 8, ty - 16 * i, _m(v))

    # QR y leyenda
    widget = QrCodeWidget(qr)
    bx = widget.getBounds()
    size = 95
    d = Drawing(size, size, transform=[size / (bx[2] - bx[0]), 0, 0, size / (bx[3] - bx[1]), 0, 0])
    d.add(widget)
    renderPDF.draw(d, c, x0 + 205, ty - 90)
    c.setFont("Helvetica", 7.5)
    c.drawString(x0, ty - 10, "Representación impresa de la")
    c.drawString(x0, ty - 20, f"{titulo}.")
    c.drawString(x0, ty - 30, "Consúltala en www.sunat.gob.pe")
    c.drawString(x0, ty - 44, "Hash:")
    c.drawString(x0, ty - 54, hash_[:24])
    c.drawString(x0, ty - 64, hash_[24:])
    if observaciones:
        c.drawString(x0, ty - 120, observaciones[:120])
    c.showPage()
    c.save()
    return buf.getvalue()
