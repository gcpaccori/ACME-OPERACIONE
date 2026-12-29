import pytest

import services_pagos_pausa


@pytest.fixture(autouse=True)
def _pagos_activos(monkeypatch, request):
    """Los tests corren con el boton Pagar activo, salvo los que prueban la pausa."""
    services_pagos_pausa._cache.update(t=0.0, valor=None)
    if "pausa" not in request.node.fspath.basename:
        monkeypatch.setattr(services_pagos_pausa, "_leer", lambda clave="pagos_pausados": {"pausado": False})
    yield
    services_pagos_pausa._cache.update(t=0.0, valor=None)
