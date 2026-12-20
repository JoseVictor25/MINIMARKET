"""
services/inventario_service.py – Ajustes manuales y consultas de stock.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import TYPE_CHECKING

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from models.ajuste_inventario import AjusteInventario
from models.producto import Producto

if TYPE_CHECKING:
    from models.usuario import Usuario


def validar_cantidad_positiva(
    valor,
    etiqueta: str = "La cantidad",
    producto: Producto | None = None,
) -> tuple[Decimal, int]:
    """
    Valida una cantidad positiva con un máximo de 3 decimales
    y restringe fracciones a productos con permite_fraccion.

    :returns: (cantidad Decimal, cantidad en milésimas entera)
    :raises ValueError: Si no es numérica, no es finita, es <= 0, tiene
        más de 3 decimales, o tiene fracción cuando la unidad no la admite.
    """
    if valor is None or isinstance(valor, bool):
        raise ValueError(f"{etiqueta} debe ser un número válido.")
    try:
        cantidad = Decimal(str(valor))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"{etiqueta} debe ser un número válido.")

    if not cantidad.is_finite() or cantidad <= 0:
        raise ValueError(f"{etiqueta} debe ser mayor a 0.")

    try:
        if cantidad != cantidad.quantize(Decimal("0.001")):
            raise ValueError(f"{etiqueta} admite como máximo 3 decimales.")
    except InvalidOperation:
        raise ValueError(f"{etiqueta} admite como máximo 3 decimales.")

    if producto is not None and not producto.permite_fraccion:
        if cantidad != cantidad.quantize(Decimal("1")):
            raise ValueError(
                f"El producto '{producto.descripcion}' ({producto.unidad_medida}) "
                "no admite cantidades fraccionarias (solo enteros)."
            )

    cant_m = int((cantidad * 1000).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return cantidad, cant_m


def obtener_stock_milesimas(session: Session, producto_id: int) -> int | None:
    """Lee el stock directamente de la base (sin caché de identidad)."""
    return session.execute(
        select(Producto._stock_actual_m).where(Producto.id == producto_id)
    ).scalar_one_or_none()


def descontar_stock_atomico(
    session: Session,
    producto_id: int,
    cantidad_m: int,
) -> bool:
    """
    Descuenta stock con un UPDATE condicionado a que haya suficiente.

    La condición se evalúa en la base de datos, así que dos operaciones
    concurrentes no pueden dejar el stock por debajo de cero por usar una
    lectura previa desactualizada.

    :returns: True si se descontó la cantidad; False si no había stock.
    """
    if cantidad_m <= 0:
        raise ValueError("La cantidad a descontar debe ser mayor a 0.")
    resultado = session.execute(
        update(Producto)
        .where(
            Producto.id == producto_id,
            Producto._stock_actual_m >= cantidad_m,
        )
        .values(_stock_actual_m=Producto._stock_actual_m - cantidad_m)
        .execution_options(synchronize_session="fetch")
    )
    return resultado.rowcount == 1


def agregar_stock_atomico(
    session: Session,
    producto_id: int,
    cantidad_m: int,
) -> bool:
    """Suma stock de forma atómica en la base de datos."""
    if cantidad_m <= 0:
        raise ValueError("La cantidad a agregar debe ser mayor a 0.")
    resultado = session.execute(
        update(Producto)
        .where(Producto.id == producto_id)
        .values(_stock_actual_m=Producto._stock_actual_m + cantidad_m)
        .execution_options(synchronize_session="fetch")
    )
    return resultado.rowcount == 1


def ajustar_stock(
    session: Session,
    usuario: "Usuario",
    producto: Producto,
    cantidad: Decimal,
    tipo: str,
    motivo: str,
) -> AjusteInventario:
    """
    Realiza un ajuste manual de inventario.

    :param tipo:    AjusteInventario.TIPO_ENTRADA o TIPO_SALIDA
    :param motivo:  Razón del ajuste (obligatorio)
    :raises ValueError: Si el usuario/producto no es válido, el producto está
        inactivo, el tipo es inválido, la cantidad es inválida, falta el motivo
        o el stock resultante sería negativo.
    """
    if usuario is None or getattr(usuario, "id", None) is None:
        raise ValueError(
            "Se requiere un usuario autenticado para ajustar el inventario."
        )
    if producto is None or getattr(producto, "id", None) is None:
        raise ValueError("Debe indicar un producto válido para el ajuste.")
    if tipo not in (AjusteInventario.TIPO_ENTRADA, AjusteInventario.TIPO_SALIDA):
        raise ValueError(f"Tipo de ajuste inválido: {tipo}")

    motivo_limpio = (motivo or "").strip()
    if not motivo_limpio:
        raise ValueError("Debe indicar el motivo del ajuste de inventario.")

    if not getattr(producto, "activo", False):
        raise ValueError(
            f"No se puede ajustar stock de un producto inactivo: "
            f"'{getattr(producto, 'descripcion', '')}'."
        )

    cant, cant_m = validar_cantidad_positiva(cantidad, producto=producto)

    if tipo == AjusteInventario.TIPO_SALIDA:
        if not descontar_stock_atomico(session, producto.id, cant_m):
            disponible_m = obtener_stock_milesimas(session, producto.id)
            if disponible_m is None:
                raise ValueError("El producto del ajuste ya no existe.")
            disponible = Decimal(disponible_m) / 1000
            raise ValueError(
                f"Stock insuficiente para ajuste de salida: "
                f"disponible={disponible}, requerido={cant}"
            )
    else:
        if not agregar_stock_atomico(session, producto.id, cant_m):
            raise ValueError("El producto del ajuste ya no existe.")

    ajuste = AjusteInventario(
        tipo=tipo,
        motivo=motivo_limpio,
        producto_id=producto.id,
        usuario_id=usuario.id,
    )
    ajuste.cantidad = cant
    session.add(ajuste)
    return ajuste


def productos_con_stock_bajo(session: Session) -> list[Producto]:
    """
    Retorna los productos activos cuyo stock actual <= stock mínimo.

    El filtro se hace en SQL (no en Python) para no cargar todo el catálogo
    en memoria. Esto es importante en equipos con 4 GB de RAM.
    """
    return (
        session.query(Producto)
        .filter(
            Producto.activo == True,  # noqa: E712
            Producto._stock_actual_m <= Producto._stock_minimo_m,
        )
        .order_by(Producto.descripcion)
        .all()
    )


def contar_productos_stock_bajo(session: Session) -> int:
    """
    Cuenta los productos activos con stock bajo sin instanciar objetos ORM.

    Se usa en el temporizador de alertas de la ventana principal para evitar
    cargar el catálogo completo cada minuto.
    """
    from sqlalchemy import func

    return (
        session.query(func.count(Producto.id))
        .filter(
            Producto.activo == True,  # noqa: E712
            Producto._stock_actual_m <= Producto._stock_minimo_m,
        )
        .scalar()
    ) or 0
