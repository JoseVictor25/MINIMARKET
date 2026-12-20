"""
services/reporte_service.py – Lógica de analítica, estadísticas y generación de informes de ventas.
"""
from __future__ import annotations

import csv
import re
from datetime import datetime, date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import cast, func, Integer
from sqlalchemy.orm import Session, joinedload
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, KeepTogether
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle

from config import APP_NAME, CURRENCY
from models.venta import Venta, DetalleVenta
from models.producto import Producto
from models.categoria import Categoria
from models.usuario import Usuario


def _parse_mixto(obs: str | None) -> tuple[Decimal, Decimal]:
    """Extrae montos de QR y Efectivo desde la nota de un pago mixto."""
    if not obs:
        return Decimal("0.00"), Decimal("0.00")
    match = re.search(r"QR Bs\s*([\d\.]+)\s*\+\s*Efectivo Bs\s*([\d\.]+)", obs, re.IGNORECASE)
    if match:
        try:
            return Decimal(match.group(1)), Decimal(match.group(2))
        except Exception:
            pass
    return Decimal("0.00"), Decimal("0.00")


# Escalas de los enteros guardados en la base: los montos se dividen una sola
# vez a Bolivianos para que coincidan exactamente con el total del ticket.
_DENOMINADOR_MONTOS = Decimal(100000)   # milésimas × centavos
_DENOMINADOR_CANTIDADES = Decimal(1000)  # milésimas de unidad


def _monto_desde_entero(valor: int | None) -> Decimal:
    return Decimal(int(valor or 0)) / _DENOMINADOR_MONTOS


def _monto_desde_centavos(valor: int | None) -> Decimal:
    return Decimal(int(valor or 0)) / Decimal(100)


def _cantidad_desde_entero(valor: int | None) -> Decimal:
    return Decimal(int(valor or 0)) / _DENOMINADOR_CANTIDADES


def expresion_subtotal_venta_centavos():
    """Subtotal de una línea de venta en centavos con redondeo half-up entero.

    cantidad_m × precio_c está en unidades de 1/100000 Bs. Para redondear a
    centavos de forma half-up se suma 500, se divide entre 1000 y se trunca a
    entero (los importes son positivos).
    """
    return cast(
        (DetalleVenta._cantidad_m * DetalleVenta._precio_unitario_c + 500) / 1000,
        Integer,
    )


def expresion_total_ventas_centavos():
    """Suma de subtotales redondeados de líneas de venta, en centavos."""
    return func.coalesce(func.sum(expresion_subtotal_venta_centavos()), 0)


def formatear_cantidad(valor) -> str:
    """Formatea una cantidad con hasta 3 decimales, sin ceros sobrantes."""
    numero = Decimal(str(valor or 0)).quantize(
        Decimal("0.001"), rounding=ROUND_HALF_UP
    )
    if numero == numero.to_integral_value():
        return str(int(numero))
    return f"{numero:.3f}".rstrip("0").rstrip(".")


def _costo_unitario_expr():
    """Costo histórico de la línea; si falta, usa el costo actual como respaldo."""
    return func.coalesce(DetalleVenta._costo_unitario_c, Producto._precio_compra_c, 0)


def _query_ventas_completadas(
    session: Session,
    fecha_inicio: datetime,
    fecha_fin: datetime,
    usuario_id: int | None = None,
    columnas: list | tuple | None = None,
):
    """Consulta base compartida por los reportes: ventas completadas del período."""
    query = session.query(*(columnas or (Venta,))).select_from(Venta)
    query = query.filter(
        Venta.fecha >= fecha_inicio,
        Venta.fecha <= fecha_fin,
        Venta.estado == Venta.ESTADO_COMPLETADA,
    )
    if usuario_id:
        query = query.filter(Venta.usuario_id == usuario_id)
    return query


def obtener_metricas_generales(
    session: Session,
    fecha_inicio: datetime,
    fecha_fin: datetime,
    usuario_id: int | None = None,
) -> dict:
    """Calcula las métricas e indicadores clave de rendimiento (KPIs) en el período."""
    total_num, costo_num, unidades_m, cant_transacciones, costo_aprox = (
        _query_ventas_completadas(
            session,
            fecha_inicio,
            fecha_fin,
            usuario_id,
            columnas=[
                expresion_total_ventas_centavos(),
                func.coalesce(
                    func.sum(DetalleVenta._cantidad_m * _costo_unitario_expr()),
                    0,
                ),
                func.coalesce(func.sum(DetalleVenta._cantidad_m), 0),
                func.count(func.distinct(Venta.id)),
                func.coalesce(func.max(DetalleVenta.costo_aproximado), 0),
            ],
        )
        .outerjoin(DetalleVenta, DetalleVenta.venta_id == Venta.id)
        .outerjoin(Producto, Producto.id == DetalleVenta.producto_id)
        .one()
    )

    total_ventas = _monto_desde_centavos(total_num)
    costo_total = _monto_desde_entero(costo_num)
    unidades_vendidas = _cantidad_desde_entero(unidades_m)
    cant_transacciones = int(cant_transacciones or 0)

    ticket_promedio = (total_ventas / cant_transacciones) if cant_transacciones > 0 else Decimal("0.00")
    ganancia_estimada = total_ventas - costo_total
    margen_porcentaje = (ganancia_estimada / total_ventas * Decimal("100.00")) if total_ventas > Decimal("0.00") else Decimal("0.00")

    return {
        "total_ventas": total_ventas,
        "costo_total": costo_total,
        "ganancia_estimada": ganancia_estimada,
        "margen_porcentaje": margen_porcentaje,
        "cant_transacciones": cant_transacciones,
        "unidades_vendidas": unidades_vendidas,
        "ticket_promedio": ticket_promedio,
        "costos_aproximados": bool(costo_aprox),
    }


def obtener_ventas_cronologicas(
    session: Session,
    fecha_inicio: datetime,
    fecha_fin: datetime,
    usuario_id: int | None = None,
) -> list[dict]:
    """
    Agrupa ventas por fecha (o por hora si el rango es del mismo día)
    para alimentar gráficos o barras de tendencia.
    """
    mismo_dia = (fecha_inicio.date() == fecha_fin.date())
    formato = "%H:00" if mismo_dia else "%d/%m"
    clave_expr = func.strftime(formato, Venta.fecha)

    filas = (
        _query_ventas_completadas(
            session,
            fecha_inicio,
            fecha_fin,
            usuario_id,
            columnas=[
                clave_expr.label("clave"),
                func.count(func.distinct(Venta.id)),
                expresion_total_ventas_centavos(),
            ],
        )
        .outerjoin(DetalleVenta, DetalleVenta.venta_id == Venta.id)
        .group_by(clave_expr)
        .order_by(func.min(Venta.fecha))
        .all()
    )

    return [
        {
            "label": clave,
            "total": _monto_desde_centavos(total_num),
            "cantidad": int(cantidad or 0),
        }
        for clave, cantidad, total_num in filas
    ]


def obtener_top_productos(
    session: Session,
    fecha_inicio: datetime,
    fecha_fin: datetime,
    limite: int = 10,
    usuario_id: int | None = None,
) -> list[dict]:
    """Retorna los productos con mayor recaudación y unidades vendidas en el período."""
    total_expr = expresion_total_ventas_centavos()
    costo_expr = func.sum(DetalleVenta._cantidad_m * _costo_unitario_expr())

    filas = (
        _query_ventas_completadas(
            session,
            fecha_inicio,
            fecha_fin,
            usuario_id,
            columnas=[
                DetalleVenta.producto_id,
                Producto.codigo_barras,
                Producto.descripcion,
                Categoria.nombre,
                func.sum(DetalleVenta._cantidad_m),
                total_expr,
                costo_expr,
                func.coalesce(func.max(DetalleVenta.costo_aproximado), 0),
            ],
        )
        .join(DetalleVenta, DetalleVenta.venta_id == Venta.id)
        .outerjoin(Producto, Producto.id == DetalleVenta.producto_id)
        .outerjoin(Categoria, Categoria.id == Producto.categoria_id)
        .group_by(
            DetalleVenta.producto_id,
            Producto.codigo_barras,
            Producto.descripcion,
            Categoria.nombre,
        )
        .order_by(total_expr.desc())
        .limit(limite)
        .all()
    )

    resultado = []
    for (
        pid, codigo, descripcion, categoria, cant_m, total_num, costo_num,
        costo_aprox,
    ) in filas:
        total = _monto_desde_centavos(total_num)
        costo = _monto_desde_entero(costo_num)
        resultado.append({
            "producto_id": pid,
            "codigo": codigo if codigo is not None else "-",
            "descripcion": descripcion if descripcion is not None else "Producto Eliminado",
            "categoria": categoria if categoria is not None else "General",
            "cantidad": _cantidad_desde_entero(cant_m),
            "total": total,
            "costo": costo,
            "ganancia": total - costo,
            "costo_aproximado": bool(costo_aprox),
        })
    return resultado


def obtener_desglose_metodos_pago(
    session: Session,
    fecha_inicio: datetime,
    fecha_fin: datetime,
    usuario_id: int | None = None,
) -> list[dict]:
    """Desglosa la recaudación total por método de pago real (desglosando pagos mixtos)."""
    metodo_expr = func.lower(func.coalesce(Venta.metodo_pago, ""))
    total_expr = expresion_total_ventas_centavos()
    grupos = (
        _query_ventas_completadas(
            session,
            fecha_inicio,
            fecha_fin,
            usuario_id,
            columnas=[
                metodo_expr.label("metodo"),
                func.count(func.distinct(Venta.id)),
                total_expr,
            ],
        )
        .outerjoin(DetalleVenta, DetalleVenta.venta_id == Venta.id)
        .group_by(metodo_expr)
        .all()
    )

    totales = {
        "efectivo": {"nombre": "Efectivo", "monto": Decimal("0.00"), "transacciones": 0, "color": "#22c55e"},
        "qr":       {"nombre": "Transferencia QR", "monto": Decimal("0.00"), "transacciones": 0, "color": "#3b82f6"},
        "tarjeta":  {"nombre": "Tarjeta Débito/Crédito", "monto": Decimal("0.00"), "transacciones": 0, "color": "#a855f7"},
        "otros":    {"nombre": "Otros Medios", "monto": Decimal("0.00"), "transacciones": 0, "color": "#f59e0b"},
    }

    total_general_num = 0
    for metodo, transacciones, total_num in grupos:
        total_general_num += int(total_num or 0)
        transacciones = int(transacciones or 0)
        monto = _monto_desde_centavos(total_num)

        if metodo == "efectivo":
            totales["efectivo"]["monto"] += monto
            totales["efectivo"]["transacciones"] += transacciones
        elif metodo == "qr":
            totales["qr"]["monto"] += monto
            totales["qr"]["transacciones"] += transacciones
        elif metodo == "tarjeta":
            totales["tarjeta"]["monto"] += monto
            totales["tarjeta"]["transacciones"] += transacciones
        elif metodo == "mixto":
            pass  # Se desglosa por observación en la consulta siguiente.
        else:
            totales["otros"]["monto"] += monto
            totales["otros"]["transacciones"] += transacciones

    filas_mixtas = (
        _query_ventas_completadas(
            session,
            fecha_inicio,
            fecha_fin,
            usuario_id,
            columnas=[
                Venta.id,
                Venta.observacion,
                expresion_total_ventas_centavos(),
            ],
        )
        .outerjoin(DetalleVenta, DetalleVenta.venta_id == Venta.id)
        .filter(func.lower(Venta.metodo_pago) == "mixto")
        .group_by(Venta.id, Venta.observacion)
        .all()
    )

    for _venta_id, observacion, total_num in filas_mixtas:
        subt = _monto_desde_centavos(total_num)
        mqr, mef = _parse_mixto(observacion)
        if mqr > 0 or mef > 0:
            totales["qr"]["monto"] += mqr
            totales["efectivo"]["monto"] += mef
        else:
            totales["efectivo"]["monto"] += subt
        totales["efectivo"]["transacciones"] += 1
        totales["qr"]["transacciones"] += 1

    total_general = _monto_desde_centavos(total_general_num)
    resultado = []
    for k, info in totales.items():
        m = info["monto"]
        pct = (m / total_general * 100) if total_general > 0 else Decimal("0.00")
        resultado.append({
            "metodo": k,
            "nombre": info["nombre"],
            "monto": m,
            "transacciones": info["transacciones"],
            "porcentaje": pct,
            "color": info["color"],
        })

    return resultado


def obtener_rendimiento_cajeros(
    session: Session,
    fecha_inicio: datetime,
    fecha_fin: datetime,
) -> list[dict]:
    """Calcula las ventas y desempeño por cada cajero en el período."""
    filas = (
        _query_ventas_completadas(
            session,
            fecha_inicio,
            fecha_fin,
            columnas=[
                Venta.usuario_id,
                Usuario.nombre_completo,
                Usuario.username,
                func.count(func.distinct(Venta.id)),
                expresion_total_ventas_centavos(),
            ],
        )
        .outerjoin(DetalleVenta, DetalleVenta.venta_id == Venta.id)
        .outerjoin(Usuario, Usuario.id == Venta.usuario_id)
        .group_by(Venta.usuario_id, Usuario.nombre_completo, Usuario.username)
        .all()
    )

    total_gral_num = sum(int(fila[4] or 0) for fila in filas)
    total_gral = _monto_desde_centavos(total_gral_num)
    lista = []
    for uid, nombre, username, transacciones_num, total_num in filas:
        transacciones = int(transacciones_num or 0)
        total = _monto_desde_centavos(total_num)
        lista.append({
            "usuario_id": uid,
            "nombre": nombre if nombre is not None else "Desconocido",
            "username": username if username is not None else "-",
            "total": total,
            "transacciones": transacciones,
            "ticket_promedio": (total / transacciones) if transacciones > 0 else Decimal("0.00"),
            "porcentaje": (total / total_gral * 100) if total_gral > 0 else Decimal("0.00"),
        })

    lista.sort(key=lambda x: x["total"], reverse=True)
    return lista


def generar_reporte_pdf(
    session: Session,
    fecha_inicio: datetime,
    fecha_fin: datetime,
    usuario_id: int | None = None,
    destino: Path | None = None,
) -> Path:
    """
    Genera un informe ejecutivo formal en formato A4 con ReportLab,
    incluyendo KPIs, formas de pago, ranking de productos y rendimiento.
    """
    if destino is None:
        rep_dir = Path("reportes")
        rep_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        destino = rep_dir / f"reporte_ventas_{ts}.pdf"

    metricas = obtener_metricas_generales(session, fecha_inicio, fecha_fin, usuario_id)
    pagos = obtener_desglose_metodos_pago(session, fecha_inicio, fecha_fin, usuario_id)
    top_prods = obtener_top_productos(session, fecha_inicio, fecha_fin, limite=10, usuario_id=usuario_id)
    cajeros = obtener_rendimiento_cajeros(session, fecha_inicio, fecha_fin)

    doc = SimpleDocTemplate(
        str(destino),
        pagesize=A4,
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
    )

    styles = getSampleStyleSheet()
    primary_color = colors.HexColor("#1e293b")
    accent_color = colors.HexColor("#2563eb")
    border_color = colors.HexColor("#cbd5e1")

    # Estilos de texto
    title_style = ParagraphStyle(
        "DocTitle",
        parent=styles["Heading1"],
        fontName="Helvetica-Bold",
        fontSize=18,
        leading=22,
        textColor=primary_color,
    )
    subtitle_style = ParagraphStyle(
        "DocSubtitle",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=10,
        leading=14,
        textColor=colors.HexColor("#64748b"),
    )
    sec_title_style = ParagraphStyle(
        "SecTitle",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=12,
        leading=16,
        textColor=accent_color,
    )
    cell_bold = ParagraphStyle("CellB", fontName="Helvetica-Bold", fontSize=9, leading=11, textColor=primary_color)
    cell_norm = ParagraphStyle("CellN", fontName="Helvetica", fontSize=8.5, leading=11, textColor=colors.HexColor("#334155"))
    cell_right = ParagraphStyle("CellR", fontName="Helvetica", fontSize=8.5, leading=11, alignment=2, textColor=colors.HexColor("#334155"))
    cell_right_b = ParagraphStyle("CellRB", fontName="Helvetica-Bold", fontSize=8.5, leading=11, alignment=2, textColor=primary_color)

    elements = []

    # ── Encabezado ────────────────────────────────────────────────────────────
    rango_txt = f"{fecha_inicio.strftime('%d/%m/%Y')} al {fecha_fin.strftime('%d/%m/%Y')}"
    header_data = [
        [
            Paragraph(f"<b>{APP_NAME}</b><br/><font size=13 color='#2563eb'>Informe Estadístico de Ventas</font>", title_style),
            Paragraph(f"<b>Período:</b> {rango_txt}<br/><b>Emisión:</b> {datetime.now().strftime('%d/%m/%Y %H:%M')}", subtitle_style),
        ]
    ]
    t_hdr = Table(header_data, colWidths=[110 * mm, 72 * mm])
    t_hdr.setStyle(TableStyle([
        ('VALIGN', (0,0), (-1,-1), 'TOP'),
        ('BOTTOMPADDING', (0,0), (-1,-1), 8),
    ]))
    elements.append(t_hdr)
    elements.append(Spacer(1, 6 * mm))

    # ── Bloque de Indicadores Clave (KPIs) ───────────────────────────────────
    nota_aprox = (
        "<br/><font size=6 color='#b45309'>Incluye costos aproximados de ventas anteriores</font>"
        if metricas.get("costos_aproximados") else ""
    )
    kpi_data = [
        [
            Paragraph("<b>TOTAL FACTURADO</b>", cell_bold),
            Paragraph("<b>UTILIDAD ESTIMADA</b>", cell_bold),
            Paragraph("<b>TICKET PROMEDIO</b>", cell_bold),
            Paragraph("<b>OPERACIONES</b>", cell_bold),
        ],
        [
            Paragraph(f"<font size=13 color='#15803d'><b>{CURRENCY} {metricas['total_ventas']:.2f}</b></font>", cell_norm),
            Paragraph(f"<font size=13 color='#2563eb'><b>{CURRENCY} {metricas['ganancia_estimada']:.2f}</b></font><br/><font size=7 color='#64748b'>Margen: {metricas['margen_porcentaje']:.1f}%</font>{nota_aprox}", cell_norm),
            Paragraph(f"<font size=13 color='#0f172a'><b>{CURRENCY} {metricas['ticket_promedio']:.2f}</b></font>", cell_norm),
            Paragraph(f"<font size=13 color='#0f172a'><b>{metricas['cant_transacciones']} ventas</b></font><br/><font size=7 color='#64748b'>{formatear_cantidad(metricas['unidades_vendidas'])} unidades</font>", cell_norm),
        ],
    ]
    t_kpis = Table(kpi_data, colWidths=[45 * mm, 46 * mm, 45 * mm, 46 * mm])
    t_kpis.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,-1), colors.HexColor("#f8fafc")),
        ('BOX', (0,0), (-1,-1), 1, border_color),
        ('INNERGRID', (0,0), (-1,-1), 0.5, border_color),
        ('TOPPADDING', (0,0), (-1,-1), 6),
        ('BOTTOMPADDING', (0,0), (-1,-1), 6),
        ('ALIGN', (0,0), (-1,-1), 'CENTER'),
    ]))
    elements.append(t_kpis)
    elements.append(Spacer(1, 6 * mm))

    # ── Tabla de Formas de Pago ───────────────────────────────────────────────
    elements.append(Paragraph("Desglose por Método de Pago", sec_title_style))
    elements.append(Spacer(1, 2 * mm))

    pago_rows = [
        [Paragraph("<b>Método de Pago</b>", cell_bold), Paragraph("<b>N° Operaciones</b>", cell_right_b), Paragraph("<b>Total Recaudado</b>", cell_right_b), Paragraph("<b>Participación %</b>", cell_right_b)]
    ]
    for p in pagos:
        pago_rows.append([
            Paragraph(p["nombre"], cell_norm),
            Paragraph(str(p["transacciones"]), cell_right),
            Paragraph(f"{CURRENCY} {p['monto']:.2f}", cell_right),
            Paragraph(f"{p['porcentaje']:.1f}%", cell_right),
        ])
    t_pagos = Table(pago_rows, colWidths=[70 * mm, 36 * mm, 40 * mm, 36 * mm])
    t_pagos.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor("#f1f5f9")),
        ('BOX', (0,0), (-1,-1), 0.5, border_color),
        ('INNERGRID', (0,0), (-1,-1), 0.5, border_color),
        ('TOPPADDING', (0,0), (-1,-1), 4),
        ('BOTTOMPADDING', (0,0), (-1,-1), 4),
    ]))
    elements.append(t_pagos)
    elements.append(Spacer(1, 6 * mm))

    # ── Top 10 Productos Más Vendidos ─────────────────────────────────────────
    elements.append(Paragraph("Top 10 Productos Más Vendidos", sec_title_style))
    elements.append(Spacer(1, 2 * mm))

    prod_rows = [
        [
            Paragraph("<b>#</b>", cell_bold),
            Paragraph("<b>Código</b>", cell_bold),
            Paragraph("<b>Descripción del Producto</b>", cell_bold),
            Paragraph("<b>Categoría</b>", cell_bold),
            Paragraph("<b>Cant.</b>", cell_right_b),
            Paragraph("<b>Total Venta</b>", cell_right_b),
            Paragraph("<b>Ganancia</b>", cell_right_b),
        ]
    ]
    for i, pr in enumerate(top_prods, start=1):
        prod_rows.append([
            Paragraph(str(i), cell_norm),
            Paragraph(pr["codigo"], cell_norm),
            Paragraph(pr["descripcion"][:28], cell_norm),
            Paragraph(pr["categoria"][:14], cell_norm),
            Paragraph(formatear_cantidad(pr['cantidad']), cell_right),
            Paragraph(f"{CURRENCY} {pr['total']:.2f}", cell_right),
            Paragraph(f"{CURRENCY} {pr['ganancia']:.2f}", cell_right),
        ])

    t_prods = Table(prod_rows, colWidths=[8 * mm, 26 * mm, 62 * mm, 28 * mm, 16 * mm, 22 * mm, 20 * mm])
    t_prods.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor("#f1f5f9")),
        ('BOX', (0,0), (-1,-1), 0.5, border_color),
        ('INNERGRID', (0,0), (-1,-1), 0.5, border_color),
        ('TOPPADDING', (0,0), (-1,-1), 3.5),
        ('BOTTOMPADDING', (0,0), (-1,-1), 3.5),
    ]))
    elements.append(t_prods)

    # ── Firmas / Pie ──────────────────────────────────────────────────────────
    elements.append(Spacer(1, 10 * mm))
    firmas_data = [
        [
            Paragraph("____________________________<br/>Firma Administrador / Gerente", cell_bold),
            Paragraph("____________________________<br/>Firma Auditoría / Control", cell_bold),
        ]
    ]
    t_firmas = Table(firmas_data, colWidths=[91 * mm, 91 * mm])
    t_firmas.setStyle(TableStyle([
        ('ALIGN', (0,0), (-1,-1), 'CENTER'),
        ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
    ]))
    elements.append(KeepTogether(t_firmas))

    doc.build(elements)
    return destino


def exportar_ventas_csv(
    session: Session,
    fecha_inicio: datetime,
    fecha_fin: datetime,
    usuario_id: int | None = None,
    destino: Path | None = None,
) -> Path:
    """Exporta el detalle de todas las ventas del período a formato CSV compatible con Excel."""
    if destino is None:
        rep_dir = Path("reportes")
        rep_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        destino = rep_dir / f"export_ventas_{ts}.csv"

    query = (
        _query_ventas_completadas(session, fecha_inicio, fecha_fin, usuario_id)
        .options(
            joinedload(Venta.usuario),
            joinedload(Venta.cliente),
            joinedload(Venta.detalles).joinedload(DetalleVenta.producto),
        )
        .order_by(Venta.fecha.desc())
    )

    ventas = query.all()

    with open(str(destino), mode="w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f, delimiter=";")
        # Encabezado
        writer.writerow([
            "Nro_Transaccion", "Fecha", "Hora", "Cajero",
            "Cliente_NIT", "Cliente_RazonSocial", "Metodo_Pago",
            "Codigo_Barras", "Descripcion_Producto", "Cantidad",
            "Precio_Unitario_Bs", "Subtotal_Bs", "Total_Venta_Bs"
        ])

        for v in ventas:
            f_fecha = v.fecha.strftime("%d/%m/%Y")
            f_hora = v.fecha.strftime("%H:%M:%S")
            cajero = v.usuario.username if v.usuario else "Desconocido"
            nit = v.cliente.nit if v.cliente else "0"
            cliente = v.cliente.razon_social if v.cliente else "Público General"
            metodo = v.metodo_pago
            total_v = f"{v.total_bs:.2f}"

            for d in v.detalles:
                prod = d.producto
                cod = prod.codigo_barras if prod else ""
                desc = prod.descripcion if prod else ""
                cant = f"{d.cantidad:.3f}"
                pu = f"{d.precio_unitario_bs:.2f}"
                sub = f"{d.subtotal_bs:.2f}"

                writer.writerow([
                    v.numero_transaccion, f_fecha, f_hora, cajero,
                    nit, cliente, metodo, cod, desc, cant, pu, sub, total_v
                ])

    return destino


def exportar_ventas_xlsx(
    session: Session,
    fecha_inicio: datetime,
    fecha_fin: datetime,
    usuario_id: int | None = None,
    destino: Path | None = None,
) -> Path:
    """
    Exporta el detalle de todas las ventas del período a un archivo .xlsx real.

    Mantiene las mismas columnas que la exportación CSV, pero con formato de
    Excel: encabezados fijos, filtros, anchos automáticos y valores numéricos
    reales (no texto), para que se puedan sumar y ordenar en Excel.
    """
    if destino is None:
        rep_dir = Path("reportes")
        rep_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        destino = rep_dir / f"export_ventas_{ts}.xlsx"
    destino = Path(destino)
    if destino.suffix.lower() != ".xlsx":
        destino = destino.with_suffix(".xlsx")

    query = (
        session.query(Venta)
        .options(
            joinedload(Venta.usuario),
            joinedload(Venta.cliente),
            joinedload(Venta.detalles).joinedload(DetalleVenta.producto),
        )
        .filter(Venta.fecha >= fecha_inicio, Venta.fecha <= fecha_fin)
        .filter(Venta.estado == Venta.ESTADO_COMPLETADA)
        .order_by(Venta.fecha.desc())
    )
    if usuario_id:
        query = query.filter(Venta.usuario_id == usuario_id)

    ventas = query.all()

    try:
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        # Respaldo: si openpyxl no está instalado, se genera un CSV.
        return exportar_ventas_csv(
            session, fecha_inicio, fecha_fin, usuario_id,
            destino.with_suffix(".csv"),
        )

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Ventas Detalladas"

    encabezados = [
        "N° Transacción", "Fecha", "Hora", "Cajero",
        "Cliente NIT", "Cliente Razón Social", "Método de Pago",
        "Código de Barras", "Descripción Producto", "Cantidad",
        "Precio Unitario (Bs)", "Subtotal (Bs)", "Total Venta (Bs)",
    ]
    ws.append(encabezados)

    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    for col in range(1, len(encabezados) + 1):
        cell = ws.cell(row=1, column=col)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border

    for v in ventas:
        f_fecha = v.fecha.strftime("%d/%m/%Y")
        f_hora = v.fecha.strftime("%H:%M:%S")
        cajero = v.usuario.username if v.usuario else "Desconocido"
        nit = v.cliente.nit if v.cliente else "0"
        cliente = v.cliente.razon_social if v.cliente else "Público General"
        metodo = v.metodo_pago
        total_v = float(v.total_bs)

        for d in v.detalles:
            prod = d.producto
            ws.append([
                v.numero_transaccion, f_fecha, f_hora, cajero,
                nit, cliente, metodo,
                prod.codigo_barras if prod else "",
                prod.descripcion if prod else "",
                float(d.cantidad),
                float(d.precio_unitario_bs),
                float(d.subtotal_bs),
                total_v,
            ])

    # Formatos numéricos y alineación
    for fila in ws.iter_rows(min_row=2, max_row=ws.max_row):
        for celda in fila:
            celda.border = border
        fila[9].number_format = "0.000"   # Cantidad
        fila[10].number_format = "0.00"   # Precio unitario
        fila[11].number_format = "0.00"   # Subtotal
        fila[12].number_format = "0.00"   # Total venta

    # Anchos de columna
    anchos = {
        1: 14, 2: 12, 3: 10, 4: 16, 5: 14, 6: 28, 7: 16,
        8: 18, 9: 34, 10: 10, 11: 18, 12: 14, 13: 16,
    }
    for col, ancho in anchos.items():
        ws.column_dimensions[get_column_letter(col)].width = ancho

    ws.freeze_panes = "A2"
    if ws.max_row >= 2:
        ws.auto_filter.ref = f"A1:M{ws.max_row}"

    wb.save(str(destino))
    return destino
