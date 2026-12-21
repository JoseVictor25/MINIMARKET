"""
ui/compras_widget.py – Registro de compras a proveedores.
"""
from __future__ import annotations

import os
import calendar
import unicodedata
from datetime import datetime, date
from decimal import Decimal, ROUND_HALF_UP, ROUND_CEILING
from types import SimpleNamespace

from PyQt5.QtCore import Qt, QDate, QEvent, QSize, QTimer, QStringListModel, pyqtSignal
from PyQt5.QtGui import QFont, QColor, QIcon, QPainter, QPen, QPixmap
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel,
    QLineEdit, QPushButton, QTableWidget, QTableWidgetItem,
    QHeaderView, QDialog, QFormLayout, QComboBox,
    QDoubleSpinBox, QMessageBox, QAbstractItemView,
    QFrame, QTextEdit, QSplitter, QDateEdit, QFileDialog,
    QCompleter, QSizePolicy, QInputDialog, QToolButton, QCheckBox,
)

from sqlalchemy import Integer, String, cast, func, or_
from sqlalchemy.orm import joinedload

from database import SessionLocal
from models.compra import Compra, DetalleCompra
from models.presentacion import Presentacion, UNIDAD
from models.producto import Producto
from models.proveedor import Proveedor
from models.usuario import Usuario
from services.compra_service import (
    anular_compra,
    PermisoDenegadoError,
    registrar_compra,
)
from services.export_service import exportar_compras_excel, exportar_compras_pdf
from config import CURRENCY, APP_NAME, PAGE_SIZE, REDONDEO_PRECIO_SUGERIDO
from services.log_service import obtener_logger
from ui.avisos import mostrar_aviso_secundario
from ui.styles import PALETTE, BUTTON_METRICS, configurar_calendario_elegante, normalizar_botones, igualar_fila
from ui.trabajo_async import ControladorTrabajo

logger = obtener_logger("ui.compras")


def _query_compras_filtradas_sql(session, params: dict, columnas=None):
    """Consulta SQL con los filtros del listado, usable desde cualquier sesión."""
    if columnas is None:
        query = session.query(Compra)
    else:
        query = session.query(*columnas)

    inicio = params.get("inicio")
    fin = params.get("fin")
    if inicio and fin:
        query = query.filter(Compra.fecha >= inicio, Compra.fecha <= fin)

    prov_id = params.get("proveedor_id")
    if prov_id:
        query = query.filter(Compra.proveedor_id == prov_id)

    filtro_txt = params.get("texto") or ""
    if filtro_txt:
        like = f"%{filtro_txt}%"
        query = (
            query.outerjoin(Proveedor, Proveedor.id == Compra.proveedor_id)
            .outerjoin(Usuario, Usuario.id == Compra.usuario_id)
            .filter(or_(
                cast(Compra.id, String).ilike(like),
                Compra.numero_factura.ilike(like),
                Proveedor.razon_social.ilike(like),
                Proveedor.nit.ilike(like),
                Usuario.username.ilike(like),
                Compra.observacion.ilike(like),
            ))
        )
    return query


def _cargar_compras_para_exportar(session, params: dict) -> list[Compra]:
    """Carga todas las compras del filtro (no solo la página) en la sesión dada."""
    return (
        _query_compras_filtradas_sql(session, params)
        .options(
            joinedload(Compra.proveedor),
            joinedload(Compra.usuario),
            joinedload(Compra.detalles).joinedload(DetalleCompra.producto),
        )
        .order_by(Compra.fecha.desc(), Compra.id.desc())
        .all()
    )


# Última presentación usada por producto (se recuerda durante la sesión de trabajo).
_ULTIMA_PRESENTACION_POR_PRODUCTO: dict[int, tuple[int | None, str]] = {}


def _a_decimal(valor, por_defecto: str = "0") -> Decimal:
    """Convierte un valor numérico a Decimal de forma segura."""
    if valor is None:
        return Decimal(por_defecto)
    try:
        return Decimal(str(valor))
    except Exception:
        logger.warning("Valor no numérico en compras (%r); se usa %s.", valor, por_defecto)
        return Decimal(por_defecto)


def _formatear_cantidad(valor) -> str:
    """Formatea una cantidad con hasta 3 decimales, sin ceros sobrantes."""
    numero = _a_decimal(valor).quantize(Decimal("0.001"))
    if numero == numero.to_integral_value():
        return str(int(numero))
    return f"{numero:.3f}".rstrip("0").rstrip(".")


def _formatear_bs(valor) -> str:
    """Formatea un monto en Bs con un solo separador decimal."""
    numero = _a_decimal(valor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{numero:.2f}"


def calcular_precio_sugerido(
    costo_unitario,
    margen_sobre_costo,
    paso: Decimal = REDONDEO_PRECIO_SUGERIDO,
) -> Decimal:
    """Precio sugerido = costo × (1 + margen), redondeado hacia arriba al paso."""
    costo = _a_decimal(costo_unitario)
    margen = _a_decimal(margen_sobre_costo)
    if costo <= 0 or margen < 0:
        return Decimal("0.00")
    if paso is None or paso <= 0:
        paso = REDONDEO_PRECIO_SUGERIDO
    bruto = costo * (Decimal("1") + margen / Decimal("100"))
    escalones = (bruto / paso).to_integral_value(rounding=ROUND_CEILING)
    return (escalones * paso).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _es_presentacion_unidad(presentacion) -> bool:
    nombre = str(getattr(presentacion, "nombre", "") or "").strip().lower()
    try:
        factor = int(getattr(presentacion, "unidades_por_presentacion", 1) or 1)
    except Exception:
        logger.warning("Presentación con factor inválido (%r); se usa 1.", presentacion)
        factor = 1
    return nombre == UNIDAD.lower() and factor == 1


def _factor_presentacion(presentacion) -> int:
    try:
        factor = int(getattr(presentacion, "unidades_por_presentacion", 1) or 1)
    except Exception:
        logger.warning("Presentación con factor inválido (%r); se usa 1.", presentacion)
        factor = 1
    return factor if factor > 0 else 1


def _datos_item_compra(item: dict) -> dict:
    """Normaliza un ítem de la compra (incluye ítems antiguos sin presentación)."""
    prod = item["producto"]
    cantidad = _a_decimal(item.get("cantidad"), "1")
    presentacion_nombre = (item.get("presentacion_nombre") or UNIDAD).strip() or UNIDAD
    factor = int(item.get("unidades_por_presentacion") or 1)
    if factor <= 0:
        factor = 1
    precio_presentacion = _a_decimal(
        item.get("precio_unitario_bs", item.get("precio_compra_bs", 0))
    )
    unidades = cantidad * factor
    if item.get("total_linea_bs") is not None:
        total = _a_decimal(item.get("total_linea_bs")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    else:
        total = (cantidad * precio_presentacion).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    costo_unidad = (
        total / unidades if unidades > 0 else Decimal("0.00")
    )
    return {
        "producto": prod,
        "presentacion_id": item.get("presentacion_id"),
        "presentacion_nombre": presentacion_nombre,
        "unidades_por_presentacion": factor,
        "cantidad": cantidad,
        "precio_unitario_bs": precio_presentacion,
        "total_linea_bs": total,
        "unidades_stock": unidades,
        "costo_por_unidad": costo_unidad.quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        ),
    }


class NuevaCompraDialog(QDialog):
    """Formulario de compra por presentación con vista previa y margen sugerido."""

    COL_ACCION = 8

    MODO_POR_PRESENTACION = "Por presentación"
    MODO_POR_UNIDAD = "Por unidad"
    MODO_TOTAL_LINEA = "Total de la línea"

    def __init__(self, usuario: Usuario = None, session=None, parent=None):
        super().__init__(parent)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)

        # Manejo flexible de parámetros por si se llama (session, usuario) o (usuario, session)
        from sqlalchemy.orm import Session as SASession
        if isinstance(usuario, SASession):
            real_session = usuario
            real_usuario = session
        else:
            real_session = session
            real_usuario = usuario

        self.usuario = real_usuario
        self._propia_sesion = real_session is None
        self.session = real_session if real_session is not None else SessionLocal()
        self._items: list[dict] = []
        self._presentaciones_actuales: list = []
        self._modo_costo_anterior = self.MODO_POR_PRESENTACION
        self._costo_promedio_nuevo_vista: Decimal | None = None
        self.setWindowTitle("Registrar Compra")
        self.setMinimumSize(1040, 620)
        self.resize(1120, 740)
        self._build_ui()

    def _estilo_label(self) -> str:
        return "color: #cbd5e1; font-size: 12px; font-weight: 600;"

    def _estilo_input(self) -> str:
        return """
            QLineEdit {
                background-color: #1a2333;
                color: #ffffff;
                font-size: 13px;
                font-weight: bold;
                border: 1.5px solid #334155;
                border-radius: 6px;
                padding: 4px 8px;
            }
            QLineEdit:focus {
                border-color: #0ea5e9;
                background-color: #1f2b3e;
            }
        """

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setSpacing(10)
        root.setContentsMargins(18, 18, 18, 18)

        # ── Encabezado de la factura ─────────────────────────────────────────
        grp = QFrame()
        grp.setObjectName("card")
        form = QFormLayout(grp)
        form.setSpacing(8)
        form.setContentsMargins(14, 12, 14, 12)

        self.combo_prov = QComboBox()
        self.combo_prov.setFixedHeight(34)
        proveedores = self.session.query(Proveedor).order_by(Proveedor.razon_social).all()
        for p in proveedores:
            self.combo_prov.addItem(f"{p.nit} – {p.razon_social}", p.id)
        form.addRow("Proveedor *", self.combo_prov)

        self.input_factura = QLineEdit()
        self.input_factura.setFixedHeight(34)
        self.input_factura.setPlaceholderText("Número de factura del proveedor")
        form.addRow("N° Factura *", self.input_factura)

        self.input_obs = QLineEdit()
        self.input_obs.setFixedHeight(34)
        self.input_obs.setPlaceholderText("Opcional")
        form.addRow("Observación", self.input_obs)

        root.addWidget(grp)

        # ── Agregar producto / presentación / costo ──────────────────────────
        agregar_frame = QFrame()
        agregar_frame.setObjectName("card")
        agregar_lay = QVBoxLayout(agregar_frame)
        agregar_lay.setContentsMargins(14, 12, 14, 12)
        agregar_lay.setSpacing(8)

        fila_producto = QHBoxLayout()
        fila_producto.setSpacing(8)

        lbl_prod = QLabel("Producto:")
        lbl_prod.setStyleSheet(self._estilo_label())
        fila_producto.addWidget(lbl_prod)

        self.combo_prod = QComboBox()
        self.combo_prod.setFixedHeight(34)
        self.combo_prod.setMinimumWidth(320)
        self.combo_prod.setEditable(True)
        self.combo_prod.setInsertPolicy(QComboBox.NoInsert)
        self.combo_prod.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._productos_cache: list[Producto] = (
            self.session.query(Producto)
            .filter_by(activo=True)
            .order_by(Producto.descripcion)
            .all()
        )
        for p in self._productos_cache:
            self.combo_prod.addItem(f"{p.codigo_barras} – {p.descripcion}", p.id)

        # Índice normalizado una sola vez: cada pulsación revisa 1000+ nombres
        # en memoria y entrega al desplegable un máximo de 20 coincidencias.
        self._etiquetas_producto = {
            f"{p.codigo_barras} – {p.descripcion}": p.id for p in self._productos_cache
        }
        self._indice_productos = [
            (self._normalizar(f"{p.codigo_barras} {p.descripcion}"),
             f"{p.codigo_barras} – {p.descripcion}")
            for p in self._productos_cache
        ]
        self._modelo_busqueda = QStringListModel(self)
        completador = QCompleter(self._modelo_busqueda, self.combo_prod)
        completador.setCaseSensitivity(Qt.CaseInsensitive)
        completador.setFilterMode(Qt.MatchContains)
        completador.setCompletionMode(QCompleter.PopupCompletion)
        completador.setMaxVisibleItems(20)
        self.combo_prod.setCompleter(completador)
        self._completador_producto = completador
        completador.activated[str].connect(self._seleccionar_producto)
        if self.combo_prod.lineEdit():
            self.combo_prod.lineEdit().setPlaceholderText(
                "Escriba nombre o código de barras del producto..."
            )
            self.combo_prod.lineEdit().textEdited.connect(self._filtrar_productos)
            self.combo_prod.lineEdit().installEventFilter(self)

        self.combo_prod.currentIndexChanged.connect(self._on_producto_cambiado)
        fila_producto.addWidget(self.combo_prod, 1)

        self.lbl_presentacion = QLabel("Presentación:")
        self.lbl_presentacion.setStyleSheet(self._estilo_label())
        fila_producto.addWidget(self.lbl_presentacion)

        self.combo_presentacion = QComboBox()
        self.combo_presentacion.setFixedHeight(34)
        self.combo_presentacion.setMinimumWidth(160)
        fila_producto.addWidget(self.combo_presentacion)

        self.lbl_empaque = QLabel("")
        self.lbl_empaque.setStyleSheet("color: #e2e8f0; font-size: 12px; font-weight: 600;")
        fila_producto.addWidget(self.lbl_empaque)
        agregar_lay.addLayout(fila_producto)

        fila_costo = QHBoxLayout()
        fila_costo.setSpacing(8)

        lbl_cant = QLabel("Cant.:")
        lbl_cant.setStyleSheet(self._estilo_label())
        fila_costo.addWidget(lbl_cant)

        self.input_cant = QLineEdit()
        self.input_cant.setFixedHeight(34)
        self.input_cant.setFixedWidth(80)
        self.input_cant.setPlaceholderText("1")
        self.input_cant.setText("1")
        self.input_cant.setAlignment(Qt.AlignCenter)
        self.input_cant.setStyleSheet(self._estilo_input())
        self.input_cant.returnPressed.connect(lambda: self.input_precio.setFocus())
        fila_costo.addWidget(self.input_cant)

        lbl_modo = QLabel("Ingresar costo:")
        lbl_modo.setStyleSheet(self._estilo_label())
        fila_costo.addWidget(lbl_modo)

        self.combo_modo_costo = QComboBox()
        self.combo_modo_costo.setFixedHeight(34)
        self.combo_modo_costo.setMinimumWidth(170)
        self.combo_modo_costo.addItems([
            self.MODO_POR_PRESENTACION,
            self.MODO_POR_UNIDAD,
            self.MODO_TOTAL_LINEA,
        ])
        self.combo_modo_costo.currentTextChanged.connect(self._on_modo_costo_cambiado)
        fila_costo.addWidget(self.combo_modo_costo)

        self.lbl_precio = QLabel(f"Costo por presentación ({CURRENCY}):")
        self.lbl_precio.setStyleSheet(self._estilo_label())
        fila_costo.addWidget(self.lbl_precio)

        self.input_precio = QLineEdit()
        self.input_precio.setFixedHeight(34)
        self.input_precio.setFixedWidth(120)
        self.input_precio.setPlaceholderText("0.00")
        self.input_precio.setAlignment(Qt.AlignRight)
        self.input_precio.setStyleSheet(self._estilo_input())
        self.input_precio.returnPressed.connect(self._agregar_item)
        fila_costo.addWidget(self.input_precio)

        btn_agregar = QPushButton("+ Agregar")
        btn_agregar.setObjectName("btn_primary")
        btn_agregar.setAutoDefault(False)
        btn_agregar.setCursor(Qt.PointingHandCursor)
        btn_agregar.setFixedHeight(34)
        btn_agregar.setStyleSheet("""
            QPushButton {
                background-color: #0ea5e9;
                color: #ffffff;
                border: none;
                border-radius: 6px;
                font-weight: bold;
                font-size: 13px;
                padding: 0 16px;
            }
            QPushButton:hover {
                background-color: #38bdf8;
            }
            QPushButton:pressed {
                background-color: #0284c7;
            }
        """)
        btn_agregar.clicked.connect(self._agregar_item)
        fila_costo.addWidget(btn_agregar)
        fila_costo.addStretch()
        agregar_lay.addLayout(fila_costo)

        # Franja informativa: stock y costo actuales + vista previa de conversión
        self.lbl_stock_actual = QLabel("Stock actual: - · Costo promedio actual: -")
        self.lbl_stock_actual.setStyleSheet("color: #cbd5e1; font-size: 12px;")
        agregar_lay.addWidget(self.lbl_stock_actual)

        self.lbl_vista_previa = QLabel("Vista previa: seleccione un producto e ingrese el costo.")
        self.lbl_vista_previa.setWordWrap(True)
        self.lbl_vista_previa.setStyleSheet("color: #f1f5f9; font-size: 12px; font-weight: 600;")
        agregar_lay.addWidget(self.lbl_vista_previa)

        self.lbl_ganancia_bruta = QLabel("Ganancia bruta estimada: -")
        self.lbl_ganancia_bruta.setStyleSheet("color: #cbd5e1; font-size: 12px;")
        agregar_lay.addWidget(self.lbl_ganancia_bruta)

        # Sección plegable: margen sobre costo y precio sugerido
        self.btn_margen = QToolButton()
        self.btn_margen.setCheckable(True)
        self.btn_margen.setChecked(False)
        self.btn_margen.setCursor(Qt.PointingHandCursor)
        self.btn_margen.setText("▸ Margen sobre costo y precio sugerido")
        self.btn_margen.setStyleSheet("""
            QToolButton {
                color: #e2e8f0;
                background: transparent;
                border: none;
                font-size: 12px;
                font-weight: bold;
                text-align: left;
                padding: 4px 0;
            }
            QToolButton:hover { color: #38bdf8; }
        """)
        self.btn_margen.toggled.connect(self._toggle_margen)
        agregar_lay.addWidget(self.btn_margen)

        self.panel_margen = QFrame()
        self.panel_margen.setStyleSheet(
            "QFrame { background-color: #0f172a; border: 1px solid #334155; border-radius: 6px; }"
        )
        margen_lay = QHBoxLayout(self.panel_margen)
        margen_lay.setContentsMargins(10, 8, 10, 8)
        margen_lay.setSpacing(8)

        lbl_margen = QLabel("Margen sobre costo (%):")
        lbl_margen.setStyleSheet("color: #e2e8f0; font-size: 12px; font-weight: 600; border: none; background: transparent;")
        margen_lay.addWidget(lbl_margen)

        self.input_margen = QLineEdit()
        self.input_margen.setFixedHeight(30)
        self.input_margen.setFixedWidth(80)
        self.input_margen.setPlaceholderText("0")
        self.input_margen.setText("0")
        self.input_margen.setAlignment(Qt.AlignRight)
        self.input_margen.setStyleSheet(self._estilo_input())
        self.input_margen.textChanged.connect(self._actualizar_precio_sugerido)
        margen_lay.addWidget(self.input_margen)

        self.lbl_precio_sugerido = QLabel(f"Precio sugerido: {CURRENCY} 0.00")
        self.lbl_precio_sugerido.setStyleSheet("color: #34d399; font-size: 13px; font-weight: bold; border: none; background: transparent;")
        margen_lay.addWidget(self.lbl_precio_sugerido)
        margen_lay.addStretch()
        self.panel_margen.setVisible(False)
        agregar_lay.addWidget(self.panel_margen)

        root.addWidget(agregar_frame)

        self.input_cant.textChanged.connect(self._actualizar_vista_previa)
        self.input_precio.textChanged.connect(self._actualizar_vista_previa)
        self.combo_presentacion.currentIndexChanged.connect(self._on_presentacion_cambiada)

        # ── Tabla de detalle ──────────────────────────────────────────────────
        self.tabla = QTableWidget(0, 9)
        self.tabla.setHorizontalHeaderLabels([
            "Código", "Descripción", "Presentación", "Cant.",
            "Unidades al stock", f"Costo presentación ({CURRENCY})",
            f"Costo por unidad ({CURRENCY})", f"Subtotal ({CURRENCY})", "Acción",
        ])
        header = self.tabla.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        self.tabla.setColumnWidth(0, 105)
        self.tabla.setColumnWidth(2, 125)
        self.tabla.setColumnWidth(3, 70)
        self.tabla.setColumnWidth(4, 115)
        self.tabla.setColumnWidth(5, 125)
        self.tabla.setColumnWidth(6, 120)
        self.tabla.setColumnWidth(7, 115)
        self.tabla.setColumnWidth(8, 110)
        header.setFixedHeight(38)

        self.tabla.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tabla.setAlternatingRowColors(True)
        self.tabla.verticalHeader().setVisible(False)
        self.tabla.verticalHeader().setDefaultSectionSize(40)
        root.addWidget(self.tabla, 1)

        # ── Resumen, opciones y botones ──────────────────────────────────────
        opciones = QHBoxLayout()
        self.chk_actualizar_precio = QCheckBox("Actualizar precio de compra del producto")
        self.chk_actualizar_precio.setChecked(False)
        self.chk_actualizar_precio.setStyleSheet("color: #cbd5e1; font-size: 12px;")
        opciones.addWidget(self.chk_actualizar_precio)
        opciones.addStretch()
        self.lbl_total_unidades = QLabel("Unidades al stock: 0")
        self.lbl_total_unidades.setStyleSheet("color: #e2e8f0; font-size: 13px; font-weight: 600;")
        opciones.addWidget(self.lbl_total_unidades)
        root.addLayout(opciones)

        bottom = QHBoxLayout()
        bottom.setContentsMargins(4, 4, 4, 4)

        self.lbl_total = QLabel(f"Total a pagar: {CURRENCY} 0.00")
        self.lbl_total.setStyleSheet(f"font-size: 19px; font-weight: bold; color: {PALETTE['success']};")
        bottom.addWidget(self.lbl_total)
        bottom.addStretch()

        btn_cancel = QPushButton("Cancelar")
        btn_cancel.setAutoDefault(False)
        btn_cancel.setCursor(Qt.PointingHandCursor)
        btn_cancel.clicked.connect(self.reject)
        bottom.addWidget(btn_cancel)

        btn_guardar = QPushButton("Registrar")
        btn_guardar.setToolTip("Registrar compra")
        btn_guardar.setAutoDefault(False)
        btn_guardar.setObjectName("btn_success")
        btn_guardar.setCursor(Qt.PointingHandCursor)
        btn_guardar.setStyleSheet("""
            QPushButton {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 #059669, stop:1 #047857);
                color: #ffffff;
                font-weight: bold;
                font-size: 13px;
                border: 1px solid #34d399;
                border-radius: 6px;
                padding: 0 18px;
            }
            QPushButton:hover {
                background: #10b981;
            }
        """)
        btn_guardar.clicked.connect(self._guardar)
        bottom.addWidget(btn_guardar)
        root.addLayout(bottom)
        normalizar_botones(self)
        igualar_fila(bottom, btn_cancel, btn_guardar,
                     colores=("standard", "success"), max_ancho=200)

        # Cargar presentación y costo inicial del primer producto
        self._on_producto_cambiado()

    @staticmethod
    def _normalizar(texto: str) -> str:
        return "".join(
            c for c in unicodedata.normalize("NFD", texto.casefold())
            if unicodedata.category(c) != "Mn"
        )

    # ── Búsqueda de productos ────────────────────────────────────────────────
    def _filtrar_productos(self, texto: str):
        buscar = self._normalizar(texto.strip())
        etiquetas = []
        if buscar:
            for indice, etiqueta in self._indice_productos:
                if buscar in indice:
                    etiquetas.append(etiqueta)
                    if len(etiquetas) == 20:
                        break
        self._modelo_busqueda.setStringList(etiquetas)
        if etiquetas:
            self._completador_producto.setCompletionPrefix("")
            self._completador_producto.complete()
        else:
            self._completador_producto.popup().hide()

    def _seleccionar_producto(self, etiqueta: str):
        prod_id = self._etiquetas_producto.get(etiqueta)
        if prod_id is None:
            return
        indice = self.combo_prod.findData(prod_id)
        if indice >= 0:
            self.combo_prod.setCurrentIndex(indice)
            self._on_producto_cambiado()
            self.input_cant.setText("1")
            self.input_cant.setFocus()
            self.input_cant.selectAll()

    def eventFilter(self, obj, event):
        if obj is self.combo_prod.lineEdit() and event.type() == QEvent.KeyPress:
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                popup = self._completador_producto.popup()
                if popup.isVisible():
                    indice = popup.currentIndex()
                    if not indice.isValid() and self._modelo_busqueda.rowCount():
                        indice = self._modelo_busqueda.index(0, 0)
                    if indice.isValid():
                        self._seleccionar_producto(indice.data())
                    popup.hide()
                    return True
                producto = self._resolver_producto()
                if producto:
                    self._seleccionar_producto(
                        f"{producto.codigo_barras} – {producto.descripcion}"
                    )
                return True
        return super().eventFilter(obj, event)

    def _resolver_producto(self) -> Producto | None:
        """
        Devuelve el producto escrito/seleccionado. Acepta el texto completo
        del combo, el código de barras o una parte del nombre.
        """
        texto = self.combo_prod.currentText().strip()
        if not texto:
            return None

        # 1) Coincidencia exacta con el ítem seleccionado del combo.
        idx = self.combo_prod.currentIndex()
        if idx >= 0 and texto == self.combo_prod.itemText(idx):
            prod_id = self.combo_prod.itemData(idx)
            if prod_id:
                prod = self.session.get(Producto, prod_id)
                if prod:
                    return prod

        # 2) Coincidencia exacta con el texto visible, código o descripción.
        texto_lower = self._normalizar(texto)
        for p in self._productos_cache:
            etiqueta = f"{p.codigo_barras} – {p.descripcion}"
            if (
                texto == etiqueta
                or texto_lower == self._normalizar(p.codigo_barras)
                or texto_lower == self._normalizar(p.descripcion)
            ):
                return p

        # 3) Búsqueda parcial por nombre o código de barras.
        coincidencias = [
            p for p in self._productos_cache
            if texto_lower in self._normalizar(p.codigo_barras)
            or texto_lower in self._normalizar(p.descripcion)
        ]
        if len(coincidencias) == 1:
            return coincidencias[0]
        # Una consulta ambigua debe resolverse eligiendo del desplegable.
        return None

    # ── Presentaciones y costo ───────────────────────────────────────────────
    def _presentaciones_producto(self, prod) -> list:
        """Presentaciones del producto; si no hay datos, devuelve 'Unidad'."""
        lista = []
        prod_id = getattr(prod, "id", None)
        try:
            lista = list(
                self.session.query(Presentacion)
                .filter_by(producto_id=prod_id)
                .order_by(Presentacion.id)
                .all()
            )
        except Exception:
            logger.exception(
                "No se pudieron consultar las presentaciones del producto %s.",
                getattr(prod, "id", "?"),
            )
            lista = []
        if not lista:
            relacionadas = getattr(prod, "presentaciones", None)
            if relacionadas:
                lista = list(relacionadas)
        if not lista:
            lista = [SimpleNamespace(
                id=None,
                producto_id=prod_id,
                nombre=UNIDAD,
                unidades_por_presentacion=1,
            )]
        return lista

    def _poblar_presentaciones(self, prod):
        self._presentaciones_actuales = self._presentaciones_producto(prod)
        self.combo_presentacion.blockSignals(True)
        self.combo_presentacion.clear()
        for indice, pres in enumerate(self._presentaciones_actuales):
            factor = _factor_presentacion(pres)
            etiqueta = getattr(pres, "nombre", UNIDAD)
            if factor != 1:
                etiqueta = f"{etiqueta} (x{factor})"
            self.combo_presentacion.addItem(etiqueta, indice)

        solo_unidad = (
            len(self._presentaciones_actuales) == 1
            and _es_presentacion_unidad(self._presentaciones_actuales[0])
        )
        self.lbl_presentacion.setVisible(not solo_unidad)
        self.combo_presentacion.setVisible(not solo_unidad)

        elegido = 0
        ultima = _ULTIMA_PRESENTACION_POR_PRODUCTO.get(getattr(prod, "id", None))
        if ultima is not None:
            ultimo_id, ultimo_nombre = ultima
            for indice, pres in enumerate(self._presentaciones_actuales):
                if ultimo_id is not None and getattr(pres, "id", None) == ultimo_id:
                    elegido = indice
                    break
                if str(getattr(pres, "nombre", "")).strip().casefold() == str(ultimo_nombre).strip().casefold():
                    elegido = indice
                    break
        else:
            for indice, pres in enumerate(self._presentaciones_actuales):
                if _es_presentacion_unidad(pres):
                    elegido = indice
                    break
        self.combo_presentacion.setCurrentIndex(elegido)
        self.combo_presentacion.blockSignals(False)
        self._on_presentacion_cambiada(rellenar_costo=True)

    def _presentacion_actual(self):
        indice = self.combo_presentacion.currentData()
        if isinstance(indice, int) and 0 <= indice < len(self._presentaciones_actuales):
            return self._presentaciones_actuales[indice]
        if self._presentaciones_actuales:
            return self._presentaciones_actuales[0]
        return SimpleNamespace(id=None, nombre=UNIDAD, unidades_por_presentacion=1)

    def _costo_actual_producto(self, prod) -> Decimal:
        for atributo in ("costo_promedio_bs", "precio_compra_bs"):
            try:
                valor = getattr(prod, atributo, None)
            except Exception:
                logger.warning(
                    "No se pudo leer '%s' del producto %s.",
                    atributo, getattr(prod, "id", "?"), exc_info=True,
                )
                valor = None
            if valor is not None:
                return _a_decimal(valor)
        return Decimal("0.00")

    def _stock_actual_producto(self, prod) -> Decimal:
        return _a_decimal(getattr(prod, "stock_actual", 0))

    def _precio_venta_producto(self, prod) -> Decimal:
        return _a_decimal(getattr(prod, "precio_venta_bs", 0))

    def _parse_decimal_positivo(self, texto: str) -> Decimal | None:
        limpio = (texto or "").strip().replace(",", ".")
        if not limpio:
            return None
        try:
            valor = Decimal(limpio)
        except Exception:
            logger.warning("Costo ingresado no numérico (%r); se ignora.", texto)
            return None
        if not valor.is_finite() or valor <= 0:
            return None
        return valor

    def _rellenar_costo_desde_producto(self, prod):
        if prod is None:
            return
        pres = self._presentacion_actual()
        factor = _factor_presentacion(pres)
        costo_unidad = self._costo_actual_producto(prod)
        cant = self._parse_decimal_positivo(self.input_cant.text()) or Decimal("1")
        modo = self.combo_modo_costo.currentText()
        if modo == self.MODO_POR_UNIDAD:
            valor = costo_unidad
        elif modo == self.MODO_TOTAL_LINEA:
            valor = costo_unidad * Decimal(factor) * cant
        else:
            valor = costo_unidad * Decimal(factor)
        valor = valor.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        self.input_precio.blockSignals(True)
        self.input_precio.setText(f"{valor:.2f}")
        self.input_precio.blockSignals(False)
        self._actualizar_vista_previa()

    def _on_producto_cambiado(self, *_):
        """Actualiza presentaciones, costo inicial y vista previa del producto."""
        indice = self.combo_prod.currentIndex()
        if indice < 0 or self.combo_prod.currentText() != self.combo_prod.itemText(indice):
            self._actualizar_vista_previa()
            return
        prod = self._resolver_producto()
        if not prod:
            self._actualizar_vista_previa()
            return
        self._poblar_presentaciones(prod)
        self._rellenar_costo_desde_producto(prod)
        self._actualizar_vista_previa()

    def _on_presentacion_cambiada(self, *_args, rellenar_costo: bool = True):
        pres = self._presentacion_actual()
        if _es_presentacion_unidad(pres):
            self.lbl_empaque.setVisible(False)
            self.lbl_empaque.setText("")
        else:
            self.lbl_empaque.setVisible(True)
            self.lbl_empaque.setText(
                f"Empaque: {_factor_presentacion(pres)} unidades (solo lectura)"
            )
        if rellenar_costo:
            prod = self._resolver_producto()
            if prod:
                self._rellenar_costo_desde_producto(prod)
        self._actualizar_vista_previa()

    def _toggle_margen(self, visible: bool):
        self.panel_margen.setVisible(bool(visible))
        flecha = "▾" if visible else "▸"
        self.btn_margen.setText(f"{flecha} Margen sobre costo y precio sugerido")
        if visible:
            self._actualizar_precio_sugerido()

    def _on_modo_costo_cambiado(self, nuevo_modo: str):
        anterior = self._modo_costo_anterior
        self._modo_costo_anterior = nuevo_modo
        if nuevo_modo == self.MODO_POR_UNIDAD:
            self.lbl_precio.setText(f"Costo por unidad ({CURRENCY}):")
        elif nuevo_modo == self.MODO_TOTAL_LINEA:
            self.lbl_precio.setText(f"Total de la línea ({CURRENCY}):")
        else:
            self.lbl_precio.setText(f"Costo por presentación ({CURRENCY}):")

        # Convertir el valor escrito al modo nuevo para no cambiar el total.
        valor = self._parse_decimal_positivo(self.input_precio.text())
        cant = self._parse_decimal_positivo(self.input_cant.text()) or Decimal("1")
        factor = Decimal(_factor_presentacion(self._presentacion_actual()))
        convertido = None
        if valor is not None:
            if anterior == self.MODO_POR_UNIDAD:
                total = cant * factor * valor
            elif anterior == self.MODO_TOTAL_LINEA:
                total = valor
            else:
                total = cant * valor
            if nuevo_modo == self.MODO_POR_UNIDAD and cant * factor > 0:
                convertido = total / (cant * factor)
            elif nuevo_modo == self.MODO_TOTAL_LINEA:
                convertido = total
            elif nuevo_modo == self.MODO_POR_PRESENTACION and cant > 0:
                convertido = total / cant
        if convertido is not None and convertido > 0:
            convertido = convertido.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            self.input_precio.blockSignals(True)
            self.input_precio.setText(f"{convertido:.2f}")
            self.input_precio.blockSignals(False)
        else:
            prod = self._resolver_producto()
            if prod:
                self._rellenar_costo_desde_producto(prod)
        self._actualizar_vista_previa()

    def _calcular_linea_actual(self):
        """Calcula precio por presentación, subtotal, unidades y costo por unidad."""
        prod = self._resolver_producto()
        if not prod:
            return None
        pres = self._presentacion_actual()
        factor = _factor_presentacion(pres)
        cant = self._parse_decimal_positivo(self.input_cant.text())
        valor = self._parse_decimal_positivo(self.input_precio.text())
        if cant is None or valor is None:
            return None

        modo = self.combo_modo_costo.currentText()
        if modo == self.MODO_POR_UNIDAD:
            precio_presentacion = valor * Decimal(factor)
            total = (cant * Decimal(factor) * valor).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        elif modo == self.MODO_TOTAL_LINEA:
            total = valor.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if total <= 0:
                return None
            precio_presentacion = (total / cant).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        else:
            precio_presentacion = valor
            total = (cant * valor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if total <= 0 or precio_presentacion <= 0:
            return None

        unidades = cant * Decimal(factor)
        costo_unidad = (total / unidades).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        return {
            "producto": prod,
            "presentacion": pres,
            "factor": factor,
            "cantidad": cant,
            "modo": modo,
            "valor_ingresado": valor,
            "precio_unitario_bs": precio_presentacion,
            "total_linea_bs": total,
            "unidades_stock": unidades,
            "costo_por_unidad": costo_unidad,
        }

    def _calcular_costo_promedio_nuevo(
        self, prod, total_linea: Decimal, unidades: Decimal
    ) -> Decimal:
        if unidades <= 0:
            return self._costo_actual_producto(prod).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        stock_previo = self._stock_actual_producto(prod)
        costo_actual = self._costo_actual_producto(prod)
        if stock_previo <= 0:
            nuevo = total_linea / unidades
        else:
            nuevo = (
                stock_previo * costo_actual + total_linea
            ) / (stock_previo + unidades)
        return nuevo.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def _actualizar_vista_previa(self, *_args):
        if not hasattr(self, "lbl_vista_previa"):
            return
        datos = self._calcular_linea_actual()
        if not datos:
            prod = self._resolver_producto()
            if prod:
                stock = self._stock_actual_producto(prod)
                costo = self._costo_actual_producto(prod)
                unidad = getattr(prod, "unidad_medida", "UN") or "UN"
                self.lbl_stock_actual.setText(
                    f"Stock actual: {_formatear_cantidad(stock)} {unidad} · "
                    f"Costo promedio actual: {CURRENCY} {_formatear_bs(costo)}"
                )
            self.lbl_vista_previa.setText(
                "Vista previa: seleccione un producto e ingrese una cantidad y costo válidos."
            )
            self.lbl_ganancia_bruta.setText("Ganancia bruta estimada: -")
            self._costo_promedio_nuevo_vista = None
            self._actualizar_precio_sugerido()
            return

        prod = datos["producto"]
        pres = datos["presentacion"]
        factor = datos["factor"]
        cant = datos["cantidad"]
        unidades = datos["unidades_stock"]
        total = datos["total_linea_bs"]
        precio_presentacion = datos["precio_unitario_bs"]
        costo_unidad = datos["costo_por_unidad"]
        stock_previo = self._stock_actual_producto(prod)
        costo_actual = self._costo_actual_producto(prod)
        unidad = getattr(prod, "unidad_medida", "UN") or "UN"
        costo_nuevo = self._calcular_costo_promedio_nuevo(prod, total, unidades)
        self._costo_promedio_nuevo_vista = costo_nuevo
        stock_nuevo = stock_previo + unidades
        precio_venta = self._precio_venta_producto(prod)
        ganancia_bruta = (precio_venta - costo_nuevo) * stock_nuevo

        self.lbl_stock_actual.setText(
            f"Stock actual: {_formatear_cantidad(stock_previo)} {unidad} · "
            f"Costo promedio actual: {CURRENCY} {_formatear_bs(costo_actual)} → "
            f"costo promedio nuevo: {CURRENCY} {_formatear_bs(costo_nuevo)}"
        )
        self.lbl_vista_previa.setText(
            f"Vista previa: {getattr(pres, 'nombre', UNIDAD)} × {_formatear_cantidad(cant)} = "
            f"{_formatear_cantidad(unidades)} unidades · "
            f"Costo por presentación: {CURRENCY} {_formatear_bs(precio_presentacion)} · "
            f"Costo por unidad: {CURRENCY} {_formatear_bs(costo_unidad)} · "
            f"Subtotal: {CURRENCY} {_formatear_bs(total)}"
        )
        self.lbl_ganancia_bruta.setText(
            f"Ganancia bruta estimada (base: costo promedio nuevo, stock resultante "
            f"{_formatear_cantidad(stock_nuevo)} {unidad}): "
            f"{CURRENCY} {_formatear_bs(ganancia_bruta)}"
        )
        self._actualizar_precio_sugerido()

    def _actualizar_precio_sugerido(self, *_args):
        if not hasattr(self, "lbl_precio_sugerido"):
            return
        margen = _a_decimal(self.input_margen.text().strip().replace(",", "."), "0")
        if not margen.is_finite() or margen < 0:
            margen = Decimal("0")
        if self._costo_promedio_nuevo_vista is None:
            sugerido = Decimal("0.00")
        else:
            sugerido = calcular_precio_sugerido(
                self._costo_promedio_nuevo_vista, margen
            )
        paso = _formatear_bs(REDONDEO_PRECIO_SUGERIDO)
        self.lbl_precio_sugerido.setText(
            f"Precio sugerido: {CURRENCY} {_formatear_bs(sugerido)} "
            f"(margen sobre costo {margen.quantize(Decimal('0.01'))}% · "
            f"redondeo hacia arriba a {paso})"
        )

    # ── Agregar / quitar líneas ──────────────────────────────────────────────
    def _registrar_ultima_presentacion(self, prod, pres):
        prod_id = getattr(prod, "id", None)
        if prod_id is None:
            return
        _ULTIMA_PRESENTACION_POR_PRODUCTO[prod_id] = (
            getattr(pres, "id", None),
            str(getattr(pres, "nombre", UNIDAD)),
        )

    def _agregar_item(self):
        prod = self._resolver_producto()
        if not prod:
            QMessageBox.warning(
                self,
                "Producto Requerido",
                "Escriba o seleccione un producto válido por nombre o código de barras.",
            )
            self.combo_prod.setFocus()
            return

        cant = self._parse_decimal_positivo(self.input_cant.text())
        if cant is None:
            QMessageBox.warning(
                self, "Cantidad Inválida",
                "Ingrese una cantidad numérica válida mayor a 0 (ej. 1, 10, 2.5).",
            )
            self.input_cant.setFocus()
            self.input_cant.selectAll()
            return

        valor = self._parse_decimal_positivo(self.input_precio.text())
        if valor is None:
            QMessageBox.warning(
                self, "Precio Inválido",
                f"Ingrese un costo válido mayor a 0 (ej. 15.00, 20.50).",
            )
            self.input_precio.setFocus()
            self.input_precio.selectAll()
            return

        datos = self._calcular_linea_actual()
        if not datos:
            QMessageBox.warning(
                self, "Precio Inválido",
                "El costo ingresado no produce un total de línea válido mayor a 0.",
            )
            self.input_precio.setFocus()
            self.input_precio.selectAll()
            return

        pres = datos["presentacion"]
        presentacion_id = getattr(pres, "id", None)
        presentacion_nombre = str(getattr(pres, "nombre", UNIDAD))
        factor = datos["factor"]
        precio_presentacion = datos["precio_unitario_bs"]
        total = datos["total_linea_bs"]
        modo = self.combo_modo_costo.currentText()

        for item in self._items:
            mismo_producto = getattr(item.get("producto"), "id", None) == getattr(prod, "id", None)
            misma_presentacion = (
                item.get("presentacion_id") == presentacion_id
                and str(item.get("presentacion_nombre") or UNIDAD).strip().casefold()
                == presentacion_nombre.strip().casefold()
                and int(item.get("unidades_por_presentacion") or 1) == factor
            )
            mismo_precio = _a_decimal(item.get("precio_unitario_bs")) == precio_presentacion
            if mismo_producto and misma_presentacion and mismo_precio:
                item["cantidad"] = _a_decimal(item.get("cantidad")) + cant
                total_previo = _datos_item_compra(item)["total_linea_bs"]
                item["total_linea_bs"] = (total_previo + total).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                item["modo_costo"] = modo
                self._registrar_ultima_presentacion(prod, pres)
                self._refrescar_tabla()
                self.input_cant.setText("1")
                self.input_cant.setFocus()
                self.input_cant.selectAll()
                return

        self._items.append({
            "producto": prod,
            "presentacion_id": presentacion_id,
            "presentacion_nombre": presentacion_nombre,
            "unidades_por_presentacion": factor,
            "cantidad": cant,
            "modo_costo": modo,
            "precio_unitario_bs": precio_presentacion,
            "total_linea_bs": total,
        })
        self._registrar_ultima_presentacion(prod, pres)
        self._refrescar_tabla()

        # Preparar para siguiente entrada
        self.input_cant.setText("1")
        self.input_cant.setFocus()
        self.input_cant.selectAll()

    def _eliminar_item(self, idx: int):
        if 0 <= idx < len(self._items):
            del self._items[idx]
            self._refrescar_tabla()

    def _refrescar_tabla(self):
        self.tabla.setRowCount(len(self._items))
        total = Decimal("0.00")
        total_unidades = Decimal("0")
        icono_quitar = QPixmap(10, 10)
        icono_quitar.fill(Qt.transparent)
        pintor = QPainter(icono_quitar)
        pintor.setPen(QPen(QColor("#ffffff"), 2))
        pintor.drawLine(2, 2, 8, 8)
        pintor.drawLine(8, 2, 2, 8)
        pintor.end()
        for i, item in enumerate(self._items):
            datos = _datos_item_compra(item)
            p = datos["producto"]
            cant = datos["cantidad"]
            factor = datos["unidades_por_presentacion"]
            unidades = datos["unidades_stock"]
            precio_pres = datos["precio_unitario_bs"]
            costo_unidad = datos["costo_por_unidad"]
            sub = datos["total_linea_bs"]
            total += sub
            total_unidades += unidades

            cant_str = _formatear_cantidad(cant)
            unidades_str = _formatear_cantidad(unidades)

            it_cod = QTableWidgetItem(getattr(p, "codigo_barras", ""))
            it_cod.setTextAlignment(Qt.AlignCenter)
            self.tabla.setItem(i, 0, it_cod)

            it_desc = QTableWidgetItem(getattr(p, "descripcion", ""))
            self.tabla.setItem(i, 1, it_desc)

            it_pres = QTableWidgetItem(datos["presentacion_nombre"])
            it_pres.setTextAlignment(Qt.AlignCenter)
            self.tabla.setItem(i, 2, it_pres)

            it_cant = QTableWidgetItem(cant_str)
            it_cant.setTextAlignment(Qt.AlignCenter)
            self.tabla.setItem(i, 3, it_cant)

            it_unid = QTableWidgetItem(unidades_str)
            it_unid.setTextAlignment(Qt.AlignCenter)
            self.tabla.setItem(i, 4, it_unid)

            it_pr = QTableWidgetItem(f"{precio_pres:.2f}")
            it_pr.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.tabla.setItem(i, 5, it_pr)

            it_cu = QTableWidgetItem(f"{costo_unidad:.2f}")
            it_cu.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.tabla.setItem(i, 6, it_cu)

            it_sub = QTableWidgetItem(f"{sub:.2f}")
            it_sub.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.tabla.setItem(i, 7, it_sub)

            # Botón de eliminar
            btn_quitar = QPushButton("Quitar")
            btn_quitar.setToolTip("Quitar producto de la lista")
            btn_quitar.setAutoDefault(False)
            btn_quitar.setCursor(Qt.PointingHandCursor)
            btn_quitar.setIcon(QIcon(icono_quitar))
            btn_quitar.setIconSize(QSize(10, 10))
            btn_quitar.setMinimumHeight(22)
            btn_quitar.setMaximumHeight(BUTTON_METRICS["compact"][0])
            btn_quitar.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            btn_quitar.setStyleSheet("""
                QPushButton {
                    background-color: #991b1b;
                    color: #ffffff;
                    border: 1px solid #f87171;
                    border-radius: 6px;
                    font-size: 12px;
                    font-weight: bold;
                    padding: 0 2px;
                    min-height: 0px;
                    max-height: 28px;
                }
                QPushButton:hover {
                    background-color: #7f1d1d;
                    color: #ffffff;
                }
                QPushButton:pressed { background-color: #450a0a; }
                QPushButton:disabled { background-color: #374151; color: #f1f5f9; }
            """)
            btn_quitar.clicked.connect(lambda _, row=i: self._eliminar_item(row))

            c_widget = QWidget()
            c_widget.setObjectName("celda_accion")
            c_widget.setStyleSheet("QWidget#celda_accion { background: transparent; }")
            c_widget.setAttribute(Qt.WA_StyledBackground, False)
            c_lay = QHBoxLayout(c_widget)
            c_lay.setContentsMargins(6, 4, 6, 4)
            c_lay.addWidget(btn_quitar, 1, Qt.AlignVCenter)
            self.tabla.setCellWidget(i, self.COL_ACCION, c_widget)

        # La geometría de cada celda se fija después de instalar los widgets.
        self.tabla.setColumnWidth(self.COL_ACCION, 110)
        for i in range(self.tabla.rowCount()):
            self.tabla.setRowHeight(i, 40)
        self.lbl_total.setText(f"Total a pagar: {CURRENCY} {_formatear_bs(total)}")
        self.lbl_total_unidades.setText(
            f"Unidades al stock: {_formatear_cantidad(total_unidades)}"
        )
        normalizar_botones(self.tabla)

    def _guardar(self):
        if not self._items:
            QMessageBox.warning(self, "Sin Productos", "Agregue al menos un producto a la compra.")
            return

        num_factura = self.input_factura.text().strip()
        if not num_factura:
            QMessageBox.warning(self, "Factura Requerida", "Ingrese el número de factura del proveedor.")
            self.input_factura.setFocus()
            return

        prov_id = self.combo_prov.currentData()
        if not prov_id:
            QMessageBox.warning(self, "Proveedor Requerido", "Seleccione un proveedor.")
            return

        prov = self.session.get(Proveedor, prov_id)
        if not self.usuario or not getattr(self.usuario, "id", None):
            QMessageBox.warning(
                self, "Usuario Requerido",
                "Se requiere un usuario autenticado para registrar la compra.",
            )
            return
        usuario = self.session.get(Usuario, self.usuario.id)
        if not usuario:
            QMessageBox.warning(
                self, "Usuario Requerido",
                "El usuario autenticado no existe en la base de datos.",
            )
            return

        try:
            # Refrescar productos en la sesión activa
            items_frescos = []
            for item in self._items:
                datos = _datos_item_compra(item)
                prod = self.session.get(Producto, datos["producto"].id)
                items_frescos.append({
                    "producto": prod,
                    "presentacion": datos["presentacion_id"],
                    "cantidad": datos["cantidad"],
                    "precio_unitario_bs": datos["precio_unitario_bs"],
                    "total_linea_bs": datos["total_linea_bs"],
                })

            registrar_compra(
                session=self.session,
                usuario=usuario,
                proveedor=prov,
                numero_factura=num_factura,
                items=items_frescos,
                observacion=self.input_obs.text().strip() or None,
                actualizar_precio_compra=self.chk_actualizar_precio.isChecked(),
            )
            self.session.commit()
            QMessageBox.information(
                self,
                "Compra Registrada",
                f"La compra con factura N° {num_factura} fue registrada exitosamente.\n"
                f"Se actualizó el stock y el costo promedio ponderado de los productos."
            )
            self.accept()
        except ValueError as e:
            self.session.rollback()
            QMessageBox.warning(self, "Datos Inválidos", str(e))
        except Exception as e:
            self.session.rollback()
            QMessageBox.critical(self, "Error al Registrar Compra", f"No se pudo registrar la compra:\n{e}")

    def closeEvent(self, event):
        if self._propia_sesion:
            self.session.close()
        super().closeEvent(event)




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


class DetalleCompraDialog(QDialog):
    """Muestra el detalle completo de una compra registrada."""

    def __init__(self, compra: Compra, parent=None):
        super().__init__(parent)
        self.compra = compra
        self.setWindowTitle(f"Detalle de Compra – Factura #{compra.numero_factura}")
        self.setMinimumSize(900, 540)
        self._build_ui()
        normalizar_botones(self)

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setSpacing(12)
        lay.setContentsMargins(20, 20, 20, 20)

        c = self.compra
        prov_nom = c.proveedor.razon_social if c.proveedor else "Sin proveedor"
        prov_nit = c.proveedor.nit if c.proveedor else "-"
        usuario_nom = c.usuario.username if c.usuario else "-"

        # Cabecera
        card_hdr = QFrame()
        card_hdr.setObjectName("card")
        card_hdr.setStyleSheet("background-color: #1e293b; border: 1px solid #334155; border-radius: 8px;")
        card_hdr_lay = QVBoxLayout(card_hdr)
        card_hdr_lay.setContentsMargins(16, 14, 16, 14)
        card_hdr_lay.setSpacing(6)

        info_html = (
            f"<div style='font-size: 15px; color: #ffffff;'><b>Factura N°:</b> <span style='color: #38bdf8;'>{c.numero_factura}</span> &nbsp;&nbsp;|&nbsp;&nbsp; "
            f"<b>Fecha:</b> {c.fecha.strftime('%d/%m/%Y %H:%M')}</div>"
            f"<div style='font-size: 13px; color: #94a3b8; margin-top: 6px; line-height: 1.4;'>"
            f"<b>Proveedor:</b> <span style='color: #f1f5f9; font-weight: 600;'>{prov_nom}</span> &nbsp; (NIT: {prov_nit})<br>"
            f"<b>Registrado por:</b> <span style='color: #f1f5f9;'>{usuario_nom}</span>"
        )
        estado_c = getattr(c, "estado", Compra.ESTADO_COMPLETADA)
        color_estado = "#22c55e" if estado_c == Compra.ESTADO_COMPLETADA else "#ef4444"
        info_html += (
            f"&nbsp;&nbsp;|&nbsp;&nbsp;<b>Estado:</b> "
            f"<span style='color:{color_estado}; font-weight:bold;'>{estado_c.upper()}</span>"
        )
        if c.observacion:
            info_html += f"<br><b>Observación:</b> <i style='color: #cbd5e1;'>{c.observacion}</i>"
        if estado_c == Compra.ESTADO_ANULADA:
            anulador = None
            try:
                anulador = c.anulado_por.username if getattr(c, "anulado_por", None) else None
            except Exception:
                logger.warning(
                    "No se pudo leer el usuario que anuló la compra #%s.",
                    getattr(c, "id", "?"), exc_info=True,
                )
                anulador = None
            if not anulador:
                anulador = f"ID {c.anulado_por_id}" if getattr(c, "anulado_por_id", None) else "administrador"
            fecha_an = getattr(c, "fecha_anulacion", None)
            cuando = fecha_an.strftime('%d/%m/%Y %H:%M') if fecha_an else "-"
            info_html += (
                f"<br><b>Anulada:</b> por {anulador} el {cuando}"
            )
            if getattr(c, "motivo_anulacion", None):
                info_html += f" &nbsp;|&nbsp; <b>Motivo:</b> {c.motivo_anulacion}"
        info_html += "</div>"

        lbl_info = QLabel(info_html)
        lbl_info.setTextFormat(Qt.RichText)
        card_hdr_lay.addWidget(lbl_info)
        lay.addWidget(card_hdr)

        # Subtítulo de artículos
        lbl_art = QLabel("Detalle de Productos Ingresados:")
        lbl_art.setStyleSheet("font-weight: bold; font-size: 13px; color: #f8fafc; margin-top: 4px;")
        lay.addWidget(lbl_art)

        # Tabla de artículos
        tabla = QTableWidget(len(c.detalles), 8)
        tabla.setHorizontalHeaderLabels([
            "Código", "Descripción", "Presentación", "Cant.",
            "Unidades al stock", f"P. Presentación {CURRENCY}",
            f"Costo por unidad {CURRENCY}", f"Subtotal {CURRENCY}",
        ])
        tabla.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        tabla.setColumnWidth(0, 105)
        tabla.setColumnWidth(2, 110)
        tabla.setColumnWidth(3, 60)
        tabla.setColumnWidth(4, 105)
        tabla.setColumnWidth(5, 120)
        tabla.setColumnWidth(6, 115)
        tabla.setColumnWidth(7, 110)
        tabla.setEditTriggers(QAbstractItemView.NoEditTriggers)
        tabla.verticalHeader().setVisible(False)
        tabla.setAlternatingRowColors(True)

        for i, d in enumerate(c.detalles):
            cod = d.producto.codigo_barras if d.producto else ""
            desc = d.producto.descripcion if d.producto else ""
            datos = _datos_item_compra({
                "producto": d.producto,
                "presentacion_id": getattr(d, "presentacion_id", None),
                "presentacion_nombre": getattr(d, "presentacion_nombre", None) or UNIDAD,
                "unidades_por_presentacion": getattr(d, "unidades_por_presentacion", 1),
                "cantidad": d.cantidad,
                "precio_unitario_bs": d.precio_unitario_bs,
                "total_linea_bs": d.total_linea_bs,
            })
            cant_str = _formatear_cantidad(datos["cantidad"])
            unidades_str = _formatear_cantidad(datos["unidades_stock"])

            it_cod = QTableWidgetItem(cod)
            it_cod.setTextAlignment(Qt.AlignCenter)
            tabla.setItem(i, 0, it_cod)

            tabla.setItem(i, 1, QTableWidgetItem(desc))

            it_pres = QTableWidgetItem(datos["presentacion_nombre"])
            it_pres.setTextAlignment(Qt.AlignCenter)
            tabla.setItem(i, 2, it_pres)

            it_cant = QTableWidgetItem(cant_str)
            it_cant.setTextAlignment(Qt.AlignCenter)
            tabla.setItem(i, 3, it_cant)

            it_unid = QTableWidgetItem(unidades_str)
            it_unid.setTextAlignment(Qt.AlignCenter)
            tabla.setItem(i, 4, it_unid)

            it_pr = QTableWidgetItem(f"{datos['precio_unitario_bs']:.2f}")
            it_pr.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            tabla.setItem(i, 5, it_pr)

            it_cu = QTableWidgetItem(f"{datos['costo_por_unidad']:.2f}")
            it_cu.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            tabla.setItem(i, 6, it_cu)

            it_sub = QTableWidgetItem(f"{datos['total_linea_bs']:.2f}")
            it_sub.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            tabla.setItem(i, 7, it_sub)

        lay.addWidget(tabla, 1)

        # Total y Cerrar
        bot = QHBoxLayout()
        lbl_tot = QLabel(f"TOTAL COMPRA: {CURRENCY} {c.total_bs:.2f}")
        lbl_tot.setStyleSheet("font-size: 19px; font-weight: bold; color: #10b981;")
        bot.addWidget(lbl_tot)
        bot.addStretch()

        btn_cerrar = QPushButton("Cerrar")
        btn_cerrar.setFixedHeight(36)
        btn_cerrar.setFixedWidth(110)
        btn_cerrar.setCursor(Qt.PointingHandCursor)
        btn_cerrar.clicked.connect(self.accept)
        bot.addWidget(btn_cerrar)

        lay.addLayout(bot)


class ComprasWidget(QWidget):
    """Panel de historial y gestión de compras a proveedores con filtros avanzados y exportación."""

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
        """Refresca el historial de compras conservando los filtros actuales."""
        try:
            self.session.expire_all()
        except Exception:
            logger.exception("No se pudo refrescar la sesión de compras.")
            mostrar_aviso_secundario(
                self, "No se pudo refrescar la sesión de compras; el detalle quedó en el registro."
            )
        self._cargar_proveedores_filtro()
        self._cargar_compras()

    def _cargar_proveedores_filtro(self):
        """Recarga el combo de proveedores conservando la selección actual."""
        if not hasattr(self, "combo_prov_filtro"):
            return
        actual = self.combo_prov_filtro.currentData()
        self.combo_prov_filtro.blockSignals(True)
        self.combo_prov_filtro.clear()
        self.combo_prov_filtro.addItem("Todos los proveedores", None)
        try:
            for p in self.session.query(Proveedor).order_by(Proveedor.razon_social).all():
                self.combo_prov_filtro.addItem(p.razon_social, p.id)
        except Exception:
            logger.exception("No se pudo recargar el filtro de proveedores de compras.")
            mostrar_aviso_secundario(
                self, "No se pudo recargar el filtro de proveedores."
            )
        idx = self.combo_prov_filtro.findData(actual) if actual else 0
        self.combo_prov_filtro.setCurrentIndex(max(idx, 0))
        self.combo_prov_filtro.blockSignals(False)

    def _build_ui(self):
        self._timer_busqueda = QTimer(self)
        self._timer_busqueda.setSingleShot(True)
        self._timer_busqueda.setInterval(300)
        self._timer_busqueda.timeout.connect(self._buscar_ahora)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(14)

        # ── 1. Barra de Título y Botones Principales ─────────────────────────
        top_bar = QHBoxLayout()
        top_bar.addStretch()
        lbl_tit = QLabel("COMPRAS Y ABASTECIMIENTO")
        lbl_tit.setFont(QFont("Segoe UI", 15, QFont.Bold))
        lbl_tit.setStyleSheet("color: #ffffff; letter-spacing: 0.5px;")
        lay.addWidget(lbl_tit)

        # Botón Exportar Excel
        self.btn_export_excel = QPushButton("Excel")
        self.btn_export_excel.setToolTip("Exportar Excel")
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
        top_bar.addWidget(self.btn_export_excel)

        # Botón Exportar PDF
        self.btn_export_pdf = QPushButton("PDF")
        self.btn_export_pdf.setToolTip("Exportar PDF")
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
        top_bar.addWidget(self.btn_export_pdf)

        # Botón + Nueva Compra
        self.btn_nueva = QPushButton("+ Compra")
        self.btn_nueva.setToolTip("Registrar nueva compra")
        self.btn_nueva.setFixedHeight(36)
        self.btn_nueva.setCursor(Qt.PointingHandCursor)
        self.btn_nueva.setStyleSheet("""
            QPushButton {
                background-color: #0ea5e9;
                color: #ffffff;
                border: none;
                border-radius: 6px;
                padding: 0 20px;
                font-size: 13px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #38bdf8;
            }
        """)
        self.btn_nueva.clicked.connect(self._nueva_compra)
        top_bar.addWidget(self.btn_nueva)

        lay.addLayout(top_bar)

        # ── 2. Tarjetas Resumen (KPIs) ───────────────────────────────────────
        kpis_lay = QGridLayout()
        kpis_lay.setSpacing(14)

        card1, self.lbl_kpi_total, self.lbl_kpi_total_sub = _crear_kpi_card("Total Invertido en Compras", f"{CURRENCY} 0.00", "#10b981", "En el período seleccionado")
        card2, self.lbl_kpi_cant, self.lbl_kpi_cant_sub = _crear_kpi_card("Facturas / Compras", "0", "#38bdf8", "Transacciones registradas")
        card3, self.lbl_kpi_provs, self.lbl_kpi_provs_sub = _crear_kpi_card("Proveedores Atendidos", "0", "#a855f7", "Diferentes proveedores")

        kpis_lay.addWidget(card1, 0, 0)
        kpis_lay.addWidget(card2, 0, 1)
        kpis_lay.addWidget(card3, 1, 0, 1, 2)
        lay.addLayout(kpis_lay)

        # ── 3. Barra de Filtros (Día, Mes, Año, Búsqueda) ────────────────────
        filter_frame = QFrame()
        filter_frame.setObjectName("card")
        filter_frame.setStyleSheet("background-color: #1e293b; border: 1px solid #334155; border-radius: 8px;")
        filter_lay = QVBoxLayout(filter_frame)
        filter_lay.setContentsMargins(14, 10, 14, 10)
        filter_lay.setSpacing(10)
        periodo_lay = QHBoxLayout()
        busqueda_lay = QHBoxLayout()

        lbl_filtro = QLabel("Filtrar por:")
        lbl_filtro.setStyleSheet("font-weight: bold; color: #e2e8f0; font-size: 13px;")
        periodo_lay.addWidget(lbl_filtro)

        self.combo_periodo = QComboBox()
        self.combo_periodo.setFixedHeight(34)
        self.combo_periodo.addItems([
            "Todos los registros",
            "Hoy",
            "Por Día",
            "Por Mes",
            "Por Año",
        ])
        # Punto 7: Compras abre en "Por Mes" con el mes actual.
        self.combo_periodo.setCurrentText("Por Mes")
        self.combo_periodo.currentIndexChanged.connect(self._on_periodo_cambiado)
        periodo_lay.addWidget(self.combo_periodo)

        # Date Picker para Día o Hoy
        self.date_picker = QDateEdit()
        self.date_picker.setFixedHeight(34)
        self.date_picker.setFixedWidth(130)
        self.date_picker.setCalendarPopup(True)
        self.date_picker.setDate(QDate.currentDate())
        self.date_picker.setDisplayFormat("dd/MM/yyyy")
        configurar_calendario_elegante(self.date_picker)
        self.date_picker.dateChanged.connect(self._cargar_desde_filtro)
        periodo_lay.addWidget(self.date_picker)

        # Selector de Mes
        self.combo_mes = QComboBox()
        self.combo_mes.setFixedHeight(34)
        meses = ["Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
                 "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"]
        self.combo_mes.addItems(meses)
        self.combo_mes.setCurrentIndex(datetime.now().month - 1)
        self.combo_mes.currentIndexChanged.connect(self._cargar_desde_filtro)
        periodo_lay.addWidget(self.combo_mes)

        # Selector de Año
        self.combo_anio = QComboBox()
        self.combo_anio.setFixedHeight(34)
        current_year = datetime.now().year
        for y in range(current_year - 5, current_year + 3):
            self.combo_anio.addItem(str(y))
        self.combo_anio.setCurrentText(str(current_year))
        self.combo_anio.currentIndexChanged.connect(self._cargar_desde_filtro)
        periodo_lay.addWidget(self.combo_anio)

        # Filtro por proveedor
        self.combo_prov_filtro = QComboBox()
        self.combo_prov_filtro.setFixedHeight(34)
        self.combo_prov_filtro.setMinimumWidth(170)
        self.combo_prov_filtro.addItem("Todos los proveedores", None)
        try:
            for p in self.session.query(Proveedor).order_by(Proveedor.razon_social).all():
                self.combo_prov_filtro.addItem(p.razon_social, p.id)
        except Exception:
            logger.exception("No se pudieron cargar los proveedores en el filtro de compras.")
        self.combo_prov_filtro.currentIndexChanged.connect(self._cargar_desde_filtro)
        busqueda_lay.addWidget(self.combo_prov_filtro, 1)

        # Búsqueda rápida por texto
        self.input_buscar = QLineEdit()
        self.input_buscar.setFixedHeight(34)
        self.input_buscar.setFixedWidth(270)
        self.input_buscar.setPlaceholderText("🔍 Buscar factura, proveedor, usuario...")
        self.input_buscar.textChanged.connect(self._on_texto_busqueda)
        busqueda_lay.addWidget(self.input_buscar, 2)
        filter_lay.addLayout(periodo_lay)
        filter_lay.addLayout(busqueda_lay)

        lay.addWidget(filter_frame)

        # ── 4. Tabla de Compras ──────────────────────────────────────────────
        self.tabla = QTableWidget(0, 8)
        self.tabla.setHorizontalHeaderLabels([
            "ID", "N° Factura", "Proveedor", "Fecha y Hora", f"Total {CURRENCY}", "Registrado por", "Observación", "Acción"
        ])
        header = self.tabla.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        self.tabla.setColumnWidth(0, 55)
        self.tabla.setColumnWidth(1, 120)
        self.tabla.setColumnWidth(3, 140)
        self.tabla.setColumnWidth(4, 110)
        self.tabla.setColumnWidth(5, 120)
        self.tabla.setColumnWidth(6, 150)
        self.tabla.setColumnWidth(7, 105)
        self.tabla.verticalHeader().setDefaultSectionSize(42)

        self.tabla.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tabla.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tabla.setAlternatingRowColors(True)
        self.tabla.verticalHeader().setVisible(False)
        self.tabla.doubleClicked.connect(self._ver_detalle)
        lay.addWidget(self.tabla, 1)

        # ── 5. Barra Inferior de Acciones ────────────────────────────────────
        bot_bar = QHBoxLayout()
        self.btn_detalle = QPushButton("Ver compra")
        self.btn_detalle.setToolTip("Ver detalle de compra")
        self.btn_detalle.setFixedHeight(34)
        self.btn_detalle.setCursor(Qt.PointingHandCursor)
        self.btn_detalle.setStyleSheet("""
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
        self.btn_detalle.clicked.connect(self._ver_detalle)
        bot_bar.addWidget(self.btn_detalle)

        self.btn_anular_compra = QPushButton("Anular compra")
        self.btn_anular_compra.setToolTip("Anular compra y revertir stock")
        self.btn_anular_compra.setObjectName("btn_danger")
        self.btn_anular_compra.setFixedHeight(34)
        self.btn_anular_compra.setCursor(Qt.PointingHandCursor)
        self.btn_anular_compra.setStyleSheet("""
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
        self.btn_anular_compra.clicked.connect(self._anular_compra)
        bot_bar.addWidget(self.btn_anular_compra)
        if not self.usuario.es_admin():
            self.btn_anular_compra.hide()

        bot_bar.addStretch()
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
        bot_bar.addWidget(self.btn_anterior)

        self.btn_siguiente = QPushButton("Siguiente ▶")
        self.btn_siguiente.setFixedHeight(34)
        self.btn_siguiente.setCursor(Qt.PointingHandCursor)
        self.btn_siguiente.setStyleSheet(estilo_pag)
        self.btn_siguiente.clicked.connect(lambda: self._cambiar_pagina(1))
        bot_bar.addWidget(self.btn_siguiente)

        self.lbl_conteo = QLabel("Mostrando 0 compras")
        self.lbl_conteo.setStyleSheet("color: #94a3b8; font-size: 12px; font-weight: 500;")
        bot_bar.addWidget(self.lbl_conteo)
        lay.addLayout(bot_bar)
        normalizar_botones(self)
        igualar_fila(top_bar, self.btn_export_excel, self.btn_export_pdf,
                     self.btn_nueva, tipo="standard", max_ancho=180)
        igualar_fila(bot_bar, self.btn_detalle, self.btn_anular_compra,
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
        prov_id = None
        if hasattr(self, "combo_prov_filtro"):
            prov_id = self.combo_prov_filtro.currentData()
        return {
            "inicio": inicio,
            "fin": fin,
            "periodo_str": periodo_str,
            "proveedor_id": prov_id,
            "texto": self.input_buscar.text().strip() if hasattr(self, "input_buscar") else "",
        }

    def _query_compras_filtradas(self, columnas=None):
        """Consulta base con todos los filtros del listado (sin paginar)."""
        return _query_compras_filtradas_sql(
            self.session, self._parametros_filtro(), columnas
        )

    def _cargar_desde_filtro(self):
        """Al cambiar un filtro se detiene la espera y se vuelve a la página 1."""
        self._timer_busqueda.stop()
        self._pagina_actual = 1
        self._cargar_compras()

    def _on_texto_busqueda(self, _texto: str):
        self._timer_busqueda.start()

    def _buscar_ahora(self):
        self._pagina_actual = 1
        self._cargar_compras()

    def _cambiar_pagina(self, delta: int):
        total_paginas = max(1, (self._total_registros + PAGE_SIZE - 1) // PAGE_SIZE)
        destino = self._pagina_actual + delta
        if 1 <= destino <= total_paginas:
            self._pagina_actual = destino
            self._cargar_compras()

    def _compras_para_exportar(self) -> list[Compra]:
        """Todas las compras que cumplen el filtro, no solo la página visible."""
        return _cargar_compras_para_exportar(self.session, self._parametros_filtro())

    def _cargar_compras(self):
        _, _, periodo_str = self._obtener_fechas_filtro()
        base = self._query_compras_filtradas(
            [Compra.id, Compra.estado, Compra.proveedor_id]
        ).subquery()
        total, provs_unicos = self.session.query(
            func.count(base.c.id),
            func.count(func.distinct(base.c.proveedor_id)),
        ).select_from(base).one()
        total = int(total or 0)
        provs_unicos = int(provs_unicos or 0)

        total_num = self.session.query(
            func.coalesce(
                func.sum(func.coalesce(
                    DetalleCompra._total_linea_c * 1000,
                    cast(
                        (
                            DetalleCompra._cantidad_m * DetalleCompra._precio_unitario_c
                            + 500
                        ) / 1000,
                        Integer,
                    ) * 1000,
                    0,
                )),
                0,
            )
        ).select_from(DetalleCompra).join(
            base, base.c.id == DetalleCompra.compra_id
        ).filter(base.c.estado == Compra.ESTADO_COMPLETADA).scalar()
        # Enteros (centavos × 1000) divididos una sola vez a Bolivianos.
        total_monto = Decimal(int(total_num or 0)) / Decimal(100000)

        self._total_registros = total
        total_paginas = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        if self._pagina_actual > total_paginas:
            self._pagina_actual = total_paginas
        offset = (self._pagina_actual - 1) * PAGE_SIZE

        compras = (
            self._query_compras_filtradas()
            .options(
                joinedload(Compra.proveedor),
                joinedload(Compra.usuario),
                joinedload(Compra.detalles),
            )
            .order_by(Compra.fecha.desc(), Compra.id.desc())
            .limit(PAGE_SIZE)
            .offset(offset)
            .all()
        )

        # Actualizar Tarjetas KPI (las compras anuladas no cuentan como inversión)
        self.lbl_kpi_total.setText(f"{CURRENCY} {total_monto:,.2f}")
        self.lbl_kpi_cant.setText(f"{total} compras")
        self.lbl_kpi_provs.setText(f"{provs_unicos} proveedores")

        # Actualizar Tabla (solo la página actual)
        self.tabla.setRowCount(len(compras))
        for i, c in enumerate(compras):
            prov_nom = c.proveedor.razon_social if c.proveedor else "Sin proveedor"
            usr_nom = c.usuario.username if c.usuario else "-"

            it_id = QTableWidgetItem(str(c.id))
            it_id.setTextAlignment(Qt.AlignCenter)
            self.tabla.setItem(i, 0, it_id)

            it_fac = QTableWidgetItem(c.numero_factura)
            it_fac.setTextAlignment(Qt.AlignCenter)
            self.tabla.setItem(i, 1, it_fac)

            self.tabla.setItem(i, 2, QTableWidgetItem(prov_nom))

            it_fec = QTableWidgetItem(c.fecha.strftime("%d/%m/%Y %H:%M"))
            it_fec.setTextAlignment(Qt.AlignCenter)
            self.tabla.setItem(i, 3, it_fec)

            it_tot = QTableWidgetItem(f"{c.total_bs:,.2f}")
            it_tot.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            it_tot.setForeground(QColor("#10b981"))
            font_b = it_tot.font()
            font_b.setBold(True)
            it_tot.setFont(font_b)
            self.tabla.setItem(i, 4, it_tot)

            it_usr = QTableWidgetItem(usr_nom)
            it_usr.setTextAlignment(Qt.AlignCenter)
            self.tabla.setItem(i, 5, it_usr)

            obs_txt = c.observacion or "-"
            if getattr(c, "estado", Compra.ESTADO_COMPLETADA) == Compra.ESTADO_ANULADA:
                obs_txt = f"[ANULADA] {c.motivo_anulacion or ''}".strip()
                if c.observacion:
                    obs_txt += f" — {c.observacion}"
            self.tabla.setItem(i, 6, QTableWidgetItem(obs_txt))

            btn_ver = QPushButton("👁 Ver")
            btn_ver.setCursor(Qt.PointingHandCursor)
            btn_ver.setFixedHeight(28)
            btn_ver.setMinimumWidth(88)
            btn_ver.setStyleSheet("""
                QPushButton {
                    background-color: #1e293b;
                    color: #38bdf8;
                    border: 1px solid #0284c7;
                    border-radius: 6px;
                    font-size: 12px;
                    font-weight: 600;
                    padding: 0 12px;
                    min-height: 0px;
                    max-height: 28px;
                }
                QPushButton:hover {
                    background-color: #0284c7;
                    color: #ffffff;
                }
            """)
            btn_ver.clicked.connect(
                lambda _, compra_id=c.id: self._ver_detalle_id(compra_id)
            )
            self.tabla.setCellWidget(i, 7, btn_ver)

            self.tabla.item(i, 0).setData(Qt.UserRole, c.id)

        if total == 0:
            texto_conteo = "0 de 0 | Pág. 1/1"
        else:
            texto_conteo = (
                f"{offset + 1}-{offset + len(compras)} de {total} "
                f"| Pág. {self._pagina_actual}/{total_paginas}"
            )
        self.lbl_conteo.setText(texto_conteo)
        self.lbl_conteo.setToolTip(periodo_str)
        self.btn_anterior.setEnabled(self._pagina_actual > 1)
        self.btn_siguiente.setEnabled(self._pagina_actual < total_paginas)
        normalizar_botones(self.tabla)

    def _get_compra_seleccionada(self) -> Compra | None:
        row = self.tabla.currentRow()
        if row < 0:
            return None
        c_id = self.tabla.item(row, 0).data(Qt.UserRole)
        return self.session.get(Compra, c_id)

    def _ver_detalle(self):
        c = self._get_compra_seleccionada()
        if not c:
            QMessageBox.information(self, "Seleccionar", "Haga clic en una compra de la lista para ver su detalle.")
            return
        dlg = DetalleCompraDialog(c, parent=self)
        dlg.exec()

    def _ver_detalle_id(self, compra_id: int):
        """Abre el detalle de una compra desde el botón de la columna Acción."""
        c = self.session.get(Compra, compra_id)
        if not c:
            QMessageBox.warning(self, "Compra no encontrada", "La compra seleccionada ya no existe.")
            return
        dlg = DetalleCompraDialog(c, parent=self)
        dlg.exec()

    def _nueva_compra(self):
        dlg = NuevaCompraDialog(usuario=self.usuario, parent=self)
        if dlg.exec():
            self.actualizar()
            self.datos_actualizados.emit("compra")

    def _anular_compra(self):
        if not self.usuario.es_admin():
            QMessageBox.warning(
                self, "Permiso denegado",
                "Solo un administrador puede anular compras.",
            )
            return

        c = self._get_compra_seleccionada()
        if not c:
            QMessageBox.information(
                self, "Seleccionar",
                "Haga clic en una compra de la lista para anularla.",
            )
            return
        if getattr(c, "estado", Compra.ESTADO_COMPLETADA) == Compra.ESTADO_ANULADA:
            QMessageBox.information(self, "Info", "Esta compra ya está anulada.")
            return

        resp = QMessageBox.question(
            self, "Anular compra",
            f"¿Está seguro de anular la compra #{c.id} (factura {c.numero_factura}) "
            f"por {CURRENCY} {c.total_bs:.2f}?\n\n"
            "Se revertirá del stock la cantidad de todos los productos comprados.",
            QMessageBox.Yes | QMessageBox.No,
        )
        if resp != QMessageBox.Yes:
            return

        motivo, ok = QInputDialog.getText(
            self,
            "Motivo de anulación",
            f"Indique el motivo para anular la compra de la factura {c.numero_factura}:",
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
            anular_compra(self.session, c, self.usuario, motivo)
            self.session.commit()
            self.session.expire_all()
            self._cargar_compras()
            self.datos_actualizados.emit("compra")
            QMessageBox.information(
                self, "Éxito",
                "La compra fue anulada y el stock fue revertido correctamente.",
            )
        except (PermisoDenegadoError, ValueError) as e:
            self.session.rollback()
            QMessageBox.warning(self, "No se pudo anular", str(e))
        except Exception as e:
            self.session.rollback()
            QMessageBox.critical(
                self, "Error",
                f"No se pudo anular la compra:\n{e}",
            )

    def _exportar_excel(self):
        if self._trabajo.activo:
            return
        params = self._parametros_filtro()
        periodo_str = params["periodo_str"]
        def_name = f"compras_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        path, _ = QFileDialog.getSaveFileName(self, "Exportar Compras a Excel", def_name, "Archivos Excel (*.xlsx)")
        if not path:
            return

        def tarea(session):
            compras = _cargar_compras_para_exportar(session, params)
            if not compras:
                return False
            exportar_compras_excel(compras, path, periodo_str)
            return True

        def al_exito(hay_datos):
            if not hay_datos:
                QMessageBox.warning(self, "Sin Datos", "No hay compras registradas en el período seleccionado para exportar.")
                return
            res = QMessageBox.question(
                self, "Exportación Exitosa",
                f"El reporte de compras en Excel se guardó correctamente en:\n{path}\n\n¿Desea abrir el archivo ahora?",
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
        def_name = f"compras_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
        path, _ = QFileDialog.getSaveFileName(self, "Exportar Compras a PDF", def_name, "Archivos PDF (*.pdf)")
        if not path:
            return

        def tarea(session):
            compras = _cargar_compras_para_exportar(session, params)
            if not compras:
                return False
            exportar_compras_pdf(compras, path, periodo_str)
            return True

        def al_exito(hay_datos):
            if not hay_datos:
                QMessageBox.warning(self, "Sin Datos", "No hay compras registradas en el período seleccionado para exportar.")
                return
            res = QMessageBox.question(
                self, "Exportación Exitosa",
                f"El reporte de compras en PDF se generó exitosamente en:\n{path}\n\n¿Desea abrir el documento ahora?",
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
