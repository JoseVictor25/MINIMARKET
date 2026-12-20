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
from decimal import Decimal, ROUND_HALF_UP
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session

from models.compra import Compra, DetalleCompra
from models.presentacion import Presentacion, UNIDAD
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


def _resolver_presentacion(session: Session, prod: Producto, valor) -> Presentacion:
    """Devuelve la presentación del producto; si no se indica, usa 'Unidad'."""
    if valor is None:
        presentacion = (
            session.query(Presentacion)
            .filter(
                Presentacion.producto_id == prod.id,
                Presentacion.nombre == UNIDAD,
            )
            .first()
        )
        if presentacion is None:
            presentacion = Presentacion(
                producto_id=prod.id,
                nombre=UNIDAD,
                unidades_por_presentacion=1,
            )
            session.add(presentacion)
            session.flush()
        return presentacion

    if isinstance(valor, Presentacion):
        presentacion = valor
    elif isinstance(valor, int):
        presentacion = session.get(Presentacion, valor)
    elif isinstance(valor, str):
        presentacion = (
            session.query(Presentacion)
            .filter(
                Presentacion.producto_id == prod.id,
                Presentacion.nombre == valor.strip(),
            )
            .first()
        )
    else:
        raise ValueError("La presentación del ítem no es válida.")

    if presentacion is None or getattr(presentacion, "id", None) is None:
        raise ValueError(
            f"La presentación indicada no existe para "
            f"'{getattr(prod, 'descripcion', '')}'."
        )
    if int(presentacion.producto_id) != int(prod.id):
        raise ValueError(
            f"La presentación '{presentacion.nombre}' no pertenece al producto "
            f"'{getattr(prod, 'descripcion', '')}'."
        )
    if int(presentacion.unidades_por_presentacion or 0) <= 0:
        raise ValueError(
            f"La presentación '{presentacion.nombre}' debe tener al menos "
            "1 unidad por empaque."
        )
    return presentacion


def registrar_compra(
    session: Session,
    usuario: "Usuario",
    proveedor: "Proveedor",
    numero_factura: str,
    items: list[dict],        # [{"producto": Producto, "presentacion": Presentacion, "cantidad": Decimal, "precio_unitario_bs": Decimal}]
    observacion: str | None = None,
    actualizar_precio_compra: bool = True,
) -> Compra:
    """
    Registra una compra completa en una sola transacción.

    Cada ítem indica producto, presentación (si se omite, "Unidad"), cantidad de
    presentaciones y precio por presentación. El total de línea se guarda en
    centavos como fuente de verdad y el costo promedio ponderado del producto
    se recalcula con las unidades que entran al stock.

    :param session:                Sesión SQLAlchemy activa.
    :param usuario:                Usuario que registra.
    :param proveedor:              Proveedor de la compra.
    :param numero_factura:         Número de factura del proveedor.
    :param items:                  Lista de dicts con 'producto', 'presentacion',
                                   'cantidad', 'precio_unitario_bs' y opcional
                                   'total_linea_bs'.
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
        if not isinstance(item, dict):
            raise ValueError("Cada ítem de la compra debe indicar producto y cantidad.")
        prod = item.get("producto")
        if prod is None or getattr(prod, "id", None) is None:
            raise ValueError("Hay un ítem sin producto válido.")
        cant = _decimal_positivo(item.get("cantidad"), "La cantidad", 3)
        if not prod.permite_fraccion and cant != cant.quantize(Decimal("1")):
            raise ValueError(
                f"El producto '{getattr(prod, 'descripcion', '')}' "
                f"({prod.unidad_medida}) no admite cantidades fraccionarias "
                "(solo enteros)."
            )
        presentacion = _resolver_presentacion(session, prod, item.get("presentacion"))

        precio_raw = item.get("precio_unitario_bs")
        total_raw = item.get("total_linea_bs")
        if precio_raw is None and total_raw is None:
            raise ValueError("El precio unitario debe ser mayor a 0.")

        precio = None
        if precio_raw is not None:
            precio = _decimal_positivo(precio_raw, "El precio unitario", 2)

        if total_raw is not None:
            total = _decimal_positivo(total_raw, "El total de la línea", 2)
        else:
            total = (cant * precio).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if total <= 0:
                raise ValueError("El total de la línea debe ser mayor a 0.")

        if precio is None:
            precio = (total / cant).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if precio <= 0:
                raise ValueError("El precio unitario debe ser mayor a 0.")

        cant_m = int((cant * 1000).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        factor = int(presentacion.unidades_por_presentacion)
        unidades_m = cant_m * factor
        total_c = int((total * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        items_validados.append(
            (prod, presentacion, cant, cant_m, precio, total, total_c, unidades_m)
        )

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

    # 2. Crear detalles, sumar stock y recalcular el costo promedio ponderado
    for (
        prod,
        presentacion,
        cant,
        _cant_m,
        precio,
        total,
        total_c,
        unidades_m,
    ) in items_validados:
        detalle = DetalleCompra(
            compra_id=compra.id,
            producto_id=prod.id,
            presentacion_id=presentacion.id,
            presentacion_nombre=presentacion.nombre,
        )
        detalle.unidades_por_presentacion = int(presentacion.unidades_por_presentacion)
        detalle.cantidad = cant
        detalle.precio_unitario_bs = precio
        detalle.total_linea_bs = total
        session.add(detalle)

        stock_previo_m = obtener_stock_milesimas(session, prod.id)
        if stock_previo_m is None:
            raise ValueError(
                f"El producto '{getattr(prod, 'descripcion', '')}' ya no existe."
            )
        if not agregar_stock_atomico(session, prod.id, unidades_m):
            raise ValueError(
                f"El producto '{getattr(prod, 'descripcion', '')}' ya no existe."
            )

        stock_previo = Decimal(int(stock_previo_m)) / 1000
        unidades = Decimal(int(unidades_m)) / 1000
        total_linea = Decimal(int(total_c)) / 100
        costo_actual = prod.costo_promedio_bs
        if stock_previo <= 0:
            costo_nuevo = total_linea / unidades
        else:
            costo_nuevo = (
                stock_previo * costo_actual + total_linea
            ) / (stock_previo + unidades)
        prod.costo_promedio_bs = costo_nuevo.quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

        if actualizar_precio_compra:
            # Referencia por unidad (la presentación solo existe al comprar).
            prod.precio_compra_bs = (total_linea / unidades).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )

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
        cantidad_m = detalle.unidades_stock_m
        disponible_m = obtener_stock_milesimas(session, prod.id)
        if disponible_m is not None and disponible_m < cantidad_m:
            raise ValueError(
                f"No se puede anular la compra: stock insuficiente de "
                f"'{prod.descripcion}' (disponible={Decimal(disponible_m) / 1000}, "
                f"a revertir={Decimal(cantidad_m) / 1000})."
            )
        productos.append((prod, Decimal(cantidad_m) / 1000, cantidad_m))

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
