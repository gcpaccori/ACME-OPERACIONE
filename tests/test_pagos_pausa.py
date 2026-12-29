from fastapi.testclient import TestClient

import services_pagos_pausa
from main import app

client = TestClient(app)


def test_sin_fila_queda_pausado(monkeypatch):
    monkeypatch.setattr(services_pagos_pausa, "_leer", lambda clave=None: None)
    r = client.get("/api/courier/checkout-status")
    assert r.status_code == 200
    assert r.json()["pausado"] is True
    assert "pausados" in r.json()["mensaje"].lower()


def test_pausado_bloquea_crear_pedido_y_pago(monkeypatch):
    monkeypatch.setattr(services_pagos_pausa, "_leer", lambda clave=None: {"pausado": True, "mensaje": "Volvemos pronto"})
    r = client.post("/api/courier/orders", json={"quote_id": "x", "fulfillment_type": "delivery"})
    assert r.status_code == 503 and r.json()["detail"] == "Volvemos pronto"
    r = client.post("/api/courier/payments/order", json={"order_id": "x"})
    assert r.status_code == 503


def test_reactivado(monkeypatch):
    monkeypatch.setattr(services_pagos_pausa, "_leer", lambda clave=None: {"pausado": False})
    assert client.get("/api/courier/checkout-status").json()["pausado"] is False
    r = client.post("/api/courier/orders", json={"quote_id": "x", "fulfillment_type": "delivery"})
    assert r.status_code == 401


def test_pausa_solo_web_no_bloquea_la_app(monkeypatch):
    filas = {"pagos_pausados": {"pausado": False}, "compras_web_pausadas": None}
    monkeypatch.setattr(services_pagos_pausa, "_leer", lambda clave=None: filas[clave])
    estado = client.get("/api/courier/checkout-status").json()
    assert estado["pausado"] is False and estado["web_pausado"] is True
    r = client.post("/api/courier/orders", json={"quote_id": "x", "fulfillment_type": "delivery"})
    assert r.status_code == 401  # pasa la pausa; solo falta el token
