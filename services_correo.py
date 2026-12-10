"""Correo de salida (SMTP) para mandar la boleta al comprador."""
from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage

from config import settings


def correo_configurado() -> bool:
    return bool(settings.smtp_host and settings.smtp_user and settings.smtp_password)


def enviar_correo(
    para: str, asunto: str, texto: str, html: str, adjuntos: list[tuple[str, bytes, str]],
    remitente: str | None = None, responder_a: str | None = None,
) -> None:
    """adjuntos: [(nombre, contenido, mime)]. Lanza excepcion si no se pudo enviar."""
    msg = EmailMessage()
    msg["From"] = remitente or settings.correo_remitente or settings.smtp_user
    msg["To"] = para
    msg["Subject"] = asunto
    responder = responder_a or settings.correo_responder_a
    if responder:
        msg["Reply-To"] = responder
    msg.set_content(texto)
    msg.add_alternative(html, subtype="html")
    for nombre, contenido, mime in adjuntos:
        main, _, sub = mime.partition("/")
        msg.add_attachment(contenido, maintype=main, subtype=sub, filename=nombre)
    ctx = ssl.create_default_context()
    if int(settings.smtp_port) == 465:
        with smtplib.SMTP_SSL(settings.smtp_host, 465, context=ctx, timeout=20) as s:
            s.login(settings.smtp_user, settings.smtp_password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(settings.smtp_host, int(settings.smtp_port), timeout=20) as s:
            s.starttls(context=ctx)
            s.login(settings.smtp_user, settings.smtp_password)
            s.send_message(msg)
