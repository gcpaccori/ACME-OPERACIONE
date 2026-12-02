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


def test_cliente_con_y_sin_dni():
    assert sb._cliente({"dni": "12345678", "full_name": "Ana  Rojas", "email": "a@x.pe"})["tipo"] == "1"
    c = sb._cliente({"full_name": "", "email": "b@x.pe"})
    assert (c["tipo"], c["numero"], c["nombre"]) == ("-", "-", "CLIENTES VARIOS")


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(settings, "supabase_url", "https://x.supabase.co")
    monkeypatch.setattr(settings, "supabase_service_role_key", "k")
    monkeypatch.setattr(settings, "boletas_activas", True)
    monkeypatch.setattr(settings, "nubefact_ruta", "https://api.nubefact.com/api/v1/abc")
    monkeypatch.setattr(settings, "nubefact_token", "t")
    db = {
        "order": {"id": "11111111-aaaa", "customer_id": "u1", "payment_status": "paid", "igv_rate": 0.18,
                  "pricing_breakdown": breakdown_encima(), "order_group_id": None},
        "boleta": None, "nubefact": [], "patches": [],
    }

    def get(url, headers=None, params=None, timeout=None):
        table = url.rsplit("/", 1)[-1]
        if table == "orders":
            return Resp(200, [db["order"]])
        if table == "profiles":
            return Resp(200, [{"full_name": "Ana Rojas", "email": "ana@x.pe", "dni": "12345678"}])
        if table == "boletas":
            return Resp(200, [])
        raise AssertionError(table)

    def post(url, headers=None, params=None, json=None, timeout=None):
        if url.endswith("rpc/reservar_boleta"):
            if db["order"]["payment_status"] != "paid":
                return Resp(400, {"message": "no esta pagado"})
            if not db["boleta"]:
                db["boleta"] = {"id": "b1", "serie": json["p_serie"], "numero": 7, "status": "pendiente", "attempts": 0}
            return Resp(200, db["boleta"])
        db["nubefact"].append((headers, json))
        return Resp(200, {"enlace": "https://nf/x", "enlace_del_pdf": "https://nf/x.pdf", "aceptada_por_sunat": True})

    def patch(url, headers=None, params=None, json=None, timeout=None):
        db["patches"].append(json)
        db["boleta"].update(json)
        return Resp(204, None)

    monkeypatch.setattr(sb.requests, "get", get)
    monkeypatch.setattr(sb.requests, "post", post)
    monkeypatch.setattr(sb.requests, "patch", patch)
    return db


def test_emite_y_manda_al_correo(fake):
    fila = sb.emitir_boleta("11111111-aaaa")
    assert fila["status"] == "emitida"
    headers, payload = fake["nubefact"][0]
    assert headers["Authorization"] == 'Token token="t"'
    assert payload["tipo_de_comprobante"] == 2 and payload["serie"] == "B001" and payload["numero"] == 7
    assert payload["cliente_email"] == "ana@x.pe" and payload["enviar_automaticamente_al_cliente"] is True
    assert payload["cliente_tipo_de_documento"] == "1"
    assert payload["total"] == round(payload["total_gravada"] + payload["total_igv"], 2)
    assert payload["total"] == round(4 + 3.6 + 1.37 + 1.2, 2)


def test_no_emite_dos_veces(fake):
    sb.emitir_boleta("11111111-aaaa")
    sb.emitir_boleta("11111111-aaaa")
    assert len(fake["nubefact"]) == 1


def test_pedido_sin_pagar_no_lleva_boleta(fake):
    fake["order"]["payment_status"] = "pending"
    assert sb.emitir_boleta("11111111-aaaa") is None
    assert fake["nubefact"] == [] and fake["boleta"] is None


def test_apagado_no_hace_nada(fake, monkeypatch):
    monkeypatch.setattr(settings, "boletas_activas", False)
    sb.emitir_boleta_si_corresponde("11111111-aaaa")
    assert fake["nubefact"] == []
