import pytest

import services_boletas as sb
from config import settings


class Resp:
    def __init__(self, status, data):
        self.status_code = status
        self._data = data
        self.text = str(data)

    def json(self):
        return self._data


def breakdown_encima():
    # Productos 30, envio 4, tarifa 3.60, IGV 18% encima de envio+tarifa, comision 1.20, propina 1
    return {
        "total": 30 + 4 + 3.6 + 1.37 + 1 + 1.2,
        "concepts": [
            {"key": "products", "amount": 30},
            {"key": "product_markup", "amount": 0},
            {"key": "delivery", "amount": 4},
            {"key": "multi_store", "amount": 0},
            {"key": "service_fee", "amount": 3.6},
            {"key": "igv", "amount": 1.37},
            {"key": "tip", "amount": 1},
            {"key": "gateway", "amount": 1.2},
        ],
    }


def test_lineas_solo_cobros_de_acme_con_igv_encima():
    lineas = sb.lineas_acme(breakdown_encima())
    assert [l["key"] for l in lineas] == ["delivery", "service_fee", "gateway"]
    # Lo que pago el cliente por los cobros de ACME (sin productos ni propina).
    assert round(sum(l["precio"] for l in lineas), 2) == round(4 + 3.6 + 1.37 + 1.2, 2)
    for l in lineas:
        assert round(l["valor"] + l["igv"], 2) == l["precio"]


def test_lineas_con_igv_incluido():
    b = breakdown_encima()
    b["total"] = 30 + 4 + 3.6 + 1 + 1.2  # el IGV ya va dentro
    lineas = sb.lineas_acme(b)
    assert {l["key"]: l["precio"] for l in lineas} == {"delivery": 4, "service_fee": 3.6, "gateway": 1.2}


def test_condicion_en_productos_va_dentro_de_la_tarifa_de_servicio():
    # Los montos de la boleta B001-9.
    conceptos = [
        {"key": "products", "amount": 8}, {"key": "product_markup", "amount": 1.2},
        {"key": "delivery", "amount": 6}, {"key": "weather", "amount": 3.5},
        {"key": "service_fee", "amount": 0.2}, {"key": "igv", "amount": 1.66},
    ]
    lineas = sb.lineas_acme({"total": 18.9, "concepts": conceptos})
    assert [(l["codigo"], l["precio"]) for l in lineas] == [
        ("DELIVERY-FEE", 6), ("WEATHER-FEE", 3.5), ("SERVICE-FEE", 1.4)]
    # Mismo total, base e IGV que con la linea separada.
    assert round(sum(l["precio"] for l in lineas), 2) == 10.9
    assert round(sum(l["valor"] for l in lineas), 2) == 9.24
    assert round(sum(l["igv"] for l in lineas), 2) == 1.66


def test_condicion_sin_tarifa_de_servicio_y_con_igv_encima():
    conceptos = [
        {"key": "products", "amount": 10}, {"key": "product_markup", "amount": 1.5},
        {"key": "delivery", "amount": 6}, {"key": "igv", "amount": 1.35},
    ]
    lineas = sb.lineas_acme({"total": 18.85, "concepts": conceptos})
    assert [l["descripcion"] for l in lineas] == ["Servicio logístico de envío", "Tarifa de servicio"]
    assert round(sum(l["precio"] for l in lineas), 2) == 8.85


def test_cliente_con_y_sin_dni():
    assert sb._cliente({"dni": "12345678", "full_name": "Ana  Rojas", "email": "a@x.pe"})["tipo"] == "1"
    c = sb._cliente({"full_name": "", "email": "b@x.pe"})
    assert (c["tipo"], c["numero"], c["nombre"]) == ("0", "-", "CLIENTES VARIOS")


def _pfx_de_prueba() -> str:
    import base64
    from datetime import datetime, timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ACME PRUEBA")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(datetime(2026, 1, 1)).not_valid_after(datetime(2030, 1, 1))
            .sign(key, hashes.SHA256()))
    pfx = pkcs12.serialize_key_and_certificates(b"acme", key, cert, None, serialization.BestAvailableEncryption(b"123"))
    return base64.b64encode(pfx).decode()


PFX = _pfx_de_prueba()


def test_monto_en_letras():
    assert sb.sunat.monto_en_letras(3.30) == "TRES Y 30/100 SOLES"
    assert sb.sunat.monto_en_letras(121.05) == "CIENTO VEINTIUNO Y 05/100 SOLES"
    assert sb.sunat.monto_en_letras(1000) == "MIL Y 00/100 SOLES"


def test_xml_firmado_lleva_firma_y_totales():
    lineas = sb.lineas_acme(breakdown_encima())
    root = sb.sunat.armar_boleta_xml(
        sb.sunat.Emisor("20000000001", "ACME SAC", "ACME", "JR X", "090101", "HUANCAVELICA", "HUANCAVELICA", "HUANCAVELICA"),
        "B001", 5, "2026-12-02", "10:00:00", {"tipo": "1", "numero": "12345678", "nombre": "ANA"}, lineas,
    )
    import base64
    key, cert = sb.sunat.cargar_certificado(base64.b64decode(PFX), "123")
    xml, digest = sb.sunat.firmar_xml(root, key, cert)
    texto = xml.decode()
    assert digest and "<ds:Signature Id=\"SIGN-ACME\">" in texto
    assert "<cbc:ID>B001-5</cbc:ID>" in texto and ">03</cbc:InvoiceTypeCode>" in texto
    assert f"<cbc:PayableAmount currencyID=\"PEN\">{sum(l['precio'] for l in lineas):.2f}</cbc:PayableAmount>" in texto


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(settings, "supabase_url", "https://x.supabase.co")
    monkeypatch.setattr(settings, "supabase_service_role_key", "k")
    monkeypatch.setattr(settings, "boletas_activas", True)
    for k, v in {"sunat_ruc": "20000000001", "sunat_razon_social": "ACME PEDIDOS SAC", "sunat_ambiente": "beta",
                 "sunat_certificado_base64": PFX, "sunat_certificado_clave": "123", "smtp_host": "smtp.x",
                 "smtp_user": "u", "smtp_password": "p"}.items():
        monkeypatch.setattr(settings, k, v)
    db = {
        "order": {"id": "11111111-aaaa", "customer_id": "u1", "payment_status": "paid", "igv_rate": 0.18,
                  "pricing_breakdown": breakdown_encima(), "order_group_id": None, "status": "delivered"},
        "grupo": None, "factura": [],
        "payments": [{"id": "p1", "provider": "culqi", "status": "paid", "external_reference": "chr_live_x"}],
        "transacciones": [{"provider_transaction_id": "chr_live_x", "response_json": {"reference_code": "000584526530"}}],
        "boleta": None, "sunat": [], "correos": [], "config": [], "sunat_resp": {"estado": "aceptada", "codigo": 0, "descripcion": "ok", "notas": [], "cdr_b64": "Q0RS"},
    }

    def get(url, headers=None, params=None, timeout=None):
        table = url.rsplit("/", 1)[-1]
        if table == "orders":
            if db["grupo"] is not None and (params or {}).get("order_group_id"):
                return Resp(200, db["grupo"])
            return Resp(200, [db["order"]])
        if table == "payments":
            return Resp(200, db["payments"])
        if table == "profiles":
            return Resp(200, [{"full_name": "Ana Rojas", "email": "ana@x.pe", "dni": "12345678"}])
        if table == "boletas":
            return Resp(200, [db["boleta"]] if db["boleta"] and (params or {}).get("order_id") else [])
        if table == "boletas_config":
            return Resp(200, db["config"])
        if table == "payment_transactions":
            return Resp(200, db["transacciones"])
        if table == "pedido_facturacion":
            return Resp(200, db["factura"])
        raise AssertionError(table)

    def post(url, headers=None, params=None, json=None, timeout=None):
        if url.endswith("/pedido_facturacion"):
            db["factura"] = [json]
            return Resp(201, None)
        assert url.endswith("rpc/reservar_boleta")
        if db["order"]["payment_status"] != "paid":
            return Resp(400, {"message": "no esta pagado"})
        if not db["boleta"]:
            db["boleta"] = {"id": "b1", "order_id": json["p_order_id"], "serie": json["p_serie"], "numero": 7, "status": "pendiente", "attempts": 0}
        return Resp(200, dict(db["boleta"]))

    def patch(url, headers=None, params=None, json=None, timeout=None):
        db["boleta"].update(json)
        return Resp(204, None)

    def enviar(url, usuario, clave, nombre, xml, timeout=30):
        db["sunat"].append((url, usuario, nombre, xml))
        return dict(db["sunat_resp"])

    import services_correo
    from services_boletas_config import limpiar_cache
    limpiar_cache()
    monkeypatch.setattr(sb.requests, "get", get)
    monkeypatch.setattr(sb.requests, "post", post)
    monkeypatch.setattr(sb.requests, "patch", patch)
    monkeypatch.setattr(sb.sunat, "enviar_a_sunat", enviar)
    monkeypatch.setattr(services_correo, "enviar_correo", lambda *a, **k: db["correos"].append(a))
    return db


def test_emite_a_sunat_y_manda_correo(fake):
    fila = sb.emitir_boleta("11111111-aaaa")
    assert fila["status"] == "emitida"
    url, usuario, nombre, xml = fake["sunat"][0]
    assert url == sb.sunat.URL_BETA and usuario == "20000000001MODDATOS"
    assert nombre == "20000000001-03-B001-7"
    assert b'<cbc:ID schemeID="1">12345678</cbc:ID>' in xml
    para, asunto, _, _, adjuntos = fake["correos"][0]
    assert para == "ana@x.pe" and "B001-7" in asunto
    assert [a[0] for a in adjuntos] == ["20000000001-03-B001-7.pdf", "20000000001-03-B001-7.xml"]
    assert adjuntos[0][1].startswith(b"%PDF")
    assert fake["boleta"]["email_sent_at"]


def test_no_emite_ni_manda_dos_veces(fake):
    sb.emitir_boleta("11111111-aaaa")
    sb.emitir_boleta("11111111-aaaa")
    assert len(fake["sunat"]) == 1 and len(fake["correos"]) == 1


def test_reintento_manda_el_mismo_xml(fake):
    fake["sunat_resp"] = {"estado": "error", "codigo": 0, "descripcion": "SUNAT no respondio", "notas": [], "cdr_b64": None}
    assert sb.emitir_boleta("11111111-aaaa")["status"] == "error"
    assert fake["correos"] == []
    fake["sunat_resp"] = {"estado": "rechazada", "codigo": 1033, "descripcion": "registrado previamente", "notas": [], "cdr_b64": None}
    assert sb.emitir_boleta("11111111-aaaa")["status"] == "emitida"
    assert fake["sunat"][0][3] == fake["sunat"][1][3]
    assert len(fake["correos"]) == 1


def test_rechazada_no_se_reintenta(fake):
    fake["sunat_resp"] = {"estado": "rechazada", "codigo": 2800, "descripcion": "mal", "notas": [], "cdr_b64": None}
    assert sb.emitir_boleta("11111111-aaaa")["status"] == "rechazada"
    sb.emitir_boleta("11111111-aaaa")
    assert len(fake["sunat"]) == 1 and fake["correos"] == []


def test_pedido_sin_pagar_no_lleva_boleta(fake):
    fake["order"]["payment_status"] = "pending"
    assert sb.emitir_boleta("11111111-aaaa") is None
    assert fake["sunat"] == [] and fake["boleta"] is None


def test_apagado_no_hace_nada(fake, monkeypatch):
    monkeypatch.setattr(settings, "boletas_activas", False)
    sb.emitir_boleta_si_corresponde("11111111-aaaa")
    assert fake["sunat"] == []


def test_config_del_admin_manda_sobre_el_entorno(fake, monkeypatch):
    from services_boletas_config import limpiar_cache
    monkeypatch.setattr(settings, "sunat_usuario_sol", "BOLETAS1")
    monkeypatch.setattr(settings, "sunat_clave_sol", "x")
    fake["config"] = [{"id": "global", "serie": "B002", "ruc": "20601466377", "ambiente": "produccion",
                       "activas": True, "razon_social": "ACME COURIER S.A.C.", "correo_remitente": "ACME <b@acme.pe>"}]
    limpiar_cache()
    fila = sb.emitir_boleta("11111111-aaaa")
    assert fila["serie"] == "B002"
    url, usuario, nombre, _ = fake["sunat"][0]
    assert url == sb.sunat.URL_PRODUCCION and usuario == "20601466377BOLETAS1"
    assert nombre == "20601466377-03-B002-7"


def test_apagado_desde_el_admin(fake):
    from services_boletas_config import limpiar_cache
    fake["config"] = [{"id": "global", "activas": False}]
    limpiar_cache()
    assert not sb.boletas_configuradas()
    sb.emitir_boleta_si_corresponde("11111111-aaaa")
    assert fake["sunat"] == []


def test_servidor_sin_permiso_no_emite_aunque_el_admin_las_prenda(fake, monkeypatch):
    from services_boletas_config import limpiar_cache
    monkeypatch.setattr(settings, "boletas_activas", False)
    fake["config"] = [{"id": "global", "activas": True}]
    limpiar_cache()
    assert not sb.boletas_configuradas()


def test_reenviar_a_otro_correo_no_cambia_la_boleta(fake):
    sb.emitir_boleta("11111111-aaaa")
    enviado = fake["boleta"]["email_sent_at"]
    r = sb.reenviar_correo("11111111-aaaa", "contador@acme.pe")
    assert r["enviado_a"] == "contador@acme.pe"
    assert fake["correos"][-1][0] == "contador@acme.pe"
    assert fake["boleta"]["email_sent_at"] == enviado


def test_archivos_de_la_boleta(fake):
    sb.emitir_boleta("11111111-aaaa")
    nombre, pdf, mime = sb.archivo_de_pedido("11111111-aaaa", "pdf")
    assert nombre.endswith(".pdf") and pdf.startswith(b"%PDF") and mime == "application/pdf"
    nombre, cdr, _ = sb.archivo_de_pedido("11111111-aaaa", "cdr")
    assert nombre.startswith("R-") and cdr == b"CDR"


def test_validacion_de_config():
    from services_boletas_config import ConfigError, validar
    assert validar({"serie": "b003", "activas": 1, "otro": 5}) == {"serie": "B003", "activas": True}
    for malo in ({"serie": "F001"}, {"ambiente": "real"}, {"ruc": "123"}, {"razon_social": ""}):
        with pytest.raises(ConfigError):
            validar(malo)


def test_vacio_guardado_en_el_admin_no_vuelve_al_entorno(fake, monkeypatch):
    from services_boletas_config import cargar_config, limpiar_cache
    monkeypatch.setattr(settings, "boletas_desde", "2026-01-01")
    fake["config"] = [{"id": "global", "nota_correo": "", "desde": None, "serie": None}]
    limpiar_cache()
    c = cargar_config()
    assert c["nota_correo"] == "" and c["desde"] is None and c["serie"] == settings.boleta_serie


def test_boleta_vieja_conserva_el_emisor_con_el_que_se_firmo(fake):
    from services_boletas_config import limpiar_cache
    sb.emitir_boleta("11111111-aaaa")
    fake["config"] = [{"id": "global", "ruc": "20999999999", "razon_social": "OTRA SAC"}]
    limpiar_cache()
    nombre, _, _ = sb.archivo_de_pedido("11111111-aaaa", "pdf")
    assert nombre == "20000000001-03-B001-7.pdf"
    assert sb.emisor_de_xml(fake["boleta"]["xml_firmado"]).razon_social == "ACME PEDIDOS SAC"


def test_servidor_apagado_no_consulta_la_config(fake, monkeypatch):
    import services_boletas_config as cfg
    monkeypatch.setattr(settings, "boletas_activas", False)
    monkeypatch.setattr(cfg, "cargar_config", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no debe leer")))
    monkeypatch.setattr(sb, "cargar_config", cfg.cargar_config)
    assert sb.boletas_configuradas() is False


def test_sin_certificado_pide_la_boleta_al_otro_servidor(fake, monkeypatch):
    monkeypatch.setattr(settings, "sunat_certificado_base64", "")
    monkeypatch.setattr(settings, "boletas_remoto_url", "https://boletas.test")
    monkeypatch.setattr(settings, "boletas_remoto_secreto", "s3")
    llamadas = []

    def post(url, headers=None, params=None, json=None, timeout=None):
        llamadas.append((url, headers))
        return Resp(200, {"status": "emitida"})

    monkeypatch.setattr(sb.requests, "post", post)
    sb.emitir_boleta_si_corresponde("11111111-aaaa")
    assert llamadas == [("https://boletas.test/api/boletas/emitir/11111111-aaaa", {"Authorization": "Bearer s3"})]
    assert fake["sunat"] == []


def test_el_otro_servidor_caido_no_rompe_el_pago(fake, monkeypatch):
    monkeypatch.setattr(settings, "sunat_certificado_base64", "")
    monkeypatch.setattr(settings, "boletas_remoto_url", "https://boletas.test")
    monkeypatch.setattr(settings, "boletas_remoto_secreto", "s3")

    def post(*a, **k):
        raise ConnectionError("caido")

    monkeypatch.setattr(sb.requests, "post", post)
    sb.emitir_boleta_si_corresponde("11111111-aaaa")  # no lanza


def test_endpoint_para_el_otro_servidor_pide_secreto(fake, monkeypatch):
    from fastapi.testclient import TestClient
    import main
    monkeypatch.setattr(settings, "cron_secret", "abc")
    c = TestClient(main.app)
    assert c.post("/api/boletas/emitir/11111111-aaaa").status_code == 401
    r = c.post("/api/boletas/emitir/11111111-aaaa", headers={"Authorization": "Bearer abc"})
    assert r.status_code == 200 and r.json()["status"] == "emitida"


def test_correo_dice_por_que_pasarela_pago(fake):
    fake["order"]["pricing_breakdown"] = {**breakdown_encima(), "gateway": {"key": "culqi_yape", "provider": "culqi"}}
    sb.emitir_boleta("11111111-aaaa")
    _, _, texto, html, _ = fake["correos"][0]
    assert "Pagaste con Yape por Culqi (referencia 000584526530)" in texto
    assert "<b>Yape por Culqi</b>" in html


def test_pasarela_yape_directo_e_izipay(fake):
    fake["payments"] = [{"id": "p2", "provider": "yape_propio", "status": "paid", "external_reference": "ses_1"}]
    fake["transacciones"] = []
    assert sb.pasarela_del_pedido("11111111-aaaa") == ("Yape directo (al número de ACME)", "ses_1")
    fake["payments"] = [{"id": "p3", "provider": "izipay", "status": "paid", "external_reference": "ord_9"}]
    fake["transacciones"] = [{"provider_transaction_id": "ref-devolucion", "response_json": None, "transaction_type": "refund"},
                             {"provider_transaction_id": "uuid-izi", "response_json": None, "transaction_type": "charge"}]
    assert sb.pasarela_del_pedido("11111111-aaaa") == ("Izipay", "uuid-izi")


# --- La boleta sale al final del flujo (pedido entregado) ---

def test_no_sale_hasta_entregar(fake):
    fake["order"]["status"] = "on_the_way"
    assert sb.emitir_boleta("11111111-aaaa") is None
    assert fake["sunat"] == [] and fake["boleta"] is None
    fake["order"]["status"] = "delivered"
    assert sb.emitir_boleta("11111111-aaaa")["status"] == "emitida"


def test_momento_pago_sale_sin_entregar(fake):
    fake["order"]["status"] = "confirmed"
    fake["config"] = [{"id": "global", "momento": "pago"}]
    assert sb.emitir_boleta("11111111-aaaa")["status"] == "emitida"


def test_admin_la_emite_sin_esperar(fake):
    fake["order"]["status"] = "on_the_way"
    assert sb.emitir_boleta("11111111-aaaa", sin_esperar_entrega=True)["status"] == "emitida"


def test_varios_locales_espera_a_que_terminen_todos(fake):
    fake["order"]["order_group_id"] = "g1"
    fake["grupo"] = [{"status": "delivered"}, {"status": "on_the_way"}]
    assert sb.emitir_boleta("11111111-aaaa") is None
    fake["grupo"] = [{"status": "delivered"}, {"status": "cancelled"}]
    assert sb.emitir_boleta("11111111-aaaa")["status"] == "emitida"


def test_correo_dice_la_pasarela(fake):
    fake["payments"] = [{"provider": "culqi", "status": "failed"}, {"provider": "yape_propio", "status": "paid"}]
    fake["boleta"] = None
    sb.emitir_boleta("11111111-aaaa")
    fake["boleta"]["order_id"] = "11111111-aaaa"
    fake["boleta"]["email_sent_at"] = None
    assert sb._enviar_correo(fake["boleta"])["email_sent_at"]
    _, _, texto, html, _ = fake["correos"][-1]
    assert "Pagaste con Yape directo (al número de ACME)." in texto
    assert "Pagaste con <b>Yape directo (al número de ACME)</b>." in html


def test_aviso_de_entrega_emite_una_vez(fake):
    from fastapi.testclient import TestClient
    from main import app

    c = TestClient(app)
    assert c.post("/api/boletas/pedido-entregado/11111111-aaaa").json() == {"status": "ok"}
    assert fake["boleta"]["status"] == "emitida"
    assert c.post("/api/boletas/pedido-entregado/11111111-aaaa").json() == {"status": "ya_tiene"}
    assert len(fake["sunat"]) == 1
    assert c.post("/api/boletas/pedido-entregado/x;drop").status_code in (400, 404)


def test_momento_invalido():
    from services_boletas_config import ConfigError, validar
    with pytest.raises(ConfigError):
        validar({"momento": "manana"})


def test_endpoint_remoto_forzar_no_espera_la_entrega(fake, monkeypatch):
    from fastapi.testclient import TestClient
    import main
    monkeypatch.setattr(settings, "cron_secret", "abc")
    fake["order"]["status"] = "on_the_way"
    c = TestClient(main.app)
    h = {"Authorization": "Bearer abc"}
    assert c.post("/api/boletas/emitir/11111111-aaaa", headers=h).json() == {"status": "no_corresponde"}
    assert c.post("/api/boletas/emitir/11111111-aaaa?forzar=true", headers=h).json()["status"] == "emitida"


def test_pendientes_solo_busca_entregados_y_no_gasta_la_tanda(fake, monkeypatch):
    pedidos = []
    real_get = sb.requests.get

    def get(url, headers=None, params=None, timeout=None):
        if url.endswith("/orders") and (params or {}).get("payment_status"):
            pedidos.append(dict(params))
            return type(real_get(url, headers, params, timeout))(200, [{"id": f"o{i}"} for i in range(5)])
        return real_get(url, headers, params, timeout)

    monkeypatch.setattr(sb.requests, "get", get)
    vistos = []
    monkeypatch.setattr(sb, "emitir_boleta", lambda oid, **k: vistos.append(oid) or (None if oid != "o4" else {"status": "emitida"}))
    r = sb.emitir_pendientes(limite=1)
    assert pedidos[0]["or"] == "(status.eq.delivered,order_group_id.not.is.null)"
    assert vistos == ["o0", "o1", "o2", "o3", "o4"] and r["emitidas"] == 1 and r["omitidos"] == 4


def test_pedido_cancelado_no_va_a_sunat_ni_al_cliente(fake):
    fake["sunat_resp"] = {"estado": "error", "codigo": 140, "descripcion": "en proceso", "notas": [], "cdr_b64": None}
    sb.emitir_boleta("11111111-aaaa")
    assert fake["boleta"]["status"] == "error" and len(fake["sunat"]) == 1
    fake["order"]["status"] = "cancelled"  # pagado, pero cancelado y devuelto a mano
    fila = sb.emitir_boleta("11111111-aaaa", sin_esperar_entrega=True)
    assert fila["status"] == "anulada" and "cancelado" in fila["error"]
    sb.emitir_pendientes()
    assert len(fake["sunat"]) == 1 and fake["correos"] == []


def test_pedido_reembolsado_sin_boleta_no_emite(fake):
    fake["order"]["payment_status"] = "refunded"
    assert sb.emitir_boleta("11111111-aaaa", sin_esperar_entrega=True) is None
    assert fake["sunat"] == [] and fake["correos"] == []


def test_boleta_aceptada_de_pedido_cancelado_no_manda_correo(fake):
    fake["boleta"] = {"id": "b1", "order_id": "11111111-aaaa", "serie": "B001", "numero": 7, "status": "emitida",
                      "attempts": 1, "email_sent_at": None}
    fake["order"]["status"] = "cancelled"
    fila = sb.emitir_boleta("11111111-aaaa", sin_esperar_entrega=True)
    assert fila["status"] == "emitida" and fake["correos"] == [] and fake["sunat"] == []
