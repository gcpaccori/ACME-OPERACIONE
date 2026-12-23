-- Celular de la persona que entrega el paquete en un recojo.
-- Requiere las columnas pickup_* de la app cliente
-- (ACME-CLIENT/sql/2026-10-10 y 2026-10-11).
alter table order_delivery_details
  add column if not exists pickup_contact_phone text;
