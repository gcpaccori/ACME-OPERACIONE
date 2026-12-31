import pytest

import services_boletas as sb
import services_facturas as sf
from config import settings
from tests.test_boletas import PFX, Resp, fake  # noqa: F401 (fixture)

RUC = "20601466377"
PEDIDO = "11111111-aaaa"
DATOS = {"ruc": RUC, "razon_social": "COMERCIAL A & B S.A.C.", "direccion": "JR. LIMA 123"}


@pytest.fixture
def admin(monkeypatch):
    import routes_boletas
    from fastapi.testclient import TestClient
    from main import app

    monkeypatch.setattr(routes_boletas, "_verificar_admin", lambda *_: "admin")
    return TestClient(app)


def test_ruc_revisa_el_digito_verificador():
    assert sf.ruc_valido(RUC) and sf.ruc_valido("20100070970")
    assert not sf.ruc_valido("20601466378") and not sf.ruc_valido("12345678901") and not sf.ruc_valido("2060146637")


def test_pedido_con_ruc_saca_factura(fake):
    fake["factura"] = [DATOS]
    fila = sb.emitir_boleta(PEDIDO)
    assert fila["status"] == "emitida" and fila["serie"] == "F001"
    assert (fila["customer_doc_type"], fila["customer_doc_number"]) == ("6", RUC)
    _, _, nombre, xml = fake["sunat"][0]
    texto = xml.decode()
    assert nombre == "20000000001-01-F001-7"
    assert '<cbc:InvoiceTypeCode listID="0101">01<' in texto
    assert f'<cbc:ID schemeID="6">{RUC}</cbc:ID>' in texto
    assert "<cbc:ID>FormaPago</cbc:ID><cbc:PaymentMeansID>Contado</cbc:PaymentMeansID>" in texto
    para, asunto, cuerpo, html, adjuntos = fake["correos"][0]
    assert para == "ana@x.pe" and "factura electrónica F001-7" in asunto and "tu factura" in cuerpo
    assert "A &amp; B" in html
    assert adjuntos[0][0] == "20000000001-01-F001-7.pdf"
    assert sb._direccion_cliente(fake["boleta"]["xml_firmado"]) == "JR. LIMA 123"


def test_sin_ruc_sigue_saliendo_boleta_sin_forma_de_pago(fake):
    sb.emitir_boleta(PEDIDO)
    _, _, nombre, xml = fake["sunat"][0]
    assert nombre == "20000000001-03-B001-7" and b"FormaPago" not in xml


def test_si_ya_habia_numero_de_boleta_no_se_mezcla_con_el_ruc(fake):
    fake["boleta"] = {"id": "b1", "order_id": PEDIDO, "serie": "B001", "numero": 7, "status": "pendiente", "attempts": 0}
    fake["factura"] = [DATOS]
    sb.emitir_boleta(PEDIDO)
    assert fake["sunat"][0][2] == "20000000001-03-B001-7" and b'schemeID="1">12345678' in fake["sunat"][0][3]


def test_si_no_se_puede_leer_el_ruc_no_sale_boleta(fake, monkeypatch):
    real = sb.requests.get
    monkeypatch.setattr(sb.requests, "get", lambda url, **k: Resp(500, "caido") if "facturacion" in url else real(url, **k))
    with pytest.raises(sf.FacturaError):
        sb.emitir_boleta(PEDIDO)
    assert fake["boleta"] is None and fake["sunat"] == []


def test_base_sin_la_migracion_sigue_con_boletas(fake, monkeypatch):
    real = sb.requests.get
    monkeypatch.setattr(sb.requests, "get",
                        lambda url, **k: Resp(404, {"code": "PGRST205"}) if "facturacion" in url else real(url, **k))
    assert sb.emitir_boleta(PEDIDO)["serie"] == "B001"


def test_admin_factura_pedido_entregado_sale_ahora(fake, admin):
    r = admin.post("/api/admin/boletas/factura", json={"pedido": "#1158", **DATOS})
    assert r.status_code == 200 and r.json()["status"] == "emitida" and r.json()["serie"] == "F001"
    otra = admin.post("/api/admin/boletas/factura", json={"pedido": "1158", **DATOS})
    assert otra.status_code == 400 and "F001-7" in otra.json()["detail"]


def test_admin_factura_pedido_en_camino_queda_programada(fake, admin):
    fake["order"]["status"] = "on_the_way"
    r = admin.post("/api/admin/boletas/factura", json={"pedido": "1158", **DATOS})
    assert r.json()["status"] == "programada" and fake["sunat"] == [] and fake["factura"][0]["ruc"] == RUC
    fake["order"]["status"] = "delivered"
    assert sb.emitir_boleta(PEDIDO)["serie"] == "F001"


def test_admin_rechaza_ruc_malo_y_pedido_cancelado(fake, admin):
    assert admin.post("/api/admin/boletas/factura", json={"pedido": "1", **DATOS, "ruc": "20601466378"}).status_code == 400
    fake["order"]["status"] = "cancelled"
    assert admin.post("/api/admin/boletas/factura", json={"pedido": "1", **DATOS}).status_code == 400
    assert fake["factura"] == []


def test_disponibles_solo_si_el_admin_las_prende(fake):
    from services_boletas_config import limpiar_cache
    assert not sf.facturas_disponibles()
    fake["config"] = [{"activas": True, "facturas_activas": True, "serie_factura": "F002"}]
    limpiar_cache()
    assert sf.facturas_disponibles()
    fake["factura"] = [DATOS]
    assert sb.emitir_boleta(PEDIDO)["serie"] == "F002"


def test_compra_con_ruc_y_facturas_apagadas_se_rechaza(monkeypatch):
    from models import DatosFactura
    monkeypatch.setattr(sf, "facturas_disponibles", lambda: False)
    assert sf.revisar_pedido_de_factura(None) is None
    with pytest.raises(sf.FacturaError):
        sf.revisar_pedido_de_factura(DatosFactura(**DATOS))


def test_crear_pedido_guarda_el_ruc_antes_de_gastar_la_cotizacion(monkeypatch):
    import services_courier_orders as so
    monkeypatch.setattr(settings, "supabase_url", "https://x.supabase.co")
    monkeypatch.setattr(settings, "supabase_service_role_key", "k")
    pasos = []
    s = so.SupabaseOrderService()

    def request(method, table, **k):
        pasos.append((method, table))
        return [{"id": "s1", "merchant_id": "m1"}] if table == "merchant_branches" else [k.get("json")]

    monkeypatch.setattr(s, "_request", request)
    monkeypatch.setattr(so, "guardar_datos", lambda oid, d: pasos.append(("RUC", oid, d["ruc"])))
    r = s.create_order_from_quote({"id": "q1", "branch_id": "s1", "total": 10}, {"factura": DATOS}, "u1")
    assert ("RUC", r["order_id"], RUC) in pasos
    assert pasos.index(("RUC", r["order_id"], RUC)) < pasos.index(("PATCH", "order_quotes"))


def test_si_no_se_guarda_el_ruc_no_queda_un_pedido_a_medias(monkeypatch):
    import services_courier_orders as so
    monkeypatch.setattr(settings, "supabase_url", "https://x.supabase.co")
    monkeypatch.setattr(settings, "supabase_service_role_key", "k")
    pasos = []
    s = so.SupabaseOrderService()

    def request(method, table, **k):
        pasos.append((method, table))
        return [{"id": "s1", "merchant_id": "m1"}] if table == "merchant_branches" else [k.get("json")]

    def falla(*_):
        raise sf.FacturaError("sin tabla")

    monkeypatch.setattr(s, "_request", request)
    monkeypatch.setattr(so, "guardar_datos", falla)
    items = [{"branch_id": "s1", "line_total": 5}, {"branch_id": "s2", "line_total": 5}]
    with pytest.raises(so.SupabaseOrderError):
        s.create_order_from_quote({"id": "q1", "branch_id": "s1", "total": 10, "items_snapshot": items}, {"factura": DATOS}, "u1")
    assert pasos[-2:] == [("DELETE", "orders"), ("DELETE", "order_groups")]
    assert ("PATCH", "order_quotes") not in pasos
