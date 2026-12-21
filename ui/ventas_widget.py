import os
import calendar
from datetime import datetime, date
from decimal import Decimal

from PyQt5.QtCore import Qt, QDate, QTimer, pyqtSignal
from PyQt5.QtGui import QFont, QColor
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QTableWidget, QTableWidgetItem,
    QHeaderView, QMessageBox, QAbstractItemView, QSplitter,
    QFrame, QDialog, QScrollArea, QComboBox, QDateEdit, QFileDialog,
    QFormLayout, QSizePolicy, QInputDialog,
)
from sqlalchemy import String, case, cast, func, or_
from sqlalchemy.orm import joinedload

from database import SessionLocal
from models.venta import Venta, DetalleVenta
from models.usuario import Usuario
from models.cliente import Cliente
from models.caja import SesionCaja
from services.venta_service import (
    anular_venta,
    cambiar_metodo_pago,
    PermisoDenegadoError,
    VentaNoEditableError,
)
from services.reporte_service import expresion_total_ventas_centavos
from services.ticket_service import generar_ticket_pdf, construir_layout_ticket
from services.print_service import imprimir_layout
from services.export_service import exportar_ventas_excel, exportar_ventas_pdf
from config import CURRENCY, APP_NAME, PAGE_SIZE
from services.log_service import obtener_logger
from ui.avisos import mostrar_aviso_secundario
from ui.styles import PALETTE, configurar_calendario_elegante, normalizar_botones, igualar_fila
from ui.qr_dialog import VisualizadorImagenDialog
from ui.trabajo_async import ControladorTrabajo

logger = obtener_logger("ui.ventas")


def _query_ventas_filtradas_sql(session, params: dict, columnas=None):
    """Consulta SQL con los filtros del listado, usable desde cualquier sesión."""
    if columnas is None:
        query = session.query(Venta)
    else:
        query = session.query(*columnas)
    inicio = params.get("inicio")
    fin = params.get("fin")
    usuario_id = params.get("usuario_id")
    if usuario_id is not None:
        query = query.filter(Venta.usuario_id == usuario_id)
    if inicio and fin:
        query = query.filter(Venta.fecha >= inicio, Venta.fecha <= fin)

    filtro_txt = params.get("texto") or ""
    if filtro_txt:
        like = f"%{filtro_txt}%"
        query = (
            query.outerjoin(Usuario, Usuario.id == Venta.usuario_id)
            .outerjoin(Cliente, Cliente.id == Venta.cliente_id)
            .filter(or_(
                cast(Venta.numero_transaccion, String).ilike(like),
                Usuario.username.ilike(like),
                Cliente.razon_social.ilike(like),
                Cliente.nit.ilike(like),
                Venta.metodo_pago.ilike(like),
                Venta.estado.ilike(like),
                func.strftime("%d/%m/%Y", Venta.fecha).ilike(like),
            ))
        )
    return query


def _cargar_ventas_para_exportar(session, params: dict) -> list[Venta]:
    """Carga todas las ventas del filtro (no solo la página) en la sesión dada."""
    return (
        _query_ventas_filtradas_sql(session, params)
        .options(
            joinedload(Venta.usuario),
            joinedload(Venta.cliente),
            joinedload(Venta.detalles).joinedload(DetalleVenta.producto),
        )
        .order_by(Venta.fecha.desc(), Venta.id.desc())
        .all()
    )


def _crear_kpi_card(titulo: str, valor_init: str, color_hex: str, subtexto: str = "") -> tuple[QFrame, QLabel, QLabel]:
    card = QFrame()
    card.setObjectName("card")
    card.setStyleSheet("""
        QFrame#card {
            background-color: #1e293b;
            border: 1px solid #334155;
            border-radius: 10px;
        }
    """)
    lay = QVBoxLayout(card)
    lay.setContentsMargins(16, 12, 16, 12)
    lay.setSpacing(4)

    lbl_t = QLabel(titulo)
    lbl_t.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: bold; text-transform: uppercase; letter-spacing: 0.5px;")

    lbl_v = QLabel(valor_init)
    lbl_v.setStyleSheet(f"color: {color_hex}; font-size: 20px; font-weight: bold;")

    lbl_s = QLabel(subtexto)
    lbl_s.setStyleSheet("color: #64748b; font-size: 11px;")

    lay.addWidget(lbl_t)
    lay.addWidget(lbl_v)
    if subtexto:
        lay.addWidget(lbl_s)

    return card, lbl_v, lbl_s


class DetalleVentaDialog(QDialog):
    """Muestra el detalle de una venta."""

    def __init__(self, venta: Venta, parent=None):
        super().__init__(parent)
        self.venta = venta
        self.setWindowTitle(f"Venta #{venta.numero_transaccion}")
        self.setMinimumSize(560, 460)
        self._build_ui()
        normalizar_botones(self)

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setSpacing(10)
        lay.setContentsMargins(20, 20, 20, 20)

        # Info cabecera
        v = self.venta
        metodo_desc = "Mixto (QR + Efectivo)" if v.metodo_pago == "mixto" else v.metodo_pago.capitalize()
        qr_extra = ""
        if v.metodo_pago in ("QR", "qr") or v.qr_confirmado:
            qr_extra += "<br><b>Pago QR:</b> <span style='color:#22c55e; font-weight:bold;'>✓ Verificado y Confirmado</span>"
            if v.referencia_pago:
                qr_extra += f" &nbsp;|&nbsp; <b>Ref:</b> {v.referencia_pago}"

        obs_html = f"<br><b>Detalle pago:</b> {v.observacion}" if v.observacion else ""

        audit_html = ""
        fecha_ed = getattr(v, "fecha_edicion", None)
        if fecha_ed:
            editor = None
            try:
                editor = v.editado_por.username if getattr(v, "editado_por", None) else None
            except Exception:
                logger.warning(
                    "No se pudo leer el usuario que editó la venta #%s.",
                    getattr(v, "id", "?"), exc_info=True,
                )
                editor = None
            if not editor:
                editor = f"ID {v.editado_por_id}" if getattr(v, "editado_por_id", None) else "administrador"
            original = getattr(v, "metodo_pago_original", None) or "?"
            audit_html = (
                f"<br><b>Método editado:</b> {original.capitalize()} → {v.metodo_pago.capitalize()}"
                f" por {editor} el {fecha_ed.strftime('%d/%m/%Y %H:%M')}"
            )
            if getattr(v, "motivo_edicion", None):
                audit_html += f"<br><b>Motivo:</b> {v.motivo_edicion}"

        fecha_an = getattr(v, "fecha_anulacion", None)
        if fecha_an or getattr(v, "motivo_anulacion", None):
            anulador = None
            try:
                anulador = v.anulado_por.username if getattr(v, "anulado_por", None) else None
            except Exception:
                logger.warning(
                    "No se pudo leer el usuario que anuló la venta #%s.",
                    getattr(v, "id", "?"), exc_info=True,
                )
                anulador = None
            if not anulador:
                anulador = f"ID {v.anulado_por_id}" if getattr(v, "anulado_por_id", None) else "administrador"
            cuando = fecha_an.strftime('%d/%m/%Y %H:%M') if fecha_an else "-"
            audit_html += f"<br><b>Anulada:</b> por {anulador} el {cuando}"
            if getattr(v, "motivo_anulacion", None):
                audit_html += f"<br><b>Motivo de anulación:</b> {v.motivo_anulacion}"

        info = (
            f"<b>Transacción:</b> #{v.numero_transaccion} &nbsp;&nbsp; "
            f"<b>Fecha:</b> {v.fecha.strftime('%d/%m/%Y %H:%M')}<br>"
            f"<b>Estado:</b> <span style='color:{'#22c55e' if v.estado == 'completada' else '#ef4444'}; font-weight: bold;'>{v.estado.upper()}</span><br>"
            f"<b>Cajero:</b> {v.usuario.username if v.usuario else '-'}<br>"
            f"<b>Cliente:</b> {v.cliente.razon_social + ' (' + v.cliente.nit + ')' if v.cliente else 'Sin cliente'}<br>"
            f"<b>Método de pago:</b> {metodo_desc}{qr_extra}{obs_html}{audit_html}"
        )
        lbl_info = QLabel(info)
        lbl_info.setTextFormat(Qt.RichText)
        lbl_info.setStyleSheet("background: transparent;")
        lay.addWidget(lbl_info)

        # Botón para ver comprobante si existe
        if v.comprobante_pago:
            btn_comp = QPushButton("📎 Ver Comprobante / Captura de Pago Adjunto")
            btn_comp.setFixedHeight(34)
            btn_comp.setCursor(Qt.PointingHandCursor)
            btn_comp.setStyleSheet(f"""
                QPushButton {{
                    background: {PALETTE['bg_hover']};
                    color: {PALETTE['accent']};
                    border: 1px solid {PALETTE['border']};
                    border-radius: 6px;
                    font-size: 12px;
                    font-weight: bold;
                }}
                QPushButton:hover {{
                    background: {PALETTE['accent']};
                    color: #ffffff;
                }}
            """)
            btn_comp.clicked.connect(lambda: VisualizadorImagenDialog(
                v.comprobante_pago,
                titulo=f"Comprobante Venta #{v.numero_transaccion}",
                parent=self
            ).exec())
            lay.addWidget(btn_comp)

        # Tabla de detalle
        tabla = QTableWidget(len(v.detalles), 5)
        tabla.setHorizontalHeaderLabels(["Código", "Descripción", "Cant.", f"P. Venta {CURRENCY}", f"Subtotal {CURRENCY}"])
        tabla.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        tabla.setEditTriggers(QAbstractItemView.NoEditTriggers)
        tabla.verticalHeader().setVisible(False)
        tabla.setAlternatingRowColors(True)

        for i, d in enumerate(v.detalles):
            tabla.setItem(i, 0, QTableWidgetItem(d.producto.codigo_barras if d.producto else ""))
            tabla.setItem(i, 1, QTableWidgetItem(d.producto.descripcion if d.producto else ""))
            tabla.setItem(i, 2, QTableWidgetItem(f"{d.cantidad:.3f} {d.producto.unidad_medida if d.producto else ''}"))
            tabla.setItem(i, 3, QTableWidgetItem(f"{d.precio_unitario_bs:.2f}"))
            tabla.setItem(i, 4, QTableWidgetItem(f"{d.subtotal_bs:.2f}"))

        lay.addWidget(tabla, 1)

        # Total
        lbl_total = QLabel(f"TOTAL: {CURRENCY} {v.total_bs:.2f}")
        lbl_total.setObjectName("total_amount")
        lbl_total.setAlignment(Qt.AlignRight)
        lay.addWidget(lbl_total)

        btn_close = QPushButton("Cerrar")
        btn_close.clicked.connect(self.accept)
        lay.addWidget(btn_close)


class EditarMetodoPagoDialog(QDialog):
    """Permite a un administrador corregir el método de pago de una venta."""

    def __init__(self, venta: Venta, bloqueada: bool = False,
                 motivo_bloqueo: str = "", parent=None):
        super().__init__(parent)
        self.venta = venta
        self._bloqueada = bloqueada
        self.setWindowTitle(f"Editar método de pago · Venta #{venta.numero_transaccion}")
        self.setMinimumWidth(440)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self._build_ui(motivo_bloqueo)

    def _build_ui(self, motivo_bloqueo: str):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 20)
        lay.setSpacing(14)

        titulo = QLabel("✏ Corregir método de pago")
        titulo.setStyleSheet("font-size: 16px; font-weight: bold;")
        lay.addWidget(titulo)

        actual = "Mixto (QR + Efectivo)" if self.venta.metodo_pago == "mixto" else self.venta.metodo_pago.capitalize()
        lbl_actual = QLabel(
            f"Venta #{self.venta.numero_transaccion} · "
            f"Total {CURRENCY} {self.venta.total_bs:.2f}\n"
            f"Método actual: {actual}"
        )
        lbl_actual.setStyleSheet("font-size: 13px;")
        lay.addWidget(lbl_actual)

        form = QFormLayout()
        form.setSpacing(10)

        self.combo_metodo = QComboBox()
        self.combo_metodo.setFixedHeight(36)
        opciones = [
            ("Efectivo", "efectivo"),
            ("Tarjeta", "tarjeta"),
            ("Transferencia", "transferencia"),
            ("QR", "qr"),
        ]
        for texto, valor in opciones:
            self.combo_metodo.addItem(texto, valor)
        idx = self.combo_metodo.findData((self.venta.metodo_pago or "").lower())
        if idx >= 0:
            self.combo_metodo.setCurrentIndex(idx)
        form.addRow("Nuevo método:", self.combo_metodo)

        self.input_motivo = QLineEdit()
        self.input_motivo.setFixedHeight(36)
        self.input_motivo.setPlaceholderText("Motivo del cambio (recomendado)")
        form.addRow("Motivo:", self.input_motivo)
        lay.addLayout(form)

        if self._bloqueada:
            aviso = QLabel(f"⚠ {motivo_bloqueo}")
            aviso.setWordWrap(True)
            aviso.setStyleSheet(
                f"color: {PALETTE['danger']}; font-weight: bold; "
                f"background: rgba(239, 68, 68, 0.12); border: 1px solid {PALETTE['danger']}; "
                "border-radius: 8px; padding: 10px;"
            )
            lay.addWidget(aviso)

        botones = QHBoxLayout()
        botones.setSpacing(12)
        botones.addStretch()

        # Ambos botones comparten exactamente el mismo tamaño para que la
        # botonera se vea equilibrada.
        btn_cancelar = QPushButton("Cancelar")
        btn_cancelar.clicked.connect(self.reject)
        botones.addWidget(btn_cancelar)

        self.btn_guardar = QPushButton("Guardar")
        self.btn_guardar.setToolTip("Guardar cambio de método de pago")
        self.btn_guardar.setDefault(True)
        self.btn_guardar.setEnabled(not self._bloqueada)
        self.btn_guardar.setStyleSheet(
            f"background: {PALETTE['accent']}; color: white; font-weight: bold; "
            "border: none; border-radius: 8px; padding: 0 18px;"
        )
        self.btn_guardar.clicked.connect(self.accept)
        botones.addWidget(self.btn_guardar)
        lay.addLayout(botones)
        normalizar_botones(self)
        igualar_fila(botones, btn_cancelar, self.btn_guardar,
                     colores=("standard", "success"), max_ancho=200)

    def datos(self) -> tuple[str, str]:
        return (
            self.combo_metodo.currentData(),
            self.input_motivo.text().strip(),
        )


class VentasWidget(QWidget):
    """Panel de historial de ventas con filtros por Día, Mes y Año, métricas y exportación a PDF/Excel."""

    datos_actualizados = pyqtSignal(str)

    def __init__(self, usuario: Usuario, parent=None):
        super().__init__(parent)
        self.usuario = usuario
        self.session = SessionLocal()
        self._session_factory = SessionLocal
        self._trabajo = ControladorTrabajo(self)
        self._pagina_actual = 1
        self._total_registros = 0
        self._build_ui()

    def actualizar(self):
        """Refresca el historial conservando los filtros y la búsqueda actuales."""
        try:
            self.session.expire_all()
        except Exception:
            logger.exception("No se pudo refrescar la sesión de ventas.")
            mostrar_aviso_secundario(
                self, "No se pudo refrescar la sesión de ventas; el detalle quedó en el registro."
            )
        self._cargar_ventas()

    def _build_ui(self):
        self._timer_busqueda = QTimer(self)
        self._timer_busqueda.setSingleShot(True)
        self._timer_busqueda.setInterval(300)
        self._timer_busqueda.timeout.connect(self._buscar_ahora)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(14)

        # ── 1. Barra de Título y Botones de Exportación ───────────────────────
        hdr = QHBoxLayout()
        lbl_tit = QLabel("HISTORIAL DE VENTAS")
        lbl_tit.setFont(QFont("Segoe UI", 15, QFont.Bold))
        lbl_tit.setStyleSheet("color: #ffffff; letter-spacing: 0.5px;")
        hdr.addWidget(lbl_tit)
        hdr.addStretch()

        # Botón Exportar Excel
        self.btn_export_excel = QPushButton("Excel")
        self.btn_export_excel.setToolTip("Exportar ventas a Excel")
        self.btn_export_excel.setFixedHeight(36)
        self.btn_export_excel.setCursor(Qt.PointingHandCursor)
        self.btn_export_excel.setStyleSheet("""
            QPushButton {
                background-color: #065f46;
                color: #ffffff;
                border: 1.5px solid #10b981;
                border-radius: 6px;
                padding: 0 16px;
                font-size: 13px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #047857;
            }
        """)
        self.btn_export_excel.clicked.connect(self._exportar_excel)
        hdr.addWidget(self.btn_export_excel)

        # Botón Exportar PDF
        self.btn_export_pdf = QPushButton("PDF")
        self.btn_export_pdf.setToolTip("Exportar ventas a PDF")
        self.btn_export_pdf.setFixedHeight(36)
        self.btn_export_pdf.setCursor(Qt.PointingHandCursor)
        self.btn_export_pdf.setStyleSheet("""
            QPushButton {
                background-color: #9f1239;
                color: #ffffff;
                border: 1.5px solid #f43f5e;
                border-radius: 6px;
                padding: 0 16px;
                font-size: 13px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #be123c;
            }
        """)
        self.btn_export_pdf.clicked.connect(self._exportar_pdf)
        hdr.addWidget(self.btn_export_pdf)

        lay.addLayout(hdr)

        # ── 2. Tarjetas KPI Resumen ──────────────────────────────────────────
        kpis_lay = QHBoxLayout()
        kpis_lay.setSpacing(14)

        card1, self.lbl_kpi_total, self.lbl_kpi_total_sub = _crear_kpi_card("Total Recaudado (Válido)", f"{CURRENCY} 0.00", "#10b981", "Ventas completadas")
        card2, self.lbl_kpi_cant, self.lbl_kpi_cant_sub = _crear_kpi_card("Ventas Completadas", "0", "#38bdf8", "Transacciones exitosas")
        card3, self.lbl_kpi_anul, self.lbl_kpi_anul_sub = _crear_kpi_card("Ventas Anuladas", "0", "#ef4444", "Operaciones revertidas")

        kpis_lay.addWidget(card1)
        kpis_lay.addWidget(card2)
        kpis_lay.addWidget(card3)
        lay.addLayout(kpis_lay)

        # ── 3. Barra de Filtros (Día, Mes, Año, Búsqueda) ────────────────────
        filter_frame = QFrame()
        filter_frame.setObjectName("card")
        filter_frame.setStyleSheet("background-color: #1e293b; border: 1px solid #334155; border-radius: 8px;")
        filter_lay = QHBoxLayout(filter_frame)
        filter_lay.setContentsMargins(14, 10, 14, 10)
        filter_lay.setSpacing(10)

        lbl_filtro = QLabel("Filtrar por:")
        lbl_filtro.setStyleSheet("font-weight: bold; color: #e2e8f0; font-size: 13px;")
        filter_lay.addWidget(lbl_filtro)

        self.combo_periodo = QComboBox()
        self.combo_periodo.setFixedHeight(34)
        self.combo_periodo.addItems([
            "Todos los registros",
            "Hoy",
            "Por Día",
            "Por Mes",
            "Por Año",
        ])
        # Punto 7: Ventas abre en el período "Hoy" por defecto.
        self.combo_periodo.setCurrentText("Hoy")
        self.combo_periodo.currentIndexChanged.connect(self._on_periodo_cambiado)
        filter_lay.addWidget(self.combo_periodo)

        # Selector de Fecha (Día / Hoy)
        self.date_picker = QDateEdit()
        self.date_picker.setFixedHeight(34)
        self.date_picker.setFixedWidth(130)
        self.date_picker.setCalendarPopup(True)
        self.date_picker.setDate(QDate.currentDate())
        self.date_picker.setDisplayFormat("dd/MM/yyyy")
        configurar_calendario_elegante(self.date_picker)
        self.date_picker.dateChanged.connect(self._cargar_desde_filtro)
        filter_lay.addWidget(self.date_picker)

        # Selector de Mes
        self.combo_mes = QComboBox()
        self.combo_mes.setFixedHeight(34)
        meses = ["Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
                 "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"]
        self.combo_mes.addItems(meses)
        self.combo_mes.setCurrentIndex(datetime.now().month - 1)
        self.combo_mes.currentIndexChanged.connect(self._cargar_desde_filtro)
        filter_lay.addWidget(self.combo_mes)

        # Selector de Año
        self.combo_anio = QComboBox()
        self.combo_anio.setFixedHeight(34)
        current_year = datetime.now().year
        for y in range(current_year - 5, current_year + 3):
            self.combo_anio.addItem(str(y))
        self.combo_anio.setCurrentText(str(current_year))
        self.combo_anio.currentIndexChanged.connect(self._cargar_desde_filtro)
        filter_lay.addWidget(self.combo_anio)

        filter_lay.addStretch()

        # Búsqueda por texto en tiempo real
        self.input_buscar = QLineEdit()
        self.input_buscar.setFixedHeight(34)
        self.input_buscar.setFixedWidth(270)
        self.input_buscar.setPlaceholderText("🔍 Buscar N° trans., cliente, cajero...")
        self.input_buscar.textChanged.connect(self._on_texto_busqueda)
        filter_lay.addWidget(self.input_buscar)

        lay.addWidget(filter_frame)

        # ── 4. Tabla de Ventas ───────────────────────────────────────────────
        self.tabla = QTableWidget(0, 8)
        self.tabla.setHorizontalHeaderLabels([
            "N° Trans.", "Fecha y Hora", "Cajero", "Cliente", "NIT / CI",
            "Método", f"Total {CURRENCY}", "Estado"
        ])
        header = self.tabla.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setSectionResizeMode(3, QHeaderView.Stretch)
        self.tabla.setColumnWidth(0, 95)
        self.tabla.setColumnWidth(1, 140)
        self.tabla.setColumnWidth(2, 110)
        self.tabla.setColumnWidth(4, 105)
        self.tabla.setColumnWidth(5, 145)
        self.tabla.setColumnWidth(6, 115)
        self.tabla.setColumnWidth(7, 115)

        self.tabla.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tabla.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tabla.setAlternatingRowColors(True)
        self.tabla.verticalHeader().setVisible(False)
        self.tabla.doubleClicked.connect(self._ver_detalle)
        lay.addWidget(self.tabla, 1)

        # ── 5. Botones de Acción Inferiores ──────────────────────────────────
        btn_row = QHBoxLayout()
        btn_ver = QPushButton("Ver detalle")
        btn_ver.setFixedHeight(34)
        btn_ver.setCursor(Qt.PointingHandCursor)
        btn_ver.setStyleSheet("""
            QPushButton {
                background-color: #334155;
                color: #ffffff;
                border: 1px solid #475569;
                border-radius: 6px;
                padding: 0 16px;
                font-weight: 600;
                font-size: 13px;
            }
            QPushButton:hover {
                background-color: #475569;
            }
        """)
        btn_ver.clicked.connect(self._ver_detalle)
        btn_row.addWidget(btn_ver)

        btn_ticket = QPushButton("Ver ticket")
        btn_ticket.setToolTip("Reimprimir ticket")
        btn_ticket.setFixedHeight(34)
        btn_ticket.setCursor(Qt.PointingHandCursor)
        btn_ticket.setStyleSheet("""
            QPushButton {
                background-color: #1e293b;
                color: #38bdf8;
                border: 1px solid #0284c7;
                border-radius: 6px;
                padding: 0 16px;
                font-weight: 600;
                font-size: 13px;
            }
            QPushButton:hover {
                background-color: #0284c7;
                color: #ffffff;
            }
        """)
        btn_ticket.clicked.connect(self._reimprimir)
        btn_row.addWidget(btn_ticket)

        btn_imprimir = QPushButton("Imprimir")
        btn_imprimir.setToolTip("Imprimir ticket directamente")
        btn_imprimir.setFixedHeight(34)
        btn_imprimir.setCursor(Qt.PointingHandCursor)
        btn_imprimir.setStyleSheet("""
            QPushButton {
                background-color: #1e293b;
                color: #34d399;
                border: 1px solid #059669;
                border-radius: 6px;
                padding: 0 16px;
                font-weight: 600;
                font-size: 13px;
            }
            QPushButton:hover {
                background-color: #059669;
                color: #ffffff;
            }
        """)
        btn_imprimir.clicked.connect(self._imprimir)
        btn_row.addWidget(btn_imprimir)
        btn_row.addStretch()

        btn_row2 = QHBoxLayout()

        btn_editar_pago = QPushButton("Editar pago")
        btn_editar_pago.setFixedHeight(34)
        btn_editar_pago.setCursor(Qt.PointingHandCursor)
        btn_editar_pago.setStyleSheet("""
            QPushButton {
                background-color: #1e293b;
                color: #fbbf24;
                border: 1px solid #d97706;
                border-radius: 6px;
                padding: 0 16px;
                font-weight: 600;
                font-size: 13px;
            }
            QPushButton:hover {
                background-color: #d97706;
                color: #ffffff;
            }
        """)
        btn_editar_pago.clicked.connect(self._editar_metodo_pago)
        btn_row2.addWidget(btn_editar_pago)
        if not self.usuario.es_admin():
            btn_editar_pago.hide()

        btn_anular = QPushButton("Anular")
        btn_anular.setToolTip("Anular venta")
        btn_anular.setObjectName("btn_danger")
        btn_anular.setFixedHeight(34)
        btn_anular.setCursor(Qt.PointingHandCursor)
        btn_anular.setStyleSheet("""
            QPushButton#btn_danger {
                background-color: rgba(239, 68, 68, 0.15);
                color: #f87171;
                border: 1.5px solid #ef4444;
                border-radius: 6px;
                padding: 0 16px;
                font-weight: bold;
                font-size: 13px;
            }
            QPushButton#btn_danger:hover {
                background-color: #ef4444;
                color: #ffffff;
            }
        """)
        btn_anular.clicked.connect(self._anular)
        btn_row2.addWidget(btn_anular)

        if not self.usuario.es_admin():
            btn_anular.hide()

        btn_row2.addStretch()
        estilo_pag = """
            QPushButton {
                background-color: #1e293b;
                color: #e2e8f0;
                border: 1px solid #475569;
                border-radius: 6px;
                padding: 0 12px;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: #334155; }
            QPushButton:disabled { color: #64748b; border-color: #334155; }
        """
        self.btn_anterior = QPushButton("◀ Anterior")
        self.btn_anterior.setFixedHeight(34)
        self.btn_anterior.setCursor(Qt.PointingHandCursor)
        self.btn_anterior.setStyleSheet(estilo_pag)
        self.btn_anterior.clicked.connect(lambda: self._cambiar_pagina(-1))
        btn_row2.addWidget(self.btn_anterior)

        self.btn_siguiente = QPushButton("Siguiente ▶")
        self.btn_siguiente.setFixedHeight(34)
        self.btn_siguiente.setCursor(Qt.PointingHandCursor)
        self.btn_siguiente.setStyleSheet(estilo_pag)
        self.btn_siguiente.clicked.connect(lambda: self._cambiar_pagina(1))
        btn_row2.addWidget(self.btn_siguiente)

        self.lbl_conteo = QLabel("Mostrando 0 ventas")
        self.lbl_conteo.setStyleSheet("color: #94a3b8; font-size: 12px; font-weight: 500;")
        btn_row2.addWidget(self.lbl_conteo)

        lay.addLayout(btn_row)
        lay.addLayout(btn_row2)
        normalizar_botones(self)
        igualar_fila(hdr, self.btn_export_excel, self.btn_export_pdf,
                     tipo="standard", max_ancho=180)
        igualar_fila(btn_row, btn_ver, btn_ticket, btn_imprimir,
                     tipo="standard", max_ancho=180)
        igualar_fila(btn_row2, btn_editar_pago, btn_anular,
                     tipo="standard", colores=("standard", "danger"), max_ancho=180)

        # Inicializar visibilidad de controles de filtro
        self._on_periodo_cambiado()

    def _on_periodo_cambiado(self):
        modo = self.combo_periodo.currentText()
        if modo == "Todos los registros":
            self.date_picker.hide()
            self.combo_mes.hide()
            self.combo_anio.hide()
        elif modo == "Hoy":
            self.date_picker.show()
            self.date_picker.setEnabled(False)
            self.date_picker.setDate(QDate.currentDate())
            self.combo_mes.hide()
            self.combo_anio.hide()
        elif modo in ("Por Día", "Por Día específico"):
            self.date_picker.show()
            self.date_picker.setEnabled(True)
            self.combo_mes.hide()
            self.combo_anio.hide()
        elif modo == "Por Mes":
            self.date_picker.hide()
            self.combo_mes.show()
            self.combo_anio.show()
        elif modo == "Por Año":
            self.date_picker.hide()
            self.combo_mes.hide()
            self.combo_anio.show()

        if hasattr(self, "tabla"):
            self._cargar_desde_filtro()

    def _obtener_fechas_filtro(self) -> tuple[datetime | None, datetime | None, str]:
        modo = self.combo_periodo.currentText()
        now = datetime.now()

        if modo == "Hoy":
            inicio = datetime(now.year, now.month, now.day, 0, 0, 0)
            fin = datetime(now.year, now.month, now.day, 23, 59, 59)
            return inicio, fin, f"Hoy ({inicio.strftime('%d/%m/%Y')})"

        elif modo in ("Por Día", "Por Día específico"):
            qdate = self.date_picker.date()
            d = date(qdate.year(), qdate.month(), qdate.day())
            inicio = datetime(d.year, d.month, d.day, 0, 0, 0)
            fin = datetime(d.year, d.month, d.day, 23, 59, 59)
            return inicio, fin, f"Día {inicio.strftime('%d/%m/%Y')}"

        elif modo == "Por Mes":
            mes = self.combo_mes.currentIndex() + 1
            anio = int(self.combo_anio.currentText())
            inicio = datetime(anio, mes, 1, 0, 0, 0)
            _, last_day = calendar.monthrange(anio, mes)
            fin = datetime(anio, mes, last_day, 23, 59, 59)
            mes_nom = self.combo_mes.currentText()
            return inicio, fin, f"{mes_nom} {anio}"

        elif modo == "Por Año":
            anio = int(self.combo_anio.currentText())
            inicio = datetime(anio, 1, 1, 0, 0, 0)
            fin = datetime(anio, 12, 31, 23, 59, 59)
            return inicio, fin, f"Año {anio}"

        else:
            return None, None, "Todos los registros"

    def _parametros_filtro(self) -> dict:
        inicio, fin, periodo_str = self._obtener_fechas_filtro()
        return {
            "inicio": inicio,
            "fin": fin,
            "periodo_str": periodo_str,
            "usuario_id": None if self.usuario.es_admin() else self.usuario.id,
            "texto": self.input_buscar.text().strip(),
        }

    def _query_ventas_filtradas(self, columnas=None):
        """Consulta base con todos los filtros del listado (sin paginar)."""
        return _query_ventas_filtradas_sql(
            self.session, self._parametros_filtro(), columnas
        )

    def _cargar_desde_filtro(self):
        """Al cambiar un filtro se detiene la espera y se vuelve a la página 1."""
        self._timer_busqueda.stop()
        self._pagina_actual = 1
        self._cargar_ventas()

    def _on_texto_busqueda(self, _texto: str):
        self._timer_busqueda.start()

    def _buscar_ahora(self):
        self._pagina_actual = 1
        self._cargar_ventas()

    def _cambiar_pagina(self, delta: int):
        total_paginas = max(1, (self._total_registros + PAGE_SIZE - 1) // PAGE_SIZE)
        destino = self._pagina_actual + delta
        if 1 <= destino <= total_paginas:
            self._pagina_actual = destino
            self._cargar_ventas()

    def _cargar_ventas(self):
        _, _, periodo_str = self._obtener_fechas_filtro()
        base = self._query_ventas_filtradas([Venta.id, Venta.estado]).subquery()
        total, cant_completadas = self.session.query(
            func.count(base.c.id),
            func.coalesce(func.sum(case(
                (base.c.estado == Venta.ESTADO_COMPLETADA, 1), else_=0
            )), 0),
        ).select_from(base).one()
        total = int(total or 0)
        cant_completadas = int(cant_completadas or 0)
        cant_anuladas = total - cant_completadas

        total_num = self.session.query(
            expresion_total_ventas_centavos()
        ).select_from(DetalleVenta).join(
            base, base.c.id == DetalleVenta.venta_id
        ).filter(base.c.estado == Venta.ESTADO_COMPLETADA).scalar()
        # Subtotal redondeado por línea, en centavos, dividido una sola vez.
        total_facturado = Decimal(int(total_num or 0)) / Decimal(100)

        self._total_registros = total
        total_paginas = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        if self._pagina_actual > total_paginas:
            self._pagina_actual = total_paginas
        offset = (self._pagina_actual - 1) * PAGE_SIZE
        ventas = (
            self._query_ventas_filtradas()
            .options(
                joinedload(Venta.usuario),
                joinedload(Venta.cliente),
                joinedload(Venta.detalles),
            )
            .order_by(Venta.fecha.desc(), Venta.id.desc())
            .limit(PAGE_SIZE)
            .offset(offset)
            .all()
        )

        self.lbl_kpi_total.setText(f"{CURRENCY} {total_facturado:,.2f}")
        self.lbl_kpi_cant.setText(f"{cant_completadas} ventas")
        self.lbl_kpi_anul.setText(f"{cant_anuladas} anuladas")

        # Cargar Tabla (solo la página actual)
        self.tabla.setRowCount(len(ventas))
        for i, v in enumerate(ventas):
            if v.metodo_pago == "mixto":
                metodo_str = "🔄 Mixto (QR✓+Efec)" if v.qr_confirmado else "🔄 Mixto"
            elif v.metodo_pago in ("QR", "qr"):
                metodo_str = "📱 QR (✓)" if v.qr_confirmado else "📱 QR"
            else:
                metodo_str = v.metodo_pago.capitalize()

            cli_nom = v.cliente.razon_social if v.cliente else "Sin cliente"
            cli_nit = v.cliente.nit if v.cliente else "-"
            cajero_nom = v.usuario.username if v.usuario else "-"

            it_trans = QTableWidgetItem(f"#{v.numero_transaccion}")
            it_trans.setTextAlignment(Qt.AlignCenter)
            self.tabla.setItem(i, 0, it_trans)

            it_fec = QTableWidgetItem(v.fecha.strftime("%d/%m/%Y %H:%M"))
            it_fec.setTextAlignment(Qt.AlignCenter)
            self.tabla.setItem(i, 1, it_fec)

            it_caj = QTableWidgetItem(cajero_nom)
            it_caj.setTextAlignment(Qt.AlignCenter)
            self.tabla.setItem(i, 2, it_caj)

            self.tabla.setItem(i, 3, QTableWidgetItem(cli_nom))

            it_nit = QTableWidgetItem(cli_nit)
            it_nit.setTextAlignment(Qt.AlignCenter)
            self.tabla.setItem(i, 4, it_nit)

            it_met = QTableWidgetItem(metodo_str)
            it_met.setTextAlignment(Qt.AlignCenter)
            self.tabla.setItem(i, 5, it_met)

            it_tot = QTableWidgetItem(f"{v.total_bs:,.2f}")
            it_tot.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            font_b = it_tot.font()
            font_b.setBold(True)
            it_tot.setFont(font_b)
            if v.estado == Venta.ESTADO_COMPLETADA:
                it_tot.setForeground(QColor("#10b981"))
            else:
                it_tot.setForeground(QColor("#64748b"))
            self.tabla.setItem(i, 6, it_tot)

            it_est = QTableWidgetItem(v.estado.upper())
            it_est.setTextAlignment(Qt.AlignCenter)
            font_est = it_est.font()
            font_est.setBold(True)
            it_est.setFont(font_est)
            if v.estado == Venta.ESTADO_COMPLETADA:
                it_est.setForeground(QColor("#10b981"))
            elif v.estado == Venta.ESTADO_ANULADA:
                it_est.setForeground(QColor("#ef4444"))
            self.tabla.setItem(i, 7, it_est)

            self.tabla.item(i, 0).setData(Qt.UserRole, v.id)

        if total == 0:
            texto_conteo = "0 de 0 | Pág. 1/1"
        else:
            texto_conteo = (
                f"{offset + 1}-{offset + len(ventas)} de {total} "
                f"| Pág. {self._pagina_actual}/{total_paginas}"
            )
        self.lbl_conteo.setText(texto_conteo)
        self.lbl_conteo.setToolTip(periodo_str)
        self.btn_anterior.setEnabled(self._pagina_actual > 1)
        self.btn_siguiente.setEnabled(self._pagina_actual < total_paginas)

    def _get_venta_seleccionada(self) -> Venta | None:
        row = self.tabla.currentRow()
        if row < 0:
            return None
        venta_id = self.tabla.item(row, 0).data(Qt.UserRole)
        return self.session.get(Venta, venta_id)

    def _ver_detalle(self):
        v = self._get_venta_seleccionada()
        if not v:
            QMessageBox.information(self, "Seleccionar", "Haga clic en una venta para ver su detalle.")
            return
        dlg = DetalleVentaDialog(v, parent=self)
        dlg.exec()

    def _reimprimir(self):
        v = self._get_venta_seleccionada()
        if not v:
            QMessageBox.information(self, "Seleccionar", "Haga clic en una venta para re-imprimir su ticket.")
            return
        try:
            pdf = generar_ticket_pdf(v)
            os.startfile(str(pdf))
        except Exception as e:
            QMessageBox.critical(self, "Error", f"No se pudo generar el ticket:\n{e}")

    def _imprimir(self):
        """Imprime el ticket de la venta seleccionada directamente con QPrinter."""
        v = self._get_venta_seleccionada()
        if not v:
            QMessageBox.information(self, "Seleccionar", "Haga clic en una venta para imprimir su ticket.")
            return
        try:
            layout = construir_layout_ticket(v)
        except Exception as e:
            QMessageBox.critical(self, "Error", f"No se pudo preparar el ticket:\n{e}")
            return
        try:
            imprimir_layout(layout, self)
        except Exception as e:
            QMessageBox.critical(self, "Error de impresión", f"No se pudo imprimir el ticket:\n{e}")

    def _editar_metodo_pago(self):
        """Permite al administrador corregir el método de pago de una venta."""
        if not self.usuario.es_admin():
            QMessageBox.warning(
                self, "Permiso denegado",
                "Solo un administrador puede cambiar el método de pago de una venta.",
            )
            return

        v = self._get_venta_seleccionada()
        if not v:
            QMessageBox.information(
                self, "Seleccionar",
                "Haga clic en una venta para cambiar su método de pago.",
            )
            return

        bloqueada = False
        motivo_bloqueo = ""
        if v.estado != Venta.ESTADO_COMPLETADA:
            bloqueada = True
            motivo_bloqueo = "Solo se pueden editar ventas con estado 'completada'."
        elif v.sesion_caja_id:
            sesion_caja = self.session.get(SesionCaja, v.sesion_caja_id)
            if sesion_caja is None:
                bloqueada = True
                motivo_bloqueo = "La venta está vinculada a una caja que ya no existe."
            elif sesion_caja.estado != SesionCaja.ESTADO_ABIERTA:
                bloqueada = True
                motivo_bloqueo = (
                    "La venta pertenece a una caja cerrada. "
                    "No se puede modificar su método de pago."
                )

        dlg = EditarMetodoPagoDialog(
            v, bloqueada=bloqueada, motivo_bloqueo=motivo_bloqueo, parent=self
        )
        if dlg.exec_() != QDialog.Accepted:
            return

        nuevo, motivo = dlg.datos()
        try:
            cambiar_metodo_pago(self.session, v, nuevo, self.usuario, motivo)
            self.session.commit()
        except (PermisoDenegadoError, VentaNoEditableError, ValueError) as e:
            self.session.rollback()
            QMessageBox.warning(self, "No se pudo editar", str(e))
            return
        except Exception as e:
            self.session.rollback()
            QMessageBox.critical(
                self, "Error",
                f"No se pudo cambiar el método de pago:\n{e}",
            )
            return

        QMessageBox.information(
            self, "Método actualizado",
            f"La venta #{v.numero_transaccion} ahora está registrada como "
            f"'{nuevo.capitalize()}'.",
        )
        self._cargar_ventas()
        self.datos_actualizados.emit("venta")

    def _anular(self):
        if not self.usuario.es_admin():
            QMessageBox.warning(
                self, "Permiso denegado",
                "Solo un administrador puede anular ventas.",
            )
            return

        v = self._get_venta_seleccionada()
        if not v:
            QMessageBox.information(self, "Seleccionar", "Haga clic en una venta para anularla.")
            return
        if v.estado == Venta.ESTADO_ANULADA:
            QMessageBox.information(self, "Info", "Esta venta ya está anulada.")
            return
        if v.sesion_caja_id:
            sesion_caja = self.session.get(SesionCaja, v.sesion_caja_id)
            if sesion_caja is None or sesion_caja.estado != SesionCaja.ESTADO_ABIERTA:
                QMessageBox.warning(
                    self, "Venta bloqueada",
                    "No se puede anular una venta cuya caja ya fue cerrada.",
                )
                return

        resp = QMessageBox.question(
            self, "Anular venta",
            f"¿Está seguro de anular la venta #{v.numero_transaccion} por {CURRENCY} {v.total_bs:.2f}?\n\n"
            "Se revertirá el stock de todos los productos incluidos en esta transacción.",
            QMessageBox.Yes | QMessageBox.No
        )
        if resp != QMessageBox.Yes:
            return

        motivo, ok = QInputDialog.getText(
            self,
            "Motivo de anulación",
            f"Indique el motivo para anular la venta #{v.numero_transaccion}:",
        )
        if not ok:
            return
        motivo = (motivo or "").strip()
        if not motivo:
            QMessageBox.warning(
                self, "Motivo requerido",
                "Debe indicar el motivo de la anulación.",
            )
            return

        try:
            anular_venta(self.session, v, self.usuario, motivo)
            self.session.commit()
            self.session.expire_all()
            self._cargar_ventas()
            self.datos_actualizados.emit("anulacion")
            QMessageBox.information(self, "Éxito", "La venta fue anulada y el stock fue revertido correctamente.")
        except (PermisoDenegadoError, VentaNoEditableError, ValueError) as e:
            self.session.rollback()
            QMessageBox.warning(self, "No se pudo anular", str(e))
        except Exception as e:
            self.session.rollback()
            QMessageBox.critical(self, "Error", f"No se pudo anular la venta:\n{e}")

    def _ventas_para_exportar(self) -> list[Venta]:
        """Todas las ventas que cumplen el filtro, no solo la página visible."""
        return _cargar_ventas_para_exportar(self.session, self._parametros_filtro())

    def _exportar_excel(self):
        if self._trabajo.activo:
            return
        params = self._parametros_filtro()
        periodo_str = params["periodo_str"]
        def_name = f"ventas_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        path, _ = QFileDialog.getSaveFileName(self, "Exportar Ventas a Excel", def_name, "Archivos Excel (*.xlsx)")
        if not path:
            return

        def tarea(session):
            ventas = _cargar_ventas_para_exportar(session, params)
            if not ventas:
                return False
            exportar_ventas_excel(ventas, path, periodo_str)
            return True

        def al_exito(hay_datos):
            if not hay_datos:
                QMessageBox.warning(self, "Sin Datos", "No hay ventas registradas en el período seleccionado para exportar.")
                return
            res = QMessageBox.question(
                self, "Exportación Exitosa",
                f"El reporte de ventas en Excel se guardó correctamente en:\n{path}\n\n¿Desea abrir el archivo ahora?",
                QMessageBox.Yes | QMessageBox.No
            )
            if res == QMessageBox.Yes:
                os.startfile(path)

        def al_error(error):
            QMessageBox.critical(self, "Error al Exportar", f"No se pudo generar el archivo Excel:\n{error}")

        self._trabajo.ejecutar(
            tarea, al_exito=al_exito, al_error=al_error,
            session_factory=self._session_factory,
        )

    def _exportar_pdf(self):
        if self._trabajo.activo:
            return
        params = self._parametros_filtro()
        periodo_str = params["periodo_str"]
        def_name = f"ventas_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
        path, _ = QFileDialog.getSaveFileName(self, "Exportar Ventas a PDF", def_name, "Archivos PDF (*.pdf)")
        if not path:
            return

        def tarea(session):
            ventas = _cargar_ventas_para_exportar(session, params)
            if not ventas:
                return False
            exportar_ventas_pdf(ventas, path, periodo_str)
            return True

        def al_exito(hay_datos):
            if not hay_datos:
                QMessageBox.warning(self, "Sin Datos", "No hay ventas registradas en el período seleccionado para exportar.")
                return
            res = QMessageBox.question(
                self, "Exportación Exitosa",
                f"El reporte de ventas en PDF se generó exitosamente en:\n{path}\n\n¿Desea abrir el documento ahora?",
                QMessageBox.Yes | QMessageBox.No
            )
            if res == QMessageBox.Yes:
                os.startfile(path)

        def al_error(error):
            QMessageBox.critical(self, "Error al Exportar", f"No se pudo generar el archivo PDF:\n{error}")

        self._trabajo.ejecutar(
            tarea, al_exito=al_exito, al_error=al_error,
            session_factory=self._session_factory,
        )

    def closeEvent(self, event):
        if hasattr(self, "_timer_busqueda"):
            self._timer_busqueda.stop()
        self.session.close()
        super().closeEvent(event)
