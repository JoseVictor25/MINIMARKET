"""
services/compra_service.py – Lógica de negocio para compras.

Al registrar una compra:
  1. Validar usuario, proveedor, factura, ítems, cantidades y precios.
  2. Impedir factura repetida del mismo proveedor.
  3. Crear cabecera Compra
  4. Crear DetalleCompra por cada ítem
  5. Sumar stock al Producto
  6. Actualizar precio_compra_bs del Producto al nuevo precio

La anulación revierte el stock, conserva la observación original y guarda
quién, cuándo y por qué se anuló.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session

from models.compra import Compra, DetalleCompra
from models.producto import Producto
from services.inventario_service import (
    agregar_stock_atomico,
    descontar_stock_atomico,
    obtener_stock_milesimas,
)

if TYPE_CHECKING:
    from models.usuario import Usuario
    from models.proveedor import Proveedor


class PermisoDenegadoError(Exception):
    """Se lanza cuando el usuario no tiene permiso para realizar la operación."""


def _decimal_positivo(valor, etiqueta: str, max_decimales: int) -> Decimal:
    """Convierte a Decimal finito, positivo y con el máximo de decimales dado."""
    try:
        numero = Decimal(str(valor))
    except Exception:
        raise ValueError(f"{etiqueta} debe ser un número válido.")
    if not numero.is_finite() or numero <= 0:
        raise ValueError(f"{etiqueta} debe ser mayor a 0.")
    if numero != numero.quantize(Decimal(1).scaleb(-max_decimales)):
        raise ValueError(f"{etiqueta} admite como máximo {max_decimales} decimales.")
    return numero


def registrar_compra(
    session: Session,
    usuario: "Usuario",
    proveedor: "Proveedor",
    numero_factura: str,
    items: list[dict],        # [{"producto": Producto, "cantidad": Decimal, "precio_unitario_bs": Decimal}]
    observacion: str | None = None,
    actualizar_precio_compra: bool = True,
) -> Compra:
    """
    Registra una compra completa en una sola transacción.

    :param session:                Sesión SQLAlchemy activa.
    :param usuario:                Usuario que registra.
    :param proveedor:              Proveedor de la compra.
    :param numero_factura:         Número de factura del proveedor.
    :param items:                  Lista de dicts con 'producto', 'cantidad' y 'precio_unitario_bs'.
    :param observacion:            Nota libre.
    :param actualizar_precio_compra: Si True, actualiza precio_compra_bs en el producto.
    :returns:                      Compra creada.
    :raises ValueError: Si faltan datos, la factura está repetida o algún ítem es inválido.
    """
    if usuario is None or getattr(usuario, "id", None) is None:
        raise ValueError("Se requiere un usuario autenticado para registrar la compra.")
    if proveedor is None or getattr(proveedor, "id", None) is None:
        raise ValueError("Debe seleccionar un proveedor válido.")

    factura = (numero_factura or "").strip()
    if not factura:
        raise ValueError("El número de factura es obligatorio.")

    if not items:
        raise ValueError("La compra debe incluir al menos un producto.")

    # Validar todos los ítems antes de modificar la base.
    items_validados = []
    for item in items:
        prod = item.get("producto") if isinstance(item, dict) else None
        if prod is None or getattr(prod, "id", None) is None:
            raise ValueError("Hay un ítem sin producto válido.")
        cant = _decimal_positivo(item.get("cantidad"), "La cantidad", 3)
        precio = _decimal_positivo(
            item.get("precio_unitario_bs"), "El precio unitario", 2,
        )
        items_validados.append((prod, cant, precio))

    # Impedir factura repetida para el mismo proveedor.
    existente = (
        session.query(Compra)
        .filter(
            Compra.proveedor_id == proveedor.id,
            Compra.numero_factura == factura,
        )
        .first()
    )
    if existente is not None:
        raise ValueError(
            f"Ya existe una compra registrada para este proveedor con la factura "
            f"N° {factura}."
        )

    # 1. Crear cabecera
    compra = Compra(
        numero_factura=factura,
        fecha=datetime.now(),
        observacion=observacion,
        usuario_id=usuario.id,
        proveedor_id=proveedor.id,
    )
    session.add(compra)
    session.flush()

    # 2. Crear detalles, sumar stock y actualizar precio
    for prod, cant, precio in items_validados:
        detalle = DetalleCompra(compra_id=compra.id, producto_id=prod.id)
        detalle.cantidad = cant
        detalle.precio_unitario_bs = precio
        session.add(detalle)

        if not agregar_stock_atomico(session, prod.id, int(cant * 1000)):
            raise ValueError(
                f"El producto '{getattr(prod, 'descripcion', '')}' ya no existe."
            )

        if actualizar_precio_compra:
            prod.precio_compra_bs = precio

    return compra


def anular_compra(
    session: Session,
    compra: Compra,
    usuario: "Usuario",
    motivo: str,
) -> Compra:
    """
    Anula una compra, revierte el stock y registra la auditoría.

    Solo un administrador puede anular, el motivo es obligatorio y no se
    permite dejar stock negativo al revertir las unidades compradas.
    """
    if usuario is None or not usuario.es_admin():
        raise PermisoDenegadoError(
            "Solo un administrador puede anular compras."
        )
    if compra is None:
        raise ValueError("No se indicó la compra a anular.")

    motivo_limpio = (motivo or "").strip()
    if not motivo_limpio:
        raise ValueError("Debe indicar el motivo de la anulación.")

    if compra.estado != Compra.ESTADO_COMPLETADA:
        raise ValueError(f"No se puede anular una compra con estado '{compra.estado}'.")

    # Validar stock suficiente en todos los ítems antes de modificar nada.
    productos = []
    for detalle in compra.detalles:
        prod = session.get(Producto, detalle.producto_id)
        if prod is None:
            continue
        cantidad_m = int(detalle.cantidad * 1000)
        disponible_m = obtener_stock_milesimas(session, prod.id)
        if disponible_m is not None and disponible_m < cantidad_m:
            raise ValueError(
                f"No se puede anular la compra: stock insuficiente de "
                f"'{prod.descripcion}' (disponible={Decimal(disponible_m) / 1000}, "
                f"a revertir={detalle.cantidad})."
            )
        productos.append((prod, detalle.cantidad, cantidad_m))

    for prod, cantidad, cantidad_m in productos:
        if not descontar_stock_atomico(session, prod.id, cantidad_m):
            disponible_m = obtener_stock_milesimas(session, prod.id)
            disponible = (
                Decimal(disponible_m) / 1000
                if disponible_m is not None
                else Decimal("0")
            )
            raise ValueError(
                f"No se puede anular la compra: stock insuficiente de "
                f"'{prod.descripcion}' (disponible={disponible}, "
                f"a revertir={cantidad})."
            )

    compra.estado = Compra.ESTADO_ANULADA
    compra.motivo_anulacion = motivo_limpio
    compra.fecha_anulacion = datetime.now()
    compra.anulado_por_id = usuario.id
    # La observación original de la compra se conserva intacta.
    return compra
