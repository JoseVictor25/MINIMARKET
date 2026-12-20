"""
services/caja_service.py – Lógica de negocio para Control de Caja (Apertura, Cierre y Arqueo).
"""
from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload
from reportlab.lib.units import mm

from config import APP_NAME, CURRENCY
from models.caja import MovimientoCaja, SesionCaja
from models.venta import DetalleVenta, Venta
from services.reporte_service import expresion_total_ventas_centavos
from services.ticket_service import TicketLayout

if TYPE_CHECKING:
    from models.usuario import Usuario

THERMAL_WIDTH = 80 * mm


class CajaYaAbiertaError(Exception):
    """Se lanza cuando el usuario ya tiene una caja abierta.

    Guarda una instantánea de datos primitivos (no objetos ORM) para que la
    interfaz pueda informar el conflicto incluso después de cerrar la sesión.
    """

    def __init__(self, cajas: list[SesionCaja]):
        self.cajas = [
            SimpleNamespace(
                id=c.id,
                turno=c.turno,
                usuario_id=c.usuario_id,
                monto_inicial_bs=c.monto_inicial_bs,
            )
            for c in cajas
        ]
        ids = ", ".join(f"#{c.id}" for c in self.cajas)
        super().__init__(
            f"El usuario ya tiene {len(self.cajas)} caja(s) abierta(s): {ids}. "
            "Debe continuar con la caja existente o cerrarla antes de abrir otra."
        )


class CajaNoAutorizadaError(Exception):
    """Se lanza cuando un usuario intenta operar una caja que no le pertenece."""


def cajas_abiertas_usuario(session: Session, usuario_id: int) -> list[SesionCaja]:
    """Retorna las cajas abiertas de un usuario, de la más reciente a la más antigua."""
    return (
        session.query(SesionCaja)
        .filter(
            SesionCaja.estado == SesionCaja.ESTADO_ABIERTA,
            SesionCaja.usuario_id == usuario_id,
        )
        .order_by(SesionCaja.id.desc())
        .all()
    )


def cajas_abiertas(session: Session) -> list[SesionCaja]:
    """Retorna todas las cajas abiertas del sistema (consulta de supervisión)."""
    return (
        session.query(SesionCaja)
        .filter(SesionCaja.estado == SesionCaja.ESTADO_ABIERTA)
        .order_by(SesionCaja.id.desc())
        .all()
    )


def obtener_caja_activa(session: Session, usuario_id: int) -> SesionCaja | None:
    """
    Obtiene la caja operativa de un usuario.

    Siempre filtra por usuario y estado abierto. No existe una búsqueda
    implícita de la caja de otro usuario: para supervisión administrativa
    deben usarse explícitamente cajas_abiertas() o cajas_abiertas_usuario().
    """
    if usuario_id is None:
        raise ValueError("obtener_caja_activa requiere el usuario_id del propietario.")
    return (
        session.query(SesionCaja)
        .filter(
            SesionCaja.estado == SesionCaja.ESTADO_ABIERTA,
            SesionCaja.usuario_id == usuario_id,
        )
        .order_by(SesionCaja.id.desc())
        .first()
    )


def abrir_caja(
    session: Session,
    usuario_id: int,
    turno: str = "Mañana",
    monto_inicial_bs: Decimal | float | str = Decimal("0.00"),
    fecha_apertura: datetime | None = None,
    observacion: str | None = None,
) -> SesionCaja:
    """
    Abre una nueva sesión de caja para un usuario.

    Regla de negocio: un usuario no puede tener más de una caja abierta.
    No se cierran ni modifican cajas existentes automáticamente.
    """
    existentes = cajas_abiertas_usuario(session, usuario_id)
    if existentes:
        raise CajaYaAbiertaError(existentes)

    monto_dec = Decimal(str(monto_inicial_bs or "0.00"))

    nueva_caja = SesionCaja(
        usuario_id=usuario_id,
        turno=turno,
        fecha_apertura=fecha_apertura or datetime.now(),
        estado=SesionCaja.ESTADO_ABIERTA,
        observacion=observacion,
    )
    nueva_caja.monto_inicial_bs = monto_dec

    session.add(nueva_caja)
    session.flush()
    return nueva_caja


def _serializar_resumen(resumen: dict) -> str:
    """Convierte el resumen a JSON conservando Decimal y fechas sin pérdida."""
    datos = {}
    for clave, valor in resumen.items():
        if isinstance(valor, Decimal):
            datos[clave] = {"__tipo__": "decimal", "valor": str(valor)}
        elif isinstance(valor, datetime):
            datos[clave] = {"__tipo__": "fecha", "valor": valor.isoformat()}
        else:
            datos[clave] = valor
    return json.dumps(datos, ensure_ascii=False)


def _deserializar_resumen(texto: str) -> dict:
    """Reconstruye el resumen guardado al cerrar una sesión de caja."""
    datos = json.loads(texto)
    resumen = {}
    for clave, valor in datos.items():
        if isinstance(valor, dict) and valor.get("__tipo__") == "decimal":
            resumen[clave] = Decimal(valor["valor"])
        elif isinstance(valor, dict) and valor.get("__tipo__") == "fecha":
            resumen[clave] = datetime.fromisoformat(valor["valor"])
        else:
            resumen[clave] = valor
    return resumen


def registrar_movimiento_caja(
    session: Session,
    sesion_caja_id: int,
    usuario_id: int,
    tipo: str,
    monto_bs: Decimal | float | str,
    descripcion: str,
    fecha: datetime | None = None,
) -> MovimientoCaja:
    """
    Registra un retiro, gasto o pago a proveedor en efectivo sobre una caja abierta.

    Solo el propietario de la sesión puede registrar movimientos mientras esté
    abierta. El monto debe ser positivo y la descripción es obligatoria.
    """
    sesion = session.get(SesionCaja, sesion_caja_id)
    if not sesion:
        raise ValueError(f"No existe sesión de caja #{sesion_caja_id}")
    if usuario_id is None:
        raise CajaNoAutorizadaError(
            "Se requiere el usuario autenticado para registrar un movimiento de caja."
        )
    if sesion.usuario_id != usuario_id:
        raise CajaNoAutorizadaError(
            f"La caja #{sesion_caja_id} pertenece a otro usuario."
        )
    if sesion.estado != SesionCaja.ESTADO_ABIERTA:
        raise ValueError(f"La caja #{sesion_caja_id} no está abierta.")

    tipo_norm = str(tipo or "").strip().lower()
    if tipo_norm not in MovimientoCaja.TIPOS_VALIDOS:
        raise ValueError(
            "Tipo de movimiento inválido. Use 'retiro', 'gasto' o 'pago_proveedor'."
        )

    desc = str(descripcion or "").strip()
    if not desc:
        raise ValueError("La descripción del movimiento es obligatoria.")
    if len(desc) > 300:
        raise ValueError("La descripción no puede superar los 300 caracteres.")

    try:
        monto_dec = Decimal(str(monto_bs))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("El monto del movimiento no es un número válido.")
    if not monto_dec.is_finite() or monto_dec <= 0:
        raise ValueError("El monto del movimiento debe ser mayor que cero.")

    movimiento = MovimientoCaja(
        sesion_caja_id=sesion_caja_id,
        usuario_id=usuario_id,
        tipo=tipo_norm,
        descripcion=desc,
        fecha=fecha or datetime.now(),
    )
    movimiento.monto_bs = monto_dec
    if movimiento._monto_c <= 0:
        raise ValueError("El monto del movimiento debe ser mayor que cero.")
    session.add(movimiento)
    session.flush()
    return movimiento


def listar_movimientos_caja(
    session: Session, sesion_caja_id: int
) -> list[MovimientoCaja]:
    """Lista los movimientos de caja de una sesión, del más antiguo al más reciente."""
    sesion = session.get(SesionCaja, sesion_caja_id)
    if not sesion:
        raise ValueError(f"No existe sesión de caja #{sesion_caja_id}")
    return (
        session.query(MovimientoCaja)
        .filter(MovimientoCaja.sesion_caja_id == sesion_caja_id)
        .order_by(MovimientoCaja.fecha.asc(), MovimientoCaja.id.asc())
        .all()
    )


def obtener_resumen_caja(session: Session, sesion_caja_id: int) -> dict:
    """
    Calcula los totales y desglose de formas de pago para una sesión de caja.

    Si la sesión ya fue cerrada y tiene una copia del resumen, devuelve esa
    copia congelada para que reimprimir el arqueo no cambie sus cifras.
    """
    sesion = (
        session.query(SesionCaja)
        .options(joinedload(SesionCaja.usuario))
        .filter(SesionCaja.id == sesion_caja_id)
        .one_or_none()
    )
    if not sesion:
        raise ValueError(f"No existe sesión de caja #{sesion_caja_id}")
    if (
        sesion.estado == SesionCaja.ESTADO_CERRADA
        and sesion._resumen_cierre_json
    ):
        return _deserializar_resumen(sesion._resumen_cierre_json)

    filtro = (
        Venta.sesion_caja_id == sesion_caja_id,
        Venta.estado == Venta.ESTADO_COMPLETADA,
    )
    metodo_expr = func.lower(func.coalesce(Venta.metodo_pago, ""))
    total_expr = expresion_total_ventas_centavos()

    grupos = (
        session.query(
            metodo_expr.label("metodo"),
            func.count(func.distinct(Venta.id)).label("transacciones"),
            total_expr.label("total_num"),
        )
        .select_from(Venta)
        .outerjoin(DetalleVenta, DetalleVenta.venta_id == Venta.id)
        .filter(*filtro)
        .group_by(metodo_expr)
        .all()
    )

    ventas_efectivo = Decimal("0.00")
    ventas_qr = Decimal("0.00")
    ventas_tarjeta = Decimal("0.00")
    ventas_otros = Decimal("0.00")
    cantidad_ventas = 0

    for metodo, transacciones, total_num in grupos:
        cantidad_ventas += int(transacciones or 0)
        monto = Decimal(int(total_num or 0)) / Decimal(100)
        if metodo == "efectivo":
            ventas_efectivo += monto
        elif metodo == "qr":
            ventas_qr += monto
        elif metodo == "tarjeta":
            ventas_tarjeta += monto
        elif metodo == "mixto":
            pass  # Se desglosa por observación en la consulta siguiente.
        else:
            ventas_otros += monto

    filas_mixtas = (
        session.query(
            Venta.id,
            Venta._monto_qr_c,
            Venta._monto_efectivo_c,
            expresion_total_ventas_centavos(),
        )
        .select_from(Venta)
        .outerjoin(DetalleVenta, DetalleVenta.venta_id == Venta.id)
        .filter(*filtro, func.lower(Venta.metodo_pago) == "mixto")
        .group_by(Venta.id, Venta._monto_qr_c, Venta._monto_efectivo_c)
        .all()
    )

    for _venta_id, qr_c, efectivo_c, total_num in filas_mixtas:
        subtotal = Decimal(int(total_num or 0)) / Decimal(100)
        if qr_c is not None or efectivo_c is not None:
            # Pago mixto estructurado (#13): montos en columnas propias.
            ventas_qr += Decimal(int(qr_c or 0)) / Decimal(100)
            ventas_efectivo += Decimal(int(efectivo_c or 0)) / Decimal(100)
        else:
            # Venta antigua sin desglose migrable: todo a efectivo.
            ventas_efectivo += subtotal

    totales_movimientos = (
        session.query(
            MovimientoCaja.tipo,
            func.coalesce(func.sum(MovimientoCaja._monto_c), 0),
            func.count(MovimientoCaja.id),
        )
        .filter(MovimientoCaja.sesion_caja_id == sesion_caja_id)
        .group_by(MovimientoCaja.tipo)
        .all()
    )
    retiros_efectivo = Decimal("0.00")
    gastos_efectivo = Decimal("0.00")
    pagos_proveedores_efectivo = Decimal("0.00")
    cantidad_movimientos = 0
    for tipo_mov, total_c, cantidad in totales_movimientos:
        monto_mov = Decimal(int(total_c or 0)) / Decimal(100)
        cantidad_movimientos += int(cantidad or 0)
        if tipo_mov == MovimientoCaja.TIPO_RETIRO:
            retiros_efectivo += monto_mov
        elif tipo_mov == MovimientoCaja.TIPO_GASTO:
            gastos_efectivo += monto_mov
        elif tipo_mov == MovimientoCaja.TIPO_PAGO_PROVEEDOR:
            pagos_proveedores_efectivo += monto_mov

    total_egresos_efectivo = (
        retiros_efectivo + gastos_efectivo + pagos_proveedores_efectivo
    )
    total_ventas = ventas_efectivo + ventas_qr + ventas_tarjeta + ventas_otros
    base_inicial = sesion.monto_inicial_bs
    total_efectivo_esperado = (
        base_inicial + ventas_efectivo - total_egresos_efectivo
    )

    return {
        "sesion_id": sesion.id,
        "usuario_id": sesion.usuario_id,
        "usuario_nombre": sesion.usuario.nombre_completo if sesion.usuario else "Desconocido",
        "usuario_username": sesion.usuario.username if sesion.usuario else "",
        "turno": sesion.turno,
        "fecha_apertura": sesion.fecha_apertura,
        "fecha_cierre": sesion.fecha_cierre,
        "estado": sesion.estado,
        "base_inicial": base_inicial,
        "ventas_efectivo": ventas_efectivo,
        "ventas_qr": ventas_qr,
        "ventas_tarjeta": ventas_tarjeta,
        "ventas_otros": ventas_otros,
        "retiros_efectivo": retiros_efectivo,
        "gastos_efectivo": gastos_efectivo,
        "pagos_proveedores_efectivo": pagos_proveedores_efectivo,
        "total_egresos_efectivo": total_egresos_efectivo,
        "total_ventas": total_ventas,
        "total_efectivo_esperado": total_efectivo_esperado,
        "cantidad_ventas": cantidad_ventas,
        "cantidad_movimientos": cantidad_movimientos,
    }


def cerrar_caja(
    session: Session,
    sesion_caja_id: int,
    monto_fisico_bs: Decimal | float | str,
    observacion: str | None = None,
    *,
    usuario_id: int,
) -> tuple[SesionCaja, dict]:
    """
    Cierra la sesión de caja registrando el arqueo físico y calculando sobrante/faltante.

    Solo el propietario de la caja puede cerrarla. No se implementa cierre
    forzado de cajas ajenas desde el flujo normal.
    """
    sesion = session.get(SesionCaja, sesion_caja_id)
    if not sesion:
        raise ValueError(f"No existe sesión de caja #{sesion_caja_id}")
    if usuario_id is None:
        raise CajaNoAutorizadaError("Se requiere el usuario autenticado para cerrar una caja.")
    if sesion.usuario_id != usuario_id:
        raise CajaNoAutorizadaError(
            f"La caja #{sesion_caja_id} pertenece a otro usuario y no puede cerrarse desde este flujo."
        )
    if sesion.estado != SesionCaja.ESTADO_ABIERTA:
        raise ValueError(f"La caja #{sesion_caja_id} no está abierta.")

    resumen = obtener_resumen_caja(session, sesion_caja_id)
    monto_fisico_dec = Decimal(str(monto_fisico_bs or "0.00"))
    diferencia = monto_fisico_dec - resumen["total_efectivo_esperado"]
    ahora = datetime.now()

    sesion.fecha_cierre = ahora
    sesion.monto_final_efectivo_bs = monto_fisico_dec
    sesion.diferencia_bs = diferencia
    sesion.estado = SesionCaja.ESTADO_CERRADA
    if observacion:
        sesion.observacion_cierre = observacion

    resumen_cierre = dict(resumen)
    resumen_cierre["fecha_cierre"] = ahora
    resumen_cierre["estado"] = SesionCaja.ESTADO_CERRADA
    sesion._resumen_cierre_json = _serializar_resumen(resumen_cierre)

    session.flush()
    return sesion, resumen_cierre


def construir_layout_arqueo(
    session: Session,
    sesion_caja_id: int,
    observacion: str | None = None,
) -> TicketLayout:
    """
    Construye el layout del ticket de arqueo. La observación puede pasarse
    explícitamente (por ejemplo, antes de confirmar el cierre) o tomarse de la
    sesión (observación de cierre o, en su defecto, de apertura).
    """
    resumen = obtener_resumen_caja(session, sesion_caja_id)
    sesion = session.get(SesionCaja, sesion_caja_id)
    if not sesion:
        raise ValueError(f"No existe sesión de caja #{sesion_caja_id}")

    if observacion is None:
        observacion = getattr(sesion, "observacion_cierre", None) or sesion.observacion

    layout = TicketLayout()

    # Encabezado
    layout.text(APP_NAME, "Helvetica-Bold", 11, align="center")
    layout.text("CONTROL Y ARQUEO DE CAJA", "Helvetica-Bold", 9, align="center")
    layout.text(f"Sesión #{sesion.id} - Turno: {sesion.turno}", "Helvetica", 8, align="center")
    layout.text(datetime.now().strftime("%d/%m/%Y %H:%M"), "Helvetica", 8, align="center")
    layout.line(x1=3 * mm, x2=THERMAL_WIDTH - 3 * mm, width=0.5)

    # Datos generales
    layout.text(
        f"Cajero: {resumen['usuario_nombre']} ({resumen['usuario_username']})",
        "Helvetica", 8, x=4 * mm, max_width=THERMAL_WIDTH - 8 * mm,
    )
    f_ap = resumen['fecha_apertura'].strftime("%d/%m/%Y %H:%M") if resumen['fecha_apertura'] else "-"
    layout.text(f"Apertura: {f_ap}", "Helvetica", 8, x=4 * mm)
    f_ci = resumen['fecha_cierre'].strftime("%d/%m/%Y %H:%M") if resumen['fecha_cierre'] else datetime.now().strftime("%d/%m/%Y %H:%M")
    layout.text(f"Cierre:   {f_ci}", "Helvetica", 8, x=4 * mm)
    layout.text(f"Transacciones: {resumen['cantidad_ventas']} ventas", "Helvetica", 8, x=4 * mm)
    layout.line(x1=3 * mm, x2=THERMAL_WIDTH - 3 * mm, width=0.5)

    # Desglose de ingresos
    def fila(label: str, valor: Decimal, negrita: bool = False):
        layout.fila(
            label, f"{CURRENCY} {valor:.2f}",
            "Helvetica-Bold" if negrita else "Helvetica",
            8.5 if negrita else 8,
            x=4 * mm, x_right=THERMAL_WIDTH - 4 * mm,
        )

    layout.text("DESGLOSE DE VENTAS", "Helvetica-Bold", 8.5, x=4 * mm)
    fila("(+) Base Apertura:", resumen["base_inicial"])
    fila("(+) Ventas Efectivo:", resumen["ventas_efectivo"])
    fila("    Ventas QR:", resumen["ventas_qr"])
    fila("    Ventas Tarjeta:", resumen["ventas_tarjeta"])
    if resumen["ventas_otros"] > 0:
        fila("    Otros Medios:", resumen["ventas_otros"])

    total_egresos = resumen.get("total_egresos_efectivo", Decimal("0.00"))
    if total_egresos > 0:
        fila("(-) Retiros de Efectivo:", resumen.get("retiros_efectivo", Decimal("0.00")))
        fila("(-) Gastos de Caja:", resumen.get("gastos_efectivo", Decimal("0.00")))
        fila("(-) Pagos a Proveedores:", resumen.get("pagos_proveedores_efectivo", Decimal("0.00")))

    layout.line(x1=3 * mm, x2=THERMAL_WIDTH - 3 * mm, width=0.5)
    fila("TOTAL VENTAS:", resumen["total_ventas"], negrita=True)
    layout.line(x1=3 * mm, x2=THERMAL_WIDTH - 3 * mm, width=0.5)

    # Resumen de arqueo
    layout.text("ARQUEO DE EFECTIVO", "Helvetica-Bold", 8.5, x=4 * mm)
    fila("Efectivo Esperado:", resumen["total_efectivo_esperado"], negrita=True)

    monto_fisico = sesion.monto_final_efectivo_bs if sesion.monto_final_efectivo_bs is not None else resumen["total_efectivo_esperado"]
    diferencia = sesion.diferencia_bs if sesion.diferencia_bs is not None else (monto_fisico - resumen["total_efectivo_esperado"])

    fila("Efectivo Físico Contado:", monto_fisico, negrita=True)

    if diferencia == 0:
        estado_dif = "Diferencia: Bs 0.00 (CUADRADA)"
    elif diferencia > 0:
        estado_dif = f"Diferencia: +Bs {diferencia:.2f} (SOBRANTE)"
    else:
        estado_dif = f"Diferencia: -Bs {abs(diferencia):.2f} (FALTANTE)"

    layout.gap(1)
    layout.text(estado_dif, "Helvetica-Bold", 8.5, align="center")

    # Observación del arqueo (si existe)
    if observacion:
        layout.gap(1)
        layout.text("OBSERVACIÓN:", "Helvetica-Bold", 8, x=4 * mm)
        layout.text(
            observacion, "Helvetica", 7, x=4 * mm,
            max_width=THERMAL_WIDTH - 8 * mm,
        )

    # Firmas y pie
    layout.gap(2)
    layout.firmas()
    layout.gap(2)
    layout.text("*** REPORTE OFICIAL DE CAJA ***", "Helvetica", 7, align="center")
    return layout


def generar_ticket_arqueo_pdf(
    session: Session,
    sesion_caja_id: int,
    destino: Path | None = None,
    observacion: str | None = None,
) -> Path:
    """
    Genera un comprobante térmico (80mm) con el detalle del arqueo y cierre de caja.
    """
    from reportlab.pdfgen import canvas

    layout = construir_layout_arqueo(session, sesion_caja_id, observacion=observacion)

    if destino is None:
        tickets_dir = Path("tickets")
        tickets_dir.mkdir(parents=True, exist_ok=True)
        destino = tickets_dir / f"arqueo_caja_{sesion_caja_id}.pdf"

    c = canvas.Canvas(str(destino), pagesize=(THERMAL_WIDTH, layout.altura()))
    layout.dibujar(c)
    c.save()
    return destino
