import os
from pydantic_settings import BaseSettings
from pydantic import ConfigDict, field_validator

class Settings(BaseSettings):
    model_config = ConfigDict(env_file=".env", case_sensitive=False, extra="ignore")
    
    # Supabase
    supabase_url: str = os.getenv("SUPABASE_URL", "")
    supabase_key: str = os.getenv("SUPABASE_ANON_KEY", "")
    supabase_anon_jwt: str = os.getenv("VITE_SUPABASE_ANON_KEY", os.getenv("SUPABASE_JWT_ANON_KEY", ""))
    supabase_service_role_key: str = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
    database_url: str = os.getenv("SUPABASE_DB_URL", os.getenv("DATABASE_URL", "sqlite:///./acme.db"))
    
    # Culqi
    culqi_public_key: str = os.getenv("CULQI_PUBLIC_KEY", "")
    culqi_private_key: str = os.getenv("CULQI_PRIVATE_KEY", "")

    # Izipay (API REST V4 con formulario incrustado). Las claves salen del Back
    # Office Vendedor > Configuracion > Tienda > Claves de API REST. El modo
    # (TEST o PRODUCTION) lo decide la contrasena que se ponga: la de test
    # empieza con "testpassword_" y la de produccion con "prodpassword_".
    izipay_username: str = os.getenv("IZIPAY_USERNAME", "")
    izipay_password: str = os.getenv("IZIPAY_PASSWORD", "")
    izipay_public_key: str = os.getenv("IZIPAY_PUBLIC_KEY", "")
    izipay_hmac_key: str = os.getenv("IZIPAY_HMAC_KEY", "")
    izipay_api_url: str = os.getenv("IZIPAY_API_URL", "https://api.micuentaweb.pe")
    # Monto minimo por pedido en centimos. Izipay no impone el minimo de S/ 6
    # de las ordenes de Culqi; se deja S/ 1 para no cobrar pedidos en cero.
    izipay_min_order_centimos: int = int(os.getenv("IZIPAY_MIN_ORDER_CENTIMOS", "100"))
    # Pagina publica de demostracion del boton de Izipay (/pago-izipay en la
    # web), para que Izipay valide el sitio sin cambiar la pasarela del carrito.
    # Cobra un monto fijo que no corresponde a ningun pedido.
    # Con las claves de TEST, cualquiera puede "pagar" con las tarjetas de
    # prueba publicas de Izipay. En produccion esos pagos no deben liberar el
    # pedido al negocio; solo se aceptan si esto esta activo (entornos de prueba).
    izipay_accept_test_payments: bool = os.getenv("IZIPAY_ACCEPT_TEST_PAYMENTS", "").strip().lower() in ("1", "true", "yes")
    izipay_demo_enabled: bool = os.getenv("IZIPAY_DEMO_ENABLED", "").strip().lower() in ("1", "true", "yes")
    izipay_demo_amount_centimos: int = int(os.getenv("IZIPAY_DEMO_AMOUNT_CENTIMOS", "100"))

    # SDK de Izipay (boton de pagos de Punto Web): tarjeta, Yape, Plin y QR.
    # Las claves salen del panel de comercio (sandbox-panel.izipay.pe para
    # pruebas, panel.izipay.pe en produccion) > Desarrolladores > Claves.
    izipay_sdk_merchant_code: str = os.getenv("IZIPAY_SDK_MERCHANT_CODE", "")
    # "Clave API del nuevo boton de pagos": solo sirve para pedir el token de sesion.
    izipay_sdk_api_key: str = os.getenv("IZIPAY_SDK_API_KEY", "")
    # "Clave Hash": firma las respuestas del checkout y de la IPN.
    izipay_sdk_hash_key: str = os.getenv("IZIPAY_SDK_HASH_KEY", "")
    # "Clave publica IZIPAY" (RSA): la usa el checkout en el navegador.
    izipay_sdk_rsa_public_key: str = os.getenv("IZIPAY_SDK_RSA_PUBLIC_KEY", "")
    # "sandbox" o "production".
    izipay_sdk_env: str = os.getenv("IZIPAY_SDK_ENV", "sandbox")
    # URL publica de /api/webhooks/izipay-sdk; Izipay la recibe en cada pago.
    izipay_sdk_ipn_url: str = os.getenv("IZIPAY_SDK_IPN_URL", "")
    # RUC del comercio: Izipay lo pide para las devoluciones.
    izipay_sdk_ruc: str = os.getenv("IZIPAY_SDK_RUC", "")
    izipay_sdk_pay_methods: str = os.getenv("IZIPAY_SDK_PAY_METHODS", "CARD,YAPE_CODE,PAGO_PUSH,QR")
    # Izipay exige direccion de facturacion; los pedidos no la guardan.
    izipay_sdk_billing_street: str = os.getenv("IZIPAY_SDK_BILLING_STREET", "Jr Virrey Toledo 100")
    izipay_sdk_billing_city: str = os.getenv("IZIPAY_SDK_BILLING_CITY", "Huancavelica")
    izipay_sdk_billing_state: str = os.getenv("IZIPAY_SDK_BILLING_STATE", "Huancavelica")
    izipay_sdk_billing_postal_code: str = os.getenv("IZIPAY_SDK_BILLING_POSTAL_CODE", "09001")

    # Pasarela activa: "izipay_sdk", "izipay" o "culqi". Si no se fija, se usa
    # la primera que tenga sus claves configuradas en ese orden, y Culqi si
    # ninguna las tiene: desplegar sin las variables nuevas no rompe los cobros.
    payment_provider: str = os.getenv("PAYMENT_PROVIDER", "")
    # Comision de Izipay por tarjeta nacional, sin IGV (el IGV se suma aparte).
    # Tarifa publicada en sus terminos: 3.44% + IGV y S/ 0.69 + IGV fijo por
    # operacion (filtros de seguridad). Ajustar si el contrato dice otra cosa.
    izipay_card_rate: float = float(os.getenv("IZIPAY_CARD_RATE", "0.0344"))
    izipay_card_fixed_pen: float = float(os.getenv("IZIPAY_CARD_FIXED_PEN", "0.69"))
    # Yape cobrado por Culqi, segun culqi.com/tarifas: 3.44% + $ 0.20 (al tipo
    # de cambio culqi_exchange_rate), comision minima de S/ 3.50 para montos
    # menores a S/ 87.72, con su IGV ya incluido; desde S/ 87.72 Culqi suma
    # IGV a su 3.44% + $ 0.20 (lo confirma la liquidacion del negocio).
    culqi_yape_rate: float = float(os.getenv("CULQI_YAPE_RATE", "0.0344"))
    culqi_yape_fixed_usd: float = float(os.getenv("CULQI_YAPE_FIXED_USD", "0.20"))
    culqi_yape_min_fee_pen: float = float(os.getenv("CULQI_YAPE_MIN_FEE_PEN", "3.50"))
    culqi_yape_min_fee_below_pen: float = float(os.getenv("CULQI_YAPE_MIN_FEE_BELOW_PEN", "87.72"))
    # Recargo al envio por cada local extra en un mismo pedido: el segundo local
    # suma 10% del envio, el tercero 15%, el cuarto 20% y el quinto 25%. El
    # numero de valores fija cuantos locales extra se aceptan.
    multi_store_delivery_surcharges: str = os.getenv("MULTI_STORE_DELIVERY_SURCHARGES", "0.10,0.15,0.20,0.25")
    culqi_yape_apply_igv: bool = os.getenv("CULQI_YAPE_APPLY_IGV", "true").lower() == "true"
    
    # API
    api_host: str = os.getenv("API_HOST", "0.0.0.0")
    api_port: int = int(os.getenv("API_PORT", "8000"))
    debug: bool = os.getenv("DEBUG", "False").lower() == "true"
    frontend_url: str = os.getenv("FRONTEND_URL", "http://localhost:3000")
    frontend_urls: str = os.getenv("FRONTEND_URLS", "")
    skip_legacy_db_init: bool = os.getenv("SKIP_LEGACY_DB_INIT", "False").lower() == "true"
    routing_api_url: str = os.getenv("ROUTING_API_URL", "https://router.project-osrm.org")
    routing_timeout_seconds: float = float(os.getenv("ROUTING_TIMEOUT_SECONDS", "4.0"))
    geocoding_api_url: str = os.getenv("GEOCODING_API_URL", "https://nominatim.openstreetmap.org/reverse")
    geocoding_search_api_url: str = os.getenv("GEOCODING_SEARCH_API_URL", "https://nominatim.openstreetmap.org/search")
    geocoding_user_agent: str = os.getenv("GEOCODING_USER_AGENT", "ACME-Courier-Huancavelica/1.0")
    geocoding_timeout_seconds: float = float(os.getenv("GEOCODING_TIMEOUT_SECONDS", "5.0"))
    # Tarifa de servicio sobre el precio de los productos: 12% hasta S/ 100 y,
    # si pasan de S/ 100, 8% sobre todo el monto (regla del negocio: un pedido
    # de S/ 101 paga S/ 8.08, menos que uno de S/ 100).
    service_fee_tier_threshold_pen: float = float(os.getenv("SERVICE_FEE_TIER_THRESHOLD_PEN", "100"))
    service_fee_rate_up_to_threshold: float = float(os.getenv("SERVICE_FEE_RATE_UP_TO_THRESHOLD", "0.12"))
    service_fee_rate_above_threshold: float = float(os.getenv("SERVICE_FEE_RATE_ABOVE_THRESHOLD", "0.08"))
    # Categorias que ACME distribuye directamente: sus productos no suman a la
    # base de la tarifa de servicio, asi que no pagan ese adicional. El cliente
    # igual paga el precio del producto, el envio y la pasarela; solo se descuenta
    # de ellos la tarifa de servicio. Hoy es la categoria "Bebidas ACME", que esta
    # en las 18 tiendas; los demas rubros de bebida (Gaseosas, Jugos, etc.) son del
    # restaurante y si pagan tarifa. Nombres separados por coma, sin distinguir
    # mayusculas ni tildes.
    service_fee_exempt_categories: str = os.getenv("SERVICE_FEE_EXEMPT_CATEGORIES", "Bebidas ACME")
    igv_rate: float = float(os.getenv("IGV_RATE", "0.18"))
    culqi_online_rate: float = float(os.getenv("CULQI_ONLINE_RATE", "0.0344"))
    culqi_online_fixed_usd: float = float(os.getenv("CULQI_ONLINE_FIXED_USD", "0.20"))
    culqi_exchange_rate: float = float(os.getenv("CULQI_EXCHANGE_RATE", "3.85"))
    # La comision de la pasarela la paga el cliente en su propia linea
    # ("Comision de pasarela"), calculada segun el medio de pago elegido.

    # Pasarela Yape propia (repo acme-yape): QR + numero de ACME (Yape empresa
    # de BCP) y un celular que reenvia las notificaciones de Yape. Sin URL ni
    # API key queda apagada.
    yape_propio_url: str = os.getenv("YAPE_PROPIO_URL", "")
    yape_propio_api_key: str = os.getenv("YAPE_PROPIO_API_KEY", "")
    # Secreto con el que acme-yape firma el aviso de sesion pagada.
    yape_propio_webhook_secreto: str = os.getenv("YAPE_PROPIO_WEBHOOK_SECRETO", "")
    # Monto maximo por Yape propio; 0 = sin tope. Antes era S/ 87.72, donde
    # Culqi dejaba de cobrar su minimo de S/ 3.50.
    yape_propio_max_centimos: int = int(os.getenv("YAPE_PROPIO_MAX_CENTIMOS", "0"))
    # BCP descuenta ~2.98% de cada yapeo a Yape empresa. El cliente lo paga
    # dentro de la tarifa de servicio: esta tasa es la parte del total que
    # yapea el cliente (3.5% = 2.98% + el IGV que lleva la tarifa).
    yape_directo_fee_rate: float = float(os.getenv("YAPE_DIRECTO_FEE_RATE", "0.035"))
    # Lo que BCP le descuenta de verdad a ACME por cada yapeo (Yape empresa).
    # Solo sirve para el desglose interno del admin (cuanto le queda a ACME).
    yape_directo_cost_rate: float = float(os.getenv("YAPE_DIRECTO_COST_RATE", "0.0298"))

    # Boletas electronicas de ACME directo a SUNAT (SEE - Del Contribuyente).
    # El backend arma la boleta (UBL 2.1), la firma con el certificado de ACME,
    # la manda a SUNAT y le envia el PDF y el XML al comprador por correo.
    # Apagado mientras BOLETAS_ACTIVAS no sea true.
    boletas_activas: bool = os.getenv("BOLETAS_ACTIVAS", "false").strip().lower() in {"1", "true", "yes", "on"}
    # beta = ambiente de pruebas de SUNAT (no vale); produccion = de verdad.
    sunat_ambiente: str = os.getenv("SUNAT_AMBIENTE", "beta")
    sunat_ruc: str = os.getenv("SUNAT_RUC", "")
    sunat_razon_social: str = os.getenv("SUNAT_RAZON_SOCIAL", "")
    sunat_nombre_comercial: str = os.getenv("SUNAT_NOMBRE_COMERCIAL", "ACME Pedidos")
    sunat_direccion: str = os.getenv("SUNAT_DIRECCION", "")
    sunat_ubigeo: str = os.getenv("SUNAT_UBIGEO", "")
    sunat_departamento: str = os.getenv("SUNAT_DEPARTAMENTO", "")
    sunat_provincia: str = os.getenv("SUNAT_PROVINCIA", "")
    sunat_distrito: str = os.getenv("SUNAT_DISTRITO", "")
    # Usuario SOL secundario (sin el RUC delante) y su clave. En beta: MODDATOS / moddatos.
    sunat_usuario_sol: str = os.getenv("SUNAT_USUARIO_SOL", "")
    sunat_clave_sol: str = os.getenv("SUNAT_CLAVE_SOL", "")
    # Certificado digital .pfx/.p12 en base64 y su contrasena.
    sunat_certificado_base64: str = os.getenv("SUNAT_CERTIFICADO_BASE64", "")
    sunat_certificado_clave: str = os.getenv("SUNAT_CERTIFICADO_CLAVE", "")
    # Serie de las boletas: B + 3 letras/numeros.
    boleta_serie: str = os.getenv("BOLETA_SERIE", "B001")
    # Solo pedidos pagados desde esta fecha (AAAA-MM-DD) entran al reintento diario.
    boletas_desde: str = os.getenv("BOLETAS_DESDE", "")
    # "entrega": la boleta sale cuando el pedido se entrega (fin del flujo). "pago": al confirmarse el pago.
    boletas_momento: str = os.getenv("BOLETAS_MOMENTO", "entrega").strip().lower()
    # Correo de salida (SMTP): Gmail con contrasena de aplicacion, Resend, Zoho...
    smtp_host: str = os.getenv("SMTP_HOST", "")
    smtp_port: int = int(os.getenv("SMTP_PORT", "465"))
    smtp_user: str = os.getenv("SMTP_USER", "")
    smtp_password: str = os.getenv("SMTP_PASSWORD", "")
    correo_remitente: str = os.getenv("CORREO_REMITENTE", "")
    # A donde llegan las respuestas de los clientes (opcional).
    correo_responder_a: str = os.getenv("CORREO_RESPONDER_A", "")
    # Vercel lo manda como "Authorization: Bearer <CRON_SECRET>" en los cron.
    cron_secret: str = os.getenv("CRON_SECRET", "")
    # Servidor que emite las boletas cuando este no tiene el certificado ni la
    # clave SOL: se le pide la boleta por HTTP (con su CRON_SECRET).
    boletas_remoto_url: str = os.getenv("BOLETAS_REMOTO_URL", "").strip().rstrip("/")
    boletas_remoto_secreto: str = os.getenv("BOLETAS_REMOTO_SECRETO", "")

    @field_validator("debug", "skip_legacy_db_init", mode="before")
    @classmethod
    def parse_bool_like(cls, value):
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        normalized = str(value).strip().lower()
        if normalized in {"1", "true", "yes", "on", "debug", "development"}:
            return True
        if normalized in {"0", "false", "no", "off", "release", "production", "prod", ""}:
            return False
        return value


def active_payment_provider() -> str:
    """Pasarela con la que se abren los pagos nuevos."""
    explicit = str(settings.payment_provider or "").strip().lower()
    if explicit in ("izipay_sdk", "izipay", "culqi"):
        return explicit
    if (
        settings.izipay_sdk_merchant_code
        and settings.izipay_sdk_api_key
        and settings.izipay_sdk_hash_key
        and settings.izipay_sdk_rsa_public_key
    ):
        return "izipay_sdk"
    if settings.izipay_username and settings.izipay_password and settings.izipay_public_key:
        return "izipay"
    return "culqi"


def culqi_configured() -> bool:
    return bool(settings.culqi_public_key and settings.culqi_private_key)


def yape_propio_configurado() -> bool:
    # Sin el secreto del webhook ningun aviso de pago se aceptaria: el cliente
    # yapearia y su pedido quedaria sin pagar. Se exigen las tres variables.
    return bool(settings.yape_propio_url and settings.yape_propio_api_key and settings.yape_propio_webhook_secreto)


# Tercer medio de pago, solo en la web: Yape directo al numero de ACME por la
# pasarela propia. "yape" sigue siendo el Yape cobrado por Culqi.
METODO_YAPE_DIRECTO = "yape_directo"


def yape_propio_aplica(method: str | None, amount_centimos: int) -> bool:
    """El pago va por la pasarela propia si se eligio Yape directo, esta activa y el monto no pasa el tope."""
    tope = int(settings.yape_propio_max_centimos)
    return (
        method == METODO_YAPE_DIRECTO
        and yape_propio_configurado()
        and 0 < int(amount_centimos)
        and (tope <= 0 or int(amount_centimos) <= tope)
    )


def payment_provider_for(method: str | None) -> str:
    """Pasarela para un medio de pago concreto.

    Yape va por Culqi cuando la pasarela activa es el formulario de Izipay,
    que en esta tienda solo tiene contrato de tarjetas.
    """
    # "culqi": el boton unico de la app, que abre el checkout de Culqi y ahi el
    # cliente elige tarjeta, Yape u otro, sea cual sea la pasarela activa.
    if method == "culqi":
        if not culqi_configured():
            raise ValueError("El pago con Culqi no esta disponible por ahora.")
        return "culqi"
    provider = active_payment_provider()
    if method == "yape" and provider == "izipay":
        if not culqi_configured():
            raise ValueError("El pago con Yape no esta disponible por ahora. Paga con tarjeta.")
        return "culqi"
    return provider


settings = Settings()
