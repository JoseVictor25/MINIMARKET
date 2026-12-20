"""
services/venta_service.py – Lógica de negocio para ventas.

Toda la operación se ejecuta en UNA transacción:
  1. Crear cabecera Venta
  2. Crear DetalleVenta por cada ítem
  3. Descontar stock de cada Producto

La anulación revierte el stock y marca la venta como anulada.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session

from models.caja import SesionCaja
from models.venta import Venta, DetalleVenta
from models.producto import Producto
from services.inventario_service import (
    agregar_stock_atomico,
    descontar_stock_atomico,
    obtener_stock_milesimas,
    validar_cantidad_positiva,
)

if TYPE_CHECKING:
    from models.usuario import Usuario
    from models.cliente import Cliente


class StockInsuficienteError(Exception):
    """Se lanza cuando un producto no tiene stock suficiente.

    Conserva una instantánea de datos primitivos (no objetos ORM) para que la
    interfaz pueda mostrar el error incluso después de que la sesión haga
    rollback y cierre. Tras un rollback SQLAlchemy expira los objetos y, al
    quedar la sesión cerrada, acceder a ellos provoca DetachedInstanceError.
    """

    def __init__(self, producto: Producto, disponible: Decimal, requerido: Decimal):
        self.producto_id = getattr(producto, "id", None)
        self.codigo_barras = getattr(producto, "codigo_barras", None)
        self.descripcion = getattr(producto, "descripcion", "(producto desconocido)")
        self.disponible = Decimal(str(disponible))
        self.requerido = Decimal(str(requerido))
        super().__init__(
            f"Stock insuficiente para '{self.descripcion}': "
            f"disponible={self.disponible}, requerido={self.requerido}"
        )


class CajaNoValidaError(Exception):
    """Se lanza cuando la caja indicada no existe, está cerrada o es ajena."""


class PermisoDenegadoError(Exception):
    """Se lanza cuando el usuario no tiene permiso para realizar la operación."""


class VentaNoEditableError(Exception):
    """Se lanza cuando la venta no puede editarse (anulada, caja cerrada, etc.)."""


METODOS_PAGO_EDITABLES = ("efectivo", "tarjeta", "transferencia", "qr")


def _siguiente_numero_transaccion(session: Session) -> int:
    """Genera el siguiente número de transacción correlativo."""
    ultimo = session.query(Venta).order_by(Venta.numero_transaccion.desc()).first()
    return (ultimo.numero_transaccion + 1) if ultimo else 1


def registrar_venta(
    session: Session,
    usuario: "Usuario",
    items: list[dict],          # [{"producto": Producto, "cantidad": Decimal}]
    metodo_pago: str = "efectivo",
    cliente: "Cliente | None" = None,
    observacion: str | None = None,
    sesion_caja_id: int | None = None,
    qr_confirmado: bool = False,
    referencia_pago: str | None = None,
    comprobante_pago: str | None = None,
    monto_qr_bs: Decimal | None = None,
    monto_efectivo_bs: Decimal | None = None,
) -> Venta:
    """
    Registra una venta completa en una sola transacción.

    :param session:        Sesión SQLAlchemy activa (el llamador gestiona commit/rollback).
    :param usuario:        Usuario que registra la venta.
    :param items:          Lista de dicts con 'producto' y 'cantidad'.
    :param metodo_pago:    Método de pago ('efectivo', 'tarjeta', 'transferencia', 'qr', 'mixto').
    :param cliente:        Cliente opcional.
    :param observacion:    Nota libre.
    :param sesion_caja_id: ID de la sesión de caja activa vinculada.
    :param qr_confirmado:  Indica si el pago QR fue confirmado por el cajero.
    :param referencia_pago: Número de transacción o referencia del pago.
    :param comprobante_pago: Ruta a la imagen del comprobante adjunto.
    :param monto_qr_bs:    Monto aplicado por QR (obligatorio en pago mixto).
    :param monto_efectivo_bs: Monto aplicado en efectivo (obligatorio en pago mixto).
    :returns:              Venta creada.
    :raises StockInsuficienteError: Si algún producto no tiene stock.
    :raises CajaNoValidaError: Si la caja no existe, está cerrada o es de otro usuario.
    :raises ValueError: Si la lista está vacía, algún producto está inactivo,
        alguna cantidad es inválida (<= 0 o más de 3 decimales) o los montos
        del pago mixto no son válidos (QR mayor al total, suma insuficiente).
    """
    # 0. Validar propiedad y estado de la caja antes de modificar nada
    if sesion_caja_id is not None:
        sesion_caja = session.get(SesionCaja, sesion_caja_id)
        if not sesion_caja:
            raise CajaNoValidaError(f"La caja #{sesion_caja_id} no existe.")
        if sesion_caja.estado != SesionCaja.ESTADO_ABIERTA:
            raise CajaNoValidaError(f"La caja #{sesion_caja_id} está cerrada.")
        if usuario is None or sesion_caja.usuario_id != usuario.id:
            raise CajaNoValidaError(
                f"La caja #{sesion_caja_id} no pertenece al usuario que registra la venta."
            )

    if usuario is None or getattr(usuario, "id", None) is None:
        raise ValueError(
            "Se requiere un usuario autenticado para registrar la venta."
        )

    if not items:
        raise ValueError("La venta debe incluir al menos un producto.")

    # 1. Validar todos los ítems antes de modificar nada
    items_validados: list[tuple[Producto, Decimal, int]] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError(
                "Cada ítem de la venta debe indicar producto y cantidad."
            )
        prod = item.get("producto")
        if prod is None or getattr(prod, "id", None) is None:
            raise ValueError("Hay un ítem sin producto válido.")
        if not getattr(prod, "activo", False):
            raise ValueError(
                f"El producto '{getattr(prod, 'descripcion', '')}' está inactivo "
                "y no se puede vender."
            )
        cant, cant_m = validar_cantidad_positiva(item.get("cantidad"), producto=prod)
        items_validados.append((prod, cant, cant_m))

    # Comprobación previa para dar un error temprano en el caso normal.
    # El descuento real es atómico y condicionado en la base de datos.
    requeridos: dict[int, tuple[Producto, Decimal]] = {}
    for prod, cant, _ in items_validados:
        if prod.id in requeridos:
            prod_prev, total = requeridos[prod.id]
            requeridos[prod.id] = (prod_prev, total + cant)
        else:
            requeridos[prod.id] = (prod, cant)
    for prod, total in requeridos.values():
        if prod.stock_actual < total:
            raise StockInsuficienteError(prod, prod.stock_actual, total)

    # Validar montos estructurados del pago mixto antes de modificar nada.
    qr_c = None
    efectivo_c = None
    if (metodo_pago or "").strip().lower() == "mixto":
        if monto_qr_bs is None or monto_efectivo_bs is None:
            raise ValueError(
                "El pago mixto requiere indicar el monto por QR y el monto en efectivo."
            )
        qr_dec = Decimal(str(monto_qr_bs))
        efectivo_dec = Decimal(str(monto_efectivo_bs))
        if qr_dec < 0 or efectivo_dec < 0:
            raise ValueError("Los montos del pago mixto no pueden ser negativos.")
        qr_c = int((qr_dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        efectivo_c = int(
            (efectivo_dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )
        qr_aplicado = Decimal(qr_c) / 100
        efectivo_aplicado = Decimal(efectivo_c) / 100
        total_venta = sum(
            (
                (cant * prod.precio_venta_bs).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                for prod, cant, _ in items_validados
            ),
            Decimal("0.00"),
        )
        if qr_aplicado > total_venta:
            raise ValueError(
                f"El monto por QR ({qr_aplicado:.2f}) no puede superar el total "
                f"de la venta ({total_venta:.2f})."
            )
        if qr_aplicado + efectivo_aplicado < total_venta:
            raise ValueError(
                f"La suma de QR y efectivo ({qr_aplicado + efectivo_aplicado:.2f}) "
                f"no cubre el total de la venta ({total_venta:.2f})."
            )

    # 2. Crear cabecera
    venta = Venta(
        numero_transaccion=_siguiente_numero_transaccion(session),
        fecha=datetime.now(),
        estado=Venta.ESTADO_COMPLETADA,
        metodo_pago=metodo_pago,
        observacion=observacion,
        usuario_id=usuario.id,
        cliente_id=cliente.id if cliente else None,
        sesion_caja_id=sesion_caja_id,
        qr_confirmado=qr_confirmado,
        referencia_pago=referencia_pago,
        comprobante_pago=comprobante_pago,
        _monto_qr_c=qr_c,
        _monto_efectivo_c=efectivo_c,
    )
    session.add(venta)
    session.flush()  # Obtiene venta.id sin commit

    # 3. Crear detalles y descontar stock con UPDATE atómico condicionado
    for prod, cant, cant_m in items_validados:
        if not descontar_stock_atomico(session, prod.id, cant_m):
            disponible_m = obtener_stock_milesimas(session, prod.id)
            if disponible_m is None:
                raise ValueError(
                    f"El producto '{getattr(prod, 'descripcion', '')}' ya no existe."
                )
            disponible = Decimal(disponible_m) / 1000
            raise StockInsuficienteError(prod, disponible, cant)

        detalle = DetalleVenta(venta_id=venta.id, producto_id=prod.id)
        detalle.cantidad          = cant
        detalle.precio_unitario_bs = prod.precio_venta_bs
        # Costo histórico: promedio ponderado vigente al momento de vender.
        detalle.costo_unitario_bs = prod.costo_promedio_bs
        detalle.costo_aproximado = False
        session.add(detalle)

    return venta


def cambiar_metodo_pago(
    session: Session,
    venta: Venta,
    nuevo_metodo: str,
    usuario: "Usuario",
    motivo: str | None = None,
) -> Venta:
    """
    Cambia el método de pago de una venta ya registrada.

    Reglas de negocio:
      - Solo un administrador puede realizar el cambio.
      - Solo se pueden editar ventas completadas (no anuladas).
      - No se puede editar una venta cuya caja ya fue cerrada.
      - Se conserva el método original y se registra quién y cuándo editó.

    :raises PermisoDenegadoError: Si el usuario no es administrador.
    :raises VentaNoEditableError: Si la venta o su caja no permiten edición.
    :raises ValueError: Si el método de pago no es válido.
    """
    if usuario is None or not usuario.es_admin():
        raise PermisoDenegadoError(
            "Solo un administrador puede cambiar el método de pago de una venta."
        )

    if venta is None:
        raise VentaNoEditableError("No se indicó la venta a editar.")

    nuevo = (nuevo_metodo or "").strip().lower()
    if nuevo not in METODOS_PAGO_EDITABLES:
        raise ValueError(
            f"Método de pago no válido: '{nuevo_metodo}'. "
            f"Opciones: {', '.join(METODOS_PAGO_EDITABLES)}."
        )

    if venta.estado != Venta.ESTADO_COMPLETADA:
        raise VentaNoEditableError(
            "Solo se pueden editar ventas con estado 'completada'."
        )

    actual = (venta.metodo_pago or "").strip().lower()
    if actual == nuevo:
        return venta

    # Bloquear ventas de cajas cerradas (la caja debe seguir abierta).
    if venta.sesion_caja_id:
        sesion_caja = session.get(SesionCaja, venta.sesion_caja_id)
        if sesion_caja is None:
            raise VentaNoEditableError(
                "La venta está vinculada a una sesión de caja que ya no existe."
            )
        if sesion_caja.estado != SesionCaja.ESTADO_ABIERTA:
            raise VentaNoEditableError(
                "No se puede editar una venta de una caja cerrada. "
                "Reabra una caja o registre el ajuste por otro medio."
            )

    # Auditoría: conservar el método original de la primera edición.
    if venta.metodo_pago_original is None:
        venta.metodo_pago_original = venta.metodo_pago

    venta.metodo_pago = nuevo
    venta.editado_por_id = usuario.id
    venta.fecha_edicion = datetime.now()
    venta.motivo_edicion = (motivo or "").strip() or None

    # Si deja de ser QR/mixto, la referencia y confirmación dejan de aplicar.
    if nuevo not in ("qr", "mixto"):
        venta.qr_confirmado = False
        venta.referencia_pago = None

    return venta


def anular_venta(
    session: Session,
    venta: Venta,
    usuario: "Usuario",
    motivo: str,
) -> Venta:
    """
    Anula una venta, revierte el stock y registra la auditoría.

    Reglas de negocio:
      - Solo un administrador puede anular ventas.
      - El motivo es obligatorio.
      - Solo se pueden anular ventas con estado 'completada'.
      - No se puede anular una venta cuya caja ya fue cerrada.
      - Se conserva la observación original; el motivo, quién y cuándo se
        anuló quedan en columnas de auditoría separadas.

    :raises PermisoDenegadoError: Si el usuario no es administrador.
    :raises VentaNoEditableError: Si la venta es de una caja cerrada.
    :raises ValueError: Si no se indicó motivo o el estado no permite anular.
    """
    if usuario is None or not usuario.es_admin():
        raise PermisoDenegadoError(
            "Solo un administrador puede anular ventas."
        )

    if venta is None:
        raise VentaNoEditableError("No se indicó la venta a anular.")

    motivo_limpio = (motivo or "").strip()
    if not motivo_limpio:
        raise ValueError("Debe indicar el motivo de la anulación.")

    if venta.estado != Venta.ESTADO_COMPLETADA:
        raise ValueError(f"No se puede anular una venta con estado '{venta.estado}'.")

    # Bloquear ventas cuya sesión de caja ya fue cerrada.
    if venta.sesion_caja_id:
        sesion_caja = session.get(SesionCaja, venta.sesion_caja_id)
        if sesion_caja is None:
            raise VentaNoEditableError(
                "La venta está vinculada a una sesión de caja que ya no existe."
            )
        if sesion_caja.estado != SesionCaja.ESTADO_ABIERTA:
            raise VentaNoEditableError(
                "No se puede anular una venta de una caja cerrada."
            )

    # Revertir stock de forma atómica
    for detalle in venta.detalles:
        cantidad_m = int(
            (detalle.cantidad * Decimal("1000")).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        if not agregar_stock_atomico(session, detalle.producto_id, cantidad_m):
            raise VentaNoEditableError(
                "No se encontró un producto de la venta para revertir el stock."
            )

    venta.estado = Venta.ESTADO_ANULADA
    venta.motivo_anulacion = motivo_limpio
    venta.fecha_anulacion = datetime.now()
    venta.anulado_por_id = usuario.id
    # La observación original (por ejemplo el detalle de pago mixto) se conserva.
    return venta
