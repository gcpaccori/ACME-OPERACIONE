"""Propinas despues de la entrega (/api/courier/payments/tip/*). Sin red ni Supabase."""
from __future__ import annotations

import hashlib
import hmac
import json
import sys
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

import routes_courier_payments  # noqa: E402
import routes_courier_tips  # noqa: E402
import routes_webhooks  # noqa: E402
import services_courier_tips  # noqa: E402
import services_culqi  # noqa: E402
import services_pagos_pausa  # noqa: E402
import services_yape_propio  # noqa: E402
from config import settings  # noqa: E402
from main import app  # noqa: E402
from services_courier_payments import SupabaseCourierError  # noqa: E402
from services_courier_quote import calculate_payment_processing_fee  # noqa: E402

ORDER_ID = "6f1c2a0e-1111-4c4c-9999-0000000000aa"
DRIVER_ID = "d1d1d1d1-1111-4c4c-9999-000000000001"
SECRETO = "secreto-webhook"
AUTH = {"Authorization": "Bearer token-cliente"}


class FakeSupabase:
    """order_tips y orders en memoria, con las mismas reglas que la base."""

    def __init__(self):
        self.order = {
            "id": ORDER_ID, "order_code": "A1", "customer_id": "user-1", "total": 40.0, "status": "delivered",
            "payment_status": "paid", "tip_amount": 0, "current_driver_id": DRIVER_ID, "is_settled": False,
        }
        self.tips: dict[str, dict] = {}
        self.credit_fails = 0

    def get_order(self, order_id, token=None):
        if order_id != ORDER_ID:
            raise SupabaseCourierError("Pedido courier no encontrado en Supabase.")
        return dict(self.order)

    def get_profile(self, *a, **k):
        return {"email": "cliente@acme.pe", "full_name": "Cliente Uno", "phone": "987654321"}

    def get_live_tip(self, order_id):
        vivas = [t for t in self.tips.values() if t["order_id"] == order_id and t["status"] in ("pendiente", "pagada")]
        return dict(vivas[-1]) if vivas else None

    def get_tip(self, tip_id):
        t = self.tips.get(tip_id)
        return dict(t) if t else None

    def find_tip_by_reference(self, ref):
        for t in self.tips.values():
            if t.get("external_reference") == ref:
                return dict(t)
        return None

    def insert_tip(self, data):
        if self.get_live_tip(data["order_id"]):
            raise SupabaseCourierError('duplicate key value violates unique constraint "order_tips_una_por_pedido"')
        tip = {"id": str(uuid.uuid4()), "status": "pendiente", "external_reference": None,
               "provider_transaction_id": None, "paid_at": None, "nota": None, **data}
        self.tips[tip["id"]] = tip
        return dict(tip)

    def update_tip(self, tip_id, data, *, only_status=None):
        t = self.tips.get(tip_id)
        if not t or (only_status and t["status"] not in only_status):
            return []
        nuevo = {**t, **data}
        if nuevo["status"] in ("pendiente", "pagada") and t["status"] not in ("pendiente", "pagada"):
            otra = self.get_live_tip(t["order_id"])
            if otra and otra["id"] != tip_id:
                raise SupabaseCourierError('duplicate key value violates unique constraint "order_tips_una_por_pedido"')
        t.update(nuevo)
        return [dict(t)]

    def credit_order_tip(self, order_id, amount):
        if self.credit_fails:
            self.credit_fails -= 1
            raise SupabaseCourierError("Supabase orders devolvio 503")
        if float(self.order["tip_amount"]) != 0:
            return False
        self.order["tip_amount"] = round(float(amount), 2)
        return True

    def get_order_tip_state(self, order_id):
        return {k: self.order[k] for k in ("id", "tip_amount", "is_settled", "current_driver_id")}


class FakeCulqi:
    def __init__(self):
        self.ordenes: dict[str, dict] = {}
        self.cargos = []
        self.cargo_exito = True

    def crear_orden_checkout(self, pedido_id, monto, email, nombre, telefono, descripcion):
        oid = f"ord_{len(self.ordenes) + 1}"
        self.ordenes[oid] = {"id": oid, "amount": monto, "state": "created", "metadata": {"pedido_id": pedido_id},
                             "expiration_date": int(time.time()) + 86400}
        return {"exito": True, "order_id": oid, "monto_centimos": monto}

    def obtener_orden(self, oid):
        o = self.ordenes.get(oid)
        if not o:
            return {"exito": False, "culqi_status": 404}
        return {"exito": True, "order_id": oid, "estado": o["state"], "monto_centimos": o["amount"],
                "expiration_date": o["expiration_date"], "respuesta_completa": dict(o)}

    def procesar_pago(self, token, monto, email, descripcion, referencia):
        self.cargos.append({"monto": monto, "referencia": referencia})
        if not self.cargo_exito:
            return {"exito": False, "transaccion_id": None, "mensaje": "Tarjeta rechazada"}
        return {"exito": True, "transaccion_id": f"chr_{len(self.cargos)}", "mensaje": "ok"}


@pytest.fixture()
def entorno(monkeypatch):
    fake = FakeSupabase()
    culqi = FakeCulqi()
    sesiones: dict[str, dict] = {}
    for mod in (routes_courier_tips, routes_webhooks):
        monkeypatch.setattr(mod, "SupabaseCourierPayments", lambda: fake)
    monkeypatch.setattr(routes_courier_payments, "verify_supabase_user", lambda token: "user-1")
    monkeypatch.setattr(routes_courier_tips, "culqi_service", culqi)
    monkeypatch.setattr(routes_courier_tips, "culqi_configured", lambda: True)
    monkeypatch.setattr(services_culqi, "CulqiService", lambda: culqi)
    monkeypatch.setattr(routes_webhooks, "CulqiService", lambda: culqi)
    monkeypatch.setattr(settings, "yape_propio_url", "https://yape.acme.test")
    monkeypatch.setattr(settings, "yape_propio_api_key", "clave")
    monkeypatch.setattr(settings, "yape_propio_webhook_secreto", SECRETO)
    monkeypatch.setattr(settings, "yape_propio_max_centimos", 0)

    def abrir_sesion(referencia, cliente_id, monto_centimos, **k):
        sid = f"ses-{referencia}"
        sesiones[sid] = {"sesion_id": sid, "referencia": referencia, "monto_centimos": monto_centimos + 1,
                         "monto_base_centimos": monto_centimos, "estado": "abierta"}
        return dict(sesiones[sid])

    monkeypatch.setattr(services_yape_propio, "abrir_sesion", abrir_sesion)
    monkeypatch.setattr(services_yape_propio, "ver_sesion", lambda sid: dict(sesiones.get(sid, {})))
    monkeypatch.setattr(services_yape_propio, "cancelar_sesion",
                        lambda sid: sesiones[sid].update(estado="cancelada") or {})
    return type("E", (), {"db": fake, "culqi": culqi, "sesiones": sesiones, "client": TestClient(app)})


def abrir(e, monto=10.0, metodo="yape_directo"):
    return e.client.post("/api/courier/payments/tip/order", headers=AUTH,
                         json={"order_id": ORDER_ID, "monto": monto, "payment_method": metodo})


def firmar(cuerpo: bytes) -> dict[str, str]:
    ts = str(int(time.time()))
    firma = hmac.new(SECRETO.encode(), ts.encode() + b"." + cuerpo, hashlib.sha256).hexdigest()
    return {"X-Yape-Timestamp": ts, "X-Yape-Firma": firma, "Content-Type": "application/json"}


def aviso_yape(e, tip_id: str, monto_base: int):
    cuerpo = json.dumps({"evento": "yape.sesion_pagada", "sesion_id": f"ses-{tip_id}", "referencia": tip_id,
                         "monto_centimos": monto_base + 1, "monto_base_centimos": monto_base}).encode()
    return e.client.post("/api/webhooks/yape-propio", content=cuerpo, headers=firmar(cuerpo))


# ---------------------------------------------------------------------------


def test_yape_directo_cobra_propina_mas_comision_y_acredita_sin_tocar_el_total(entorno):
    r = abrir(entorno, 10.0)
    assert r.status_code == 200, r.text
    body = r.json()
    comision = calculate_payment_processing_fee(10.0, "yape_directo")["fee"]
    assert body["provider"] == "yape_propio" and body["propina"] == 10.0 and body["comision"] == comision > 0
    tip = entorno.db.tips[body["tip_id"]]
    assert tip["external_reference"] == body["order_id"] == f"ses-{body['tip_id']}"
    assert tip["driver_id"] == DRIVER_ID and tip["status"] == "pendiente"
    # La sesion se abre con el id de la propina y por propina + comision.
    assert entorno.sesiones[body["order_id"]]["monto_base_centimos"] == 1000 + round(comision * 100)

    r = aviso_yape(entorno, body["tip_id"], 1000 + round(comision * 100))
    assert r.status_code == 200, r.text
    assert tip["status"] == "pagada" and tip["paid_at"]
    assert entorno.db.order["tip_amount"] == 10.0  # sin la comision
    assert entorno.db.order["total"] == 40.0 and entorno.db.order["payment_status"] == "paid"

    # Un aviso repetido no la suma otra vez.
    assert aviso_yape(entorno, body["tip_id"], 1000 + round(comision * 100)).status_code == 200
    assert entorno.db.order["tip_amount"] == 10.0
    # Y ya no se ofrece otra.
    assert abrir(entorno, 5.0).status_code == 409


def test_aviso_con_otro_monto_no_aplica(entorno):
    body = abrir(entorno, 10.0).json()
    assert aviso_yape(entorno, body["tip_id"], 1000).status_code == 409
    assert entorno.db.tips[body["tip_id"]]["status"] == "pendiente"
    assert entorno.db.order["tip_amount"] == 0


def test_reglas_del_pedido(entorno):
    entorno.db.order["status"] = "on_the_way"
    assert abrir(entorno).status_code == 409
    entorno.db.order.update(status="delivered", tip_amount=3.0)
    assert abrir(entorno).status_code == 409
    entorno.db.order.update(tip_amount=0, is_settled=True)
    assert abrir(entorno).status_code == 409
    entorno.db.order["is_settled"] = False
    entorno.db.order["customer_id"] = "otro"
    assert abrir(entorno).status_code == 403
    entorno.db.order["customer_id"] = "user-1"
    assert entorno.client.post("/api/courier/payments/tip/order",
                               json={"order_id": ORDER_ID, "monto": 5, "payment_method": "yape"}).status_code == 401


def test_limites(entorno):
    assert abrir(entorno, 5.0, "yape").status_code == 400  # minimo S/ 6 por Culqi
    assert abrir(entorno, 5.0, "card").status_code == 400
    assert abrir(entorno, 0.5, "yape_directo").status_code == 400  # minimo S/ 1 por Yape directo
    assert abrir(entorno, 100.5, "yape_directo").status_code == 422  # maximo S/ 100
    assert abrir(entorno, 1.0, "yape_directo").status_code == 200


def test_respeta_la_pausa_de_pagos_al_abrir(entorno, monkeypatch):
    services_pagos_pausa._cache.update(t=0.0, valor=None)
    monkeypatch.setattr(services_pagos_pausa, "_leer", lambda clave=None: {"pausado": True, "mensaje": "Pausado"})
    assert abrir(entorno).status_code == 503


def test_tarjeta_por_culqi_es_idempotente(entorno):
    body = abrir(entorno, 8.0, "card").json()
    comision = calculate_payment_processing_fee(8.0, "card", provider="culqi")["fee"]
    total = 800 + round(comision * 100)
    assert body["provider"] == "culqi" and body["monto_centimos"] == total
    orden = entorno.culqi.ordenes[body["order_id"]]
    assert orden["metadata"]["pedido_id"] == f"propina-{body['tip_id']}" and orden["amount"] == total

    cobro = {"order_id": ORDER_ID, "tip_id": body["tip_id"], "token": "tkn_1"}
    r = entorno.client.post("/api/courier/payments/tip/charge", headers=AUTH, json=cobro)
    assert r.status_code == 200 and r.json()["exito"] and r.json()["status"] == "pagada"
    assert entorno.culqi.cargos == [{"monto": total, "referencia": f"propina-{body['tip_id']}"}]
    assert entorno.db.order["tip_amount"] == 8.0

    r = entorno.client.post("/api/courier/payments/tip/charge", headers=AUTH, json=cobro)
    assert r.json()["exito"] and len(entorno.culqi.cargos) == 1
    assert entorno.db.order["tip_amount"] == 8.0


def test_tarjeta_rechazada_queda_pendiente(entorno):
    body = abrir(entorno, 8.0, "card").json()
    entorno.culqi.cargo_exito = False
    r = entorno.client.post("/api/courier/payments/tip/charge", headers=AUTH,
                            json={"order_id": ORDER_ID, "tip_id": body["tip_id"], "token": "tkn_1"})
    assert r.status_code == 200 and not r.json()["exito"]
    assert entorno.db.tips[body["tip_id"]]["status"] == "pendiente"
    # Puede reabrir y reusa la misma orden Culqi.
    assert abrir(entorno, 8.0, "card").json()["order_id"] == body["order_id"]
    assert len(entorno.culqi.ordenes) == 1


def test_webhook_culqi_de_propina_no_toca_el_pago_del_pedido(entorno, monkeypatch):
    body = abrir(entorno, 7.0, "yape").json()
    entorno.culqi.ordenes[body["order_id"]]["state"] = "paid"
    tocados = []
    monkeypatch.setattr(routes_webhooks, "_sb_patch", lambda *a, **k: tocados.append(a))
    r = entorno.client.post("/api/webhooks/culqi",
                            json={"type": "order.status.changed", "data": json.dumps({"id": body["order_id"], "object": "order"})})
    assert r.status_code == 200
    assert entorno.db.tips[body["tip_id"]]["status"] == "pagada"
    assert entorno.db.order["tip_amount"] == 7.0 and tocados == []


def test_cambiar_monto_y_pagar_la_orden_anterior(entorno):
    primera = abrir(entorno, 6.0, "yape").json()
    segunda = abrir(entorno, 10.0, "yape").json()
    assert primera["tip_id"] != segunda["tip_id"]
    assert entorno.db.tips[primera["tip_id"]]["status"] == "anulada"

    # El cliente paga la orden Culqi de la primera: se cobra y se acredita igual.
    entorno.culqi.ordenes[primera["order_id"]]["state"] = "paid"
    assert routes_webhooks.sync_culqi_order(primera["order_id"]) == "paid"
    assert entorno.db.tips[primera["tip_id"]]["status"] == "pagada"
    assert entorno.db.tips[segunda["tip_id"]]["status"] == "anulada"
    assert entorno.db.order["tip_amount"] == 6.0

    # Si despues paga tambien la segunda, no se suma: queda en el log para devolver.
    entorno.culqi.ordenes[segunda["order_id"]]["state"] = "paid"
    assert routes_webhooks.sync_culqi_order(segunda["order_id"]) is None
    assert entorno.db.order["tip_amount"] == 6.0


def test_cambiar_a_yape_directo_cierra_la_sesion_anterior(entorno):
    primera = abrir(entorno, 3.0).json()
    abrir(entorno, 4.0)
    assert entorno.sesiones[primera["order_id"]]["estado"] == "cancelada"


def test_sync_aplica_un_pago_sin_webhook(entorno):
    body = abrir(entorno, 7.0, "yape").json()
    entorno.culqi.ordenes[body["order_id"]]["state"] = "paid"
    r = entorno.client.post("/api/courier/payments/tip/sync", headers=AUTH, json={"order_id": ORDER_ID})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pagada" and r.json()["tip_amount"] == 7.0


def test_sync_reintenta_acreditar(entorno):
    body = abrir(entorno, 10.0).json()
    total = entorno.sesiones[body["order_id"]]["monto_base_centimos"]
    entorno.db.credit_fails = 1
    assert aviso_yape(entorno, body["tip_id"], total).status_code == 409  # acme-yape reintenta
    assert entorno.db.tips[body["tip_id"]]["status"] == "pagada" and entorno.db.order["tip_amount"] == 0

    r = entorno.client.post("/api/courier/payments/tip/sync", headers=AUTH, json={"order_id": ORDER_ID})
    assert r.json()["status"] == "pagada" and r.json()["tip_amount"] == 10.0
    # Reintentar de nuevo no la duplica.
    entorno.client.post("/api/courier/payments/tip/sync", headers=AUTH, json={"order_id": ORDER_ID})
    assert entorno.db.order["tip_amount"] == 10.0


def test_sync_sin_propina(entorno):
    r = entorno.client.post("/api/courier/payments/tip/sync", headers=AUTH, json={"order_id": ORDER_ID})
    assert r.status_code == 200 and r.json()["status"] is None and r.json()["tip_amount"] == 0


def test_aviso_de_pedido_normal_sigue_su_camino(entorno, monkeypatch):
    # Un yapeo de un pedido (referencia = id del pedido) no se toma por propina.
    llamados = []
    monkeypatch.setattr(routes_webhooks, "_sb_get", lambda table, params: llamados.append(table) or [])
    verified = {"id": "ses-x", "amount": 100, "metadata": {"pedido_id": ORDER_ID}}
    assert routes_webhooks.apply_verified_status("yape_propio.webhook", "paid", verified, provider="yape_propio") is None
    assert llamados[0] == "orders"
