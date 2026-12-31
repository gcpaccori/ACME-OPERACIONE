from pydantic import BaseModel, EmailStr, Field
from typing import Any, Dict, Literal, Optional, List
from datetime import datetime

# ============ PRODUCTOS ============
class ProductoBase(BaseModel):
    nombre: str = Field(..., min_length=1, max_length=255)
    descripcion: Optional[str] = None
    precio: float = Field(..., gt=0)
    stock: int = Field(default=0, ge=0)
    sku: str = Field(..., min_length=1, max_length=100)

class ProductoCreate(ProductoBase):
    pass

class Producto(ProductoBase):
    id: int
    created_at: datetime
    
    class Config:
        from_attributes = True

# ============ CLIENTES ============
class ClienteBase(BaseModel):
    nombre: str = Field(..., min_length=1, max_length=255)
    email: EmailStr
    telefono: Optional[str] = None
    direccion: str = Field(..., min_length=5)
    ciudad: str = Field(..., min_length=1)
    pais: str = Field(default="PE", max_length=2)

class ClienteCreate(ClienteBase):
    pass

class Cliente(ClienteBase):
    id: int
    created_at: datetime
    
    class Config:
        from_attributes = True

# ============ ITEMS DEL PEDIDO ============
class ItemPedidoBase(BaseModel):
    producto_id: int
    cantidad: int = Field(..., gt=0)
    precio_unitario: float = Field(..., gt=0)

class ItemPedido(ItemPedidoBase):
    id: int
    pedido_id: int
    
    class Config:
        from_attributes = True

# ============ PEDIDOS ============
class PedidoItemCreate(BaseModel):
    producto_id: int
    cantidad: int = Field(..., gt=0)

class PedidoCreate(BaseModel):
    cliente: ClienteCreate
    items: List[PedidoItemCreate] = Field(..., min_items=1)
    
class Pedido(BaseModel):
    id: int
    cliente_id: int
    estado: str
    total: float
    items: List[ItemPedido] = []
    created_at: datetime
    
    class Config:
        from_attributes = True

# ============ PAGOS (CULQI) ============
class PagoRequest(BaseModel):
    pedido_id: int
    monto: float = Field(..., gt=0)
    descripcion: Optional[str] = None
    email_cliente: EmailStr
    nombre_cliente: str
    
    # Token de Culqi (generado en el frontend)
    token: str

class PagoResponse(BaseModel):
    exito: bool
    transaccion_id: Optional[str] = None
    pedido_id: int
    mensaje: str

class CulqiOrderRequest(BaseModel):
    pedido_id: int
    email_cliente: EmailStr
    nombre_cliente: str
    telefono_cliente: Optional[str] = None
    descripcion: Optional[str] = None

class CulqiOrderResponse(BaseModel):
    order_id: str
    pedido_id: int
    monto_centimos: int
    mensaje: str

class CourierPaymentOrderRequest(BaseModel):
    order_id: str = Field(..., min_length=1)
    email_cliente: Optional[EmailStr] = None
    nombre_cliente: Optional[str] = None
    telefono_cliente: Optional[str] = None
    descripcion: Optional[str] = None
    # "card", "yape" o "yape_directo". Con "yape" el pago va por Culqi aunque
    # la pasarela activa sea Izipay, mientras Izipay no tenga Yape en la tienda.
    # "yape_directo" (solo la web) va por la pasarela Yape propia, sin comision.
    payment_method: Optional[Literal["card", "yape", "yape_directo", "culqi"]] = None
    # Con Yape directo: a nombre de quien esta el Yape del cliente.
    nombre_pagador_yape: Optional[str] = Field(default=None, max_length=120)

class CourierPaymentOrderResponse(BaseModel):
    order_id: str
    courier_order_id: str
    payment_id: str
    monto_centimos: int
    mensaje: str
    # Pasarela con la que se abrio el pago: "culqi" o "izipay". Con Izipay
    # vienen tambien el formToken y la clave publica para el formulario.
    provider: str = "culqi"
    form_token: Optional[str] = None
    public_key: Optional[str] = None
    mode: Optional[str] = None
    # SDK de Izipay ("izipay_sdk"): lo que necesita el checkout en el navegador.
    izipay_checkout: Optional[Dict[str, Any]] = None
    # Yape propio ("yape_propio"): sesion con QR, numero, monto exacto a yapear
    # y hasta cuando. La web consulta y sube la captura con sesion_id + token.
    yape_propio: Optional[Dict[str, Any]] = None


class IzipayConfirmRequest(BaseModel):
    """Respuesta firmada que Izipay entrega al navegador (KR.onSubmit)."""
    order_id: str = Field(..., min_length=1)
    kr_answer: str = Field(..., min_length=2)
    kr_hash: str = Field(..., min_length=10)
    kr_hash_key: Optional[str] = None


class IzipaySdkConfirmRequest(BaseModel):
    """Respuesta firmada que el SDK de Izipay entrega al navegador."""
    order_id: str = Field(..., min_length=1)
    payload_http: str = Field(..., min_length=2)
    signature: str = Field(..., min_length=10)


class IzipayDemoResponse(BaseModel):
    """Formulario de Izipay para la pagina de demostracion (sin pedido)."""
    order_id: str
    form_token: str
    public_key: str
    mode: str
    monto_centimos: int


class IzipayDemoConfirmRequest(BaseModel):
    kr_answer: str = Field(..., min_length=2)
    kr_hash: str = Field(..., min_length=10)
    kr_hash_key: Optional[str] = None


class IzipayDemoConfirmResponse(BaseModel):
    exito: bool
    payment_status: str
    mensaje: str


class IzipayConfirmResponse(BaseModel):
    exito: bool
    courier_order_id: str
    payment_status: str
    transaccion_id: Optional[str] = None
    mensaje: str

class CourierPaymentChargeRequest(BaseModel):
    order_id: str = Field(..., min_length=1)
    token: str = Field(..., min_length=1)
    payment_id: Optional[str] = None
    email_cliente: Optional[EmailStr] = None
    nombre_cliente: Optional[str] = None

class YapeReclamoRequest(BaseModel):
    order_id: str
    # Codigo de seguridad de 3 digitos y monto exacto de la constancia de Yape.
    codigo: str | None = Field(default=None, pattern=r"^\d{3}$")
    # Comprobante sin codigo (pago desde Plin o un banco): nombre del titular.
    nombre_titular: str | None = Field(default=None, max_length=120)
    monto_centimos: int = Field(gt=0, le=10000000)


class CourierPaymentSyncRequest(BaseModel):
    order_id: str


class CourierPaymentSyncResponse(BaseModel):
    order_id: str
    payment_status: str
    # "cancelled" si el pedido vencio sin pagarse.
    order_status: Optional[str] = None


class CourierCancelOrderRequest(BaseModel):
    order_id: str
    motivo: Optional[str] = Field(default=None, max_length=300)


class CourierCancelOrderResponse(BaseModel):
    order_id: str
    status: str
    # Productos del pedido, para volver a armar el carrito.
    items: list[dict] = []


class CourierPaymentChargeResponse(BaseModel):
    exito: bool
    courier_order_id: str
    payment_id: Optional[str] = None
    transaccion_id: Optional[str] = None
    mensaje: str
    
class PagoStatus(BaseModel):
    transaccion_id: str
    estado: str  # "completed", "pending", "failed"
    monto: float
    fecha: datetime
    
    class Config:
        from_attributes = True

# ============ COURIER QUOTE ============
class QuoteItemInput(BaseModel):
    product_id: str = Field(..., min_length=1)
    quantity: int = Field(..., gt=0)
    modifier_ids: List[str] = Field(default_factory=list)
    # Local del que sale el producto; si falta, es el branch_id del pedido.
    branch_id: Optional[str] = None

class CourierQuoteRequest(BaseModel):
    branch_id: str = Field(..., min_length=1)
    payment_method: str = Field(default='card')
    tip_amount: float = Field(default=0.0, ge=0)
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    fulfillment_type: str = Field(default='delivery')
    zone: Optional[str] = None
    weight_kg: float = Field(default=1.0, ge=0)
    service_type: str = Field(default='normal')
    is_difficult_zone: bool = Field(default=False)
    is_out_of_city: bool = Field(default=False)
    wait_or_second_visit: bool = Field(default=False)
    items: List[QuoteItemInput] = Field(..., min_length=1)

class CourierTariffSurcharge(BaseModel):
    code: str
    label: str
    amount: float

class CourierQuoteBranch(BaseModel):
    branch_id: str
    subtotal: float
    distance_km: Optional[float] = None

class CourierQuoteGroup(BaseModel):
    # Lo unico que ve el cliente al pagar: producto, envio y comision.
    key: str
    label: str
    amount: float

class CourierQuoteResponse(BaseModel):
    quote_id: str
    subtotal: float
    discount: float
    service_fee: float
    service_fee_rate: float
    # Monto sobre el que se cobra la tarifa: los productos (sin Bebidas ACME).
    service_fee_base: float = 0.0
    delivery_fee: float
    tip_amount: float
    taxable_base: float = 0.0
    igv_rate: float = 0.18
    igv_amount: float = 0.0
    # True: el IGV se suma encima del envio y la tarifa (va en su propia linea).
    igv_added: bool = False
    payment_processing_fee: float = 0.0
    payment_processing_rate: float = 0.0
    payment_processing_fixed: float = 0.0
    payment_processing_provider: str = "culqi"
    payment_processing_note: Optional[str] = None
    payment_processing_tax_amount: float = 0.0
    # Comision de BCP con Yape directo: va dentro de service_fee (el APK pide
    # payment_processing_fee en cero) y la web la muestra como comision de pago.
    yape_directo_fee: float = 0.0
    total: float
    distance_km: Optional[float] = None
    coverage_status: str = "unknown"
    coverage_label: Optional[str] = None
    coverage_detail: Optional[str] = None
    is_out_of_city: bool = False
    delivery_zone: Optional[str] = None
    delivery_zone_label: Optional[str] = None
    delivery_detail: Optional[str] = None
    delivery_surcharges_total: float = 0.0
    delivery_surcharges: List[CourierTariffSurcharge] = Field(default_factory=list)
    # Pedido con productos de varios locales: el envio sube por cada local extra.
    branch_count: int = 1
    multi_store_surcharge: float = 0.0
    multi_store_surcharge_rate: float = 0.0
    branches: List[CourierQuoteBranch] = Field(default_factory=list)
    # Condicion que ACME pone en el precio de los productos; ya va dentro de
    # service_fee para las apps viejas, y dentro de "Productos" en client_groups.
    product_markup: float = 0.0
    # Producto, envio y comision: suman el total menos la propina.
    client_groups: List[CourierQuoteGroup] = Field(default_factory=list)
    expires_at: str

class CourierReverseGeocodeResponse(BaseModel):
    line1: Optional[str] = None
    district: Optional[str] = None
    city: Optional[str] = None
    region: Optional[str] = None
    country: Optional[str] = None
    display_name: Optional[str] = None

class CourierGeocodeSearchResult(BaseModel):
    label: str
    lat: float
    lng: float
    line1: Optional[str] = None
    district: Optional[str] = None
    city: Optional[str] = None
    region: Optional[str] = None
    country: Optional[str] = None
    display_name: Optional[str] = None

# ============ COURIER ORDERS ============
class CourierOrderDeliveryAddress(BaseModel):
    line1: str = Field(..., min_length=1)
    line2: Optional[str] = None
    reference: Optional[str] = None
    district: Optional[str] = None
    city: Optional[str] = None
    region: Optional[str] = None
    country: str = Field(default='Peru')
    lat: Optional[float] = None
    lng: Optional[float] = None

class DatosFactura(BaseModel):
    """Si llega, el pedido lleva factura en vez de boleta."""
    ruc: str = Field(..., max_length=20)
    razon_social: str = Field(..., max_length=200)
    direccion: Optional[str] = Field(default=None, max_length=200)

class CourierCreateOrderRequest(BaseModel):
    quote_id: str = Field(..., min_length=1)
    fulfillment_type: str = Field(default='delivery')
    special_instructions: Optional[str] = None
    recipient_name: Optional[str] = None
    recipient_phone: Optional[str] = None
    address: Optional[CourierOrderDeliveryAddress] = None
    factura: Optional[DatosFactura] = None

class CourierCreateOrderResponse(BaseModel):
    order_id: str
    order_code: int
    total: float
    payment_status: str

# ============ RECOJOS (ENCARGOS) ============
class CourierErrandQuoteRequest(BaseModel):
    pickup_lat: float
    pickup_lng: float
    dropoff_lat: float
    dropoff_lng: float
    # Las direcciones se fijan al cotizar: el pedido usa estas.
    pickup_address: str = Field(..., min_length=1, max_length=300)
    dropoff_address: str = Field(..., min_length=1, max_length=300)
    payment_method: str = Field(default='card')

class CourierErrandQuoteResponse(BaseModel):
    quote_id: str
    delivery_fee: float
    # Tarifa de servicio, IGV y comision de pago juntos.
    fees: float
    total: float
    peak: bool
    surcharge_rate: float
    zone_label: str = ""
    expires_at: str

class CourierErrandOrderRequest(BaseModel):
    quote_id: str = Field(..., min_length=1)
    sender_name: str = Field(..., min_length=2, max_length=80)
    sender_phone: str
    recipient_name: str = Field(..., min_length=2, max_length=80)
    recipient_phone: str
    item: str = Field(..., min_length=2, max_length=300)
    # Opcionales: si llegan, deben ser las mismas de la cotizacion.
    pickup_address: Optional[str] = Field(default=None, max_length=300)
    pickup_reference: Optional[str] = Field(default=None, max_length=300)
    dropoff_address: Optional[str] = Field(default=None, max_length=300)
    dropoff_reference: Optional[str] = Field(default=None, max_length=300)
    factura: Optional[DatosFactura] = None

# ============ WEBHOOK CULQI ============
class CulqiWebhookPayload(BaseModel):
    id: Optional[str] = None
    type: Optional[str] = None
    data: Optional[dict] = None

# ============ ADMIN REFUNDS ============
class AdminRefundRequest(BaseModel):
    order_id: str = Field(..., min_length=1)
    reason: Optional[str] = None
    amount: Optional[float] = None  # None = reembolso total

class AdminRefundResponse(BaseModel):
    exito: bool
    refund_id: Optional[str] = None
    amount: Optional[float] = None
    mensaje: str


# ============ PROPINAS DESPUES DE LA ENTREGA ============
class CourierTipOrderRequest(BaseModel):
    """Abre el cobro de una propina para un pedido ya entregado."""
    order_id: str = Field(..., min_length=1)
    # Propina para el repartidor, en soles (sin la comision del medio de pago).
    monto: float = Field(..., gt=0, le=100)
    # "card" y "yape" van por Culqi; "yape_directo" por la pasarela Yape propia.
    payment_method: Literal["card", "yape", "yape_directo", "culqi"]
    email_cliente: Optional[EmailStr] = None
    nombre_cliente: Optional[str] = None
    telefono_cliente: Optional[str] = None
    nombre_pagador_yape: Optional[str] = Field(default=None, max_length=120)


class CourierTipOrderResponse(BaseModel):
    tip_id: str
    courier_order_id: str
    # Orden Culqi (ord_...) o sesion de Yape propio.
    order_id: str
    provider: str
    propina: float
    comision: float
    # Lo que paga el cliente: propina + comision (con Yape directo puede
    # pedirse unos centimos mas; el monto exacto viene en yape_propio).
    monto_centimos: int
    mensaje: str
    yape_propio: Optional[Dict[str, Any]] = None


class CourierTipChargeRequest(BaseModel):
    """Cobra con tarjeta (token de Culqi Checkout) la propina abierta con /tip/order."""
    order_id: str = Field(..., min_length=1)
    tip_id: str = Field(..., min_length=1)
    token: str = Field(..., min_length=1)
    email_cliente: Optional[EmailStr] = None
    nombre_cliente: Optional[str] = None


class CourierTipChargeResponse(BaseModel):
    exito: bool
    tip_id: str
    courier_order_id: str
    status: str
    transaccion_id: Optional[str] = None
    mensaje: str


class CourierTipSyncRequest(BaseModel):
    order_id: str = Field(..., min_length=1)


class CourierTipSyncResponse(BaseModel):
    courier_order_id: str
    tip_id: Optional[str] = None
    # pendiente | pagada | fallida | anulada, o None si el pedido no tiene propina abierta.
    status: Optional[str] = None
    propina: Optional[float] = None
    # orders.tip_amount despues de sincronizar.
    tip_amount: float = 0
