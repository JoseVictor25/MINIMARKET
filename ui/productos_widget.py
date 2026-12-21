"""
ui/productos_widget.py – CRUD completo de productos y categorías.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from PyQt5.QtCore import Qt, pyqtSignal, QTimer, QThread
from PyQt5.QtGui import QKeySequence
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QSplitter,
    QLabel, QLineEdit, QPushButton, QTableWidget,
    QTableWidgetItem, QHeaderView, QDialog, QFormLayout,
    QComboBox, QDoubleSpinBox, QCheckBox, QMessageBox,
    QAbstractItemView, QFrame, QSpinBox, QApplication,
    QShortcut, QStyledItemDelegate, QInputDialog,
)

from sqlalchemy import func, or_
from sqlalchemy.orm import joinedload

from database import SessionLocal
from models.producto import Producto, UNIDADES_CON_FRACCION
from models.presentacion import Presentacion, UNIDAD
from models.categoria import Categoria
from models.ajuste_inventario import AjusteInventario
from config import CURRENCY, PAGE_SIZE
from services.log_service import obtener_logger
from ui.avisos import mostrar_aviso_secundario
from ui.styles import PALETTE, normalizar_botones, igualar_fila
from services.barcode_service import normalizar_codigo_barras, consultar_producto_online
from services.inventario_service import ajustar_stock

logger = obtener_logger("ui.productos")


class ReconocimientoBarcodeWorker(QThread):
    resultado = pyqtSignal(dict)
    error = pyqtSignal(str)

    def __init__(self, codigo: str):
        super().__init__()
        self.codigo = codigo

    def run(self):
        try:
            datos = consultar_producto_online(self.codigo, timeout_segundos=2.5)
            self.resultado.emit(datos or {})
        except Exception as e:
            self.error.emit(str(e))


class ProductoDialog(QDialog):
    """Formulario para crear / editar un producto con soporte de escaneo inteligente."""

    def __init__(self, session, producto=None, parent=None, codigo_inicial: str = "",
                 usuario=None):
        super().__init__(parent)
        self.session = session
        self.producto = producto
        self.codigo_inicial = codigo_inicial
        self.usuario = usuario
        self._worker_reconocimiento: ReconocimientoBarcodeWorker | None = None
        self._presentaciones: list[dict] = []

        self.setWindowTitle("📦 Registrar Producto" if not producto else "✏ Editar Producto")
        self.setMinimumWidth(480)
        self.resize(600, self.height())
        self._build_ui()
        normalizar_botones(self)
        igualar_fila(self._btn_row, self._btn_cancel, self.btn_save,
                     colores=("standard", "success"), max_ancho=200)

        if producto:
            self._cargar_datos()
        else:
            self._presentaciones = [
                {"id": None, "nombre": UNIDAD, "unidades": 1}
            ]
            self._refrescar_tabla_presentaciones()
            if codigo_inicial:
                self.input_codigo.setText(codigo_inicial)
                QTimer.singleShot(100, self._procesar_codigo_escaneado)

    def showEvent(self, event):
        super().showEvent(event)
        QTimer.singleShot(60, self._auto_enfocar)

    def _auto_enfocar(self):
        if not self.producto and not self.codigo_inicial:
            self.input_codigo.setFocus()
            self.input_codigo.selectAll()
        else:
            self.input_desc.setFocus()
            self.input_desc.selectAll()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 20)
        root.setSpacing(14)

        # ── Encabezado Moderno con Badge ──────────────────────────────
        hdr = QHBoxLayout()
        hdr.setSpacing(14)

        icon_frame = QFrame()
        icon_frame.setFixedSize(48, 48)
        icon_frame.setStyleSheet(f"""
            QFrame {{
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                    stop:0 #0284c7, stop:1 #0ea5e9);
                border-radius: 12px;
                border: 1px solid #38bdf8;
            }}
        """)
        icon_lay = QVBoxLayout(icon_frame)
        icon_lay.setContentsMargins(0, 0, 0, 0)
        lbl_ico = QLabel("📦")
        lbl_ico.setAlignment(Qt.AlignCenter)
        lbl_ico.setStyleSheet("font-size: 24px; background: transparent; border: none;")
        icon_lay.addWidget(lbl_ico)
        hdr.addWidget(icon_frame)

        hdr_texts = QVBoxLayout()
        hdr_texts.setSpacing(2)
        lbl_tit = QLabel("Registrar Producto con Escáner" if not self.producto else "Editar Producto")
        lbl_tit.setStyleSheet("font-size: 16px; font-weight: bold; color: #ffffff; background: transparent; border: none;")
        hdr_texts.addWidget(lbl_tit)

        lbl_sub = QLabel("Pase el producto por el lector o complete la información del catálogo.")
        lbl_sub.setStyleSheet("color: #94a3b8; font-size: 12px; background: transparent; border: none;")
        hdr_texts.addWidget(lbl_sub)
        hdr.addLayout(hdr_texts)
        hdr.addStretch()
        root.addLayout(hdr)

        # ── Card 1: Identificación y Categoría ─────────────────────────
        card_id = QFrame()
        card_id.setStyleSheet("""
            QFrame {
                background: #16202e;
                border: 1px solid #283548;
                border-radius: 12px;
            }
        """)
        lay_id = QVBoxLayout(card_id)
        lay_id.setContentsMargins(16, 14, 16, 14)
        lay_id.setSpacing(10)

        # Código de barras
        lbl_cod = QLabel("CÓDIGO DE BARRAS *")
        lbl_cod.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: bold; letter-spacing: 0.8px; border: none; background: transparent;")
        lay_id.addWidget(lbl_cod)

        row_codigo = QHBoxLayout()
        row_codigo.setSpacing(8)

        self.input_codigo = QLineEdit()
        self.input_codigo.setFixedHeight(40)
        self.input_codigo.setPlaceholderText("Pase el producto por el lector o escriba el código...")
        self.input_codigo.setStyleSheet(f"""
            QLineEdit {{
                font-size: 14px;
                font-weight: bold;
                padding: 6px 12px;
                background: #101722;
                border: 1.5px solid #2e3c50;
                border-radius: 8px;
                color: #ffffff;
            }}
            QLineEdit:focus {{
                border: 2px solid {PALETTE['accent']};
                background: #131c2a;
            }}
        """)
        self.input_codigo.returnPressed.connect(self._on_codigo_enter)
        row_codigo.addWidget(self.input_codigo, 1)

        self.btn_reconocer = QPushButton("🔍 Reconocer")
        self.btn_reconocer.setFixedHeight(40)
        self.btn_reconocer.setCursor(Qt.PointingHandCursor)
        self.btn_reconocer.setToolTip("Buscar automáticamente el nombre y datos del producto en internet")
        self.btn_reconocer.setStyleSheet(f"""
            QPushButton {{
                background: #0284c7;
                color: #ffffff;
                border: none;
                border-radius: 8px;
                padding: 0 16px;
                font-weight: bold;
                font-size: 12px;
            }}
            QPushButton:hover {{
                background: #0ea5e9;
            }}
            QPushButton:pressed {{
                background: #0369a1;
            }}
        """)
        self.btn_reconocer.clicked.connect(self._on_codigo_enter)
        row_codigo.addWidget(self.btn_reconocer)
        lay_id.addLayout(row_codigo)

        # Estado del lector / escáner
        self.lbl_scanner_status = QLabel("📷 Lector activo: Pase el producto por la máquina y presione Enter")
        self.lbl_scanner_status.setStyleSheet("""
            background: #0f172a;
            color: #38bdf8;
            font-size: 11px;
            border-radius: 6px;
            padding: 5px 10px;
            border: 1px solid #1e293b;
        """)
        lay_id.addWidget(self.lbl_scanner_status)

        # Descripción
        lbl_desc = QLabel("DESCRIPCIÓN / NOMBRE DEL PRODUCTO *")
        lbl_desc.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: bold; letter-spacing: 0.8px; border: none; background: transparent;")
        lay_id.addWidget(lbl_desc)

        self.input_desc = QLineEdit()
        self.input_desc.setFixedHeight(40)
        self.input_desc.setPlaceholderText("Nombre del producto (se autocompleta con el escáner)")
        self.input_desc.setStyleSheet(f"""
            QLineEdit {{
                font-size: 13px;
                padding: 6px 12px;
                background: #101722;
                border: 1.5px solid #2e3c50;
                border-radius: 8px;
                color: #ffffff;
            }}
            QLineEdit:focus {{
                border: 2px solid {PALETTE['accent']};
                background: #131c2a;
            }}
        """)
        self.input_desc.returnPressed.connect(lambda: self.spin_precio_venta.setFocus())
        lay_id.addWidget(self.input_desc)

        # Fila Categoría y Unidad de Medida en 2 columnas
        row_cat_um = QHBoxLayout()
        row_cat_um.setSpacing(12)

        col_cat = QVBoxLayout()
        col_cat.setSpacing(4)
        lbl_c = QLabel("CATEGORÍA *")
        lbl_c.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: bold; letter-spacing: 0.8px; border: none; background: transparent;")
        col_cat.addWidget(lbl_c)

        self.combo_cat = QComboBox()
        self.combo_cat.setFixedHeight(40)
        self.combo_cat.setItemDelegate(QStyledItemDelegate(self.combo_cat))
        self.combo_cat.setMaxVisibleItems(10)
        self.combo_cat.setStyleSheet(f"""
            QComboBox {{
                background: #101722;
                border: 1.5px solid #2e3c50;
                border-radius: 8px;
                padding: 4px 12px;
                color: #ffffff;
                font-size: 13px;
                font-weight: 500;
            }}
            QComboBox:focus {{
                border: 2px solid {PALETTE['accent']};
            }}
        """)

        # Cargar categorías ordenadas y con iconos representativos
        CAT_ICON_MAP = {
            "general": "🏷️", "bebida": "🥤", "refresco": "🥤", "snack": "🍪",
            "dulce": "🍬", "golosina": "🍬", "abarrote": "🌾", "despensa": "🌾",
            "lácteo": "🧀", "lacteo": "🧀", "huevo": "🥚", "panader": "🍞",
            "pan": "🍞", "embutido": "🥩", "carne": "🥩", "limpieza": "🧹",
            "hogar": "🧹", "cuidado": "🧴", "personal": "🧴", "aseo": "🧴",
            "licor": "🍷", "cerveza": "🍺", "fruta": "🍎", "verdura": "🥦",
            "bazar": "📦",
        }
        categorias = self.session.query(Categoria).order_by(Categoria.nombre).all()
        for cat in categorias:
            ico = "🏷️"
            nom_l = cat.nombre.lower()
            for k, sym in CAT_ICON_MAP.items():
                if k in nom_l:
                    ico = sym
                    break
            self.combo_cat.addItem(f"{ico}  {cat.nombre}", cat.id)

        col_cat.addWidget(self.combo_cat)
        row_cat_um.addLayout(col_cat, 7)

        col_um = QVBoxLayout()
        col_um.setSpacing(4)
        lbl_u = QLabel("UNIDAD")
        lbl_u.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: bold; letter-spacing: 0.8px; border: none; background: transparent;")
        col_um.addWidget(lbl_u)

        self.combo_um = QComboBox()
        self.combo_um.setFixedHeight(40)
        self.combo_um.setItemDelegate(QStyledItemDelegate(self.combo_um))
        self.combo_um.setStyleSheet(f"""
            QComboBox {{
                background: #101722;
                border: 1.5px solid #2e3c50;
                border-radius: 8px;
                padding: 4px 12px;
                color: #ffffff;
                font-size: 13px;
                font-weight: bold;
            }}
            QComboBox:focus {{
                border: 2px solid {PALETTE['accent']};
            }}
        """)
        self.combo_um.addItems(["UN", "KG", "LT", "CJ", "PQ", "MT", "GR", "ML"])
        col_um.addWidget(self.combo_um)
        row_cat_um.addLayout(col_um, 3)

        lay_id.addLayout(row_cat_um)
        root.addWidget(card_id)

        # ── Card 2: Precios e Inventario (2 Columnas) ─────────────────
        card_num = QFrame()
        card_num.setStyleSheet("""
            QFrame {
                background: #16202e;
                border: 1px solid #283548;
                border-radius: 12px;
            }
        """)
        lay_num = QVBoxLayout(card_num)
        lay_num.setContentsMargins(16, 14, 16, 14)
        lay_num.setSpacing(10)

        # Fila Precios
        row_precios = QHBoxLayout()
        row_precios.setSpacing(12)

        col_compra = QVBoxLayout()
        col_compra.setSpacing(4)
        lbl_pc = QLabel(f"PRECIO DE COMPRA ({CURRENCY})")
        lbl_pc.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: bold; letter-spacing: 0.8px; border: none; background: transparent;")
        col_compra.addWidget(lbl_pc)

        self.spin_precio_compra = QDoubleSpinBox()
        self.spin_precio_compra.setFixedHeight(40)
        self.spin_precio_compra.setMaximum(999999.99)
        self.spin_precio_compra.setDecimals(2)
        self.spin_precio_compra.setSuffix(f" {CURRENCY}")
        self.spin_precio_compra.setStyleSheet(f"""
            QDoubleSpinBox {{
                font-size: 14px;
                font-weight: bold;
                padding: 4px 10px;
                background: #101722;
                border: 1.5px solid #2e3c50;
                border-radius: 8px;
                color: #ffffff;
            }}
            QDoubleSpinBox:focus {{
                border: 2px solid {PALETTE['accent']};
            }}
        """)
        col_compra.addWidget(self.spin_precio_compra)
        row_precios.addLayout(col_compra)

        col_venta = QVBoxLayout()
        col_venta.setSpacing(4)
        lbl_pv = QLabel(f"PRECIO DE VENTA ({CURRENCY}) *")
        lbl_pv.setStyleSheet(f"color: {PALETTE['accent']}; font-size: 11px; font-weight: bold; letter-spacing: 0.8px; border: none; background: transparent;")
        col_venta.addWidget(lbl_pv)

        self.spin_precio_venta = QDoubleSpinBox()
        self.spin_precio_venta.setFixedHeight(40)
        self.spin_precio_venta.setMaximum(999999.99)
        self.spin_precio_venta.setDecimals(2)
        self.spin_precio_venta.setSuffix(f" {CURRENCY}")
        self.spin_precio_venta.setStyleSheet(f"""
            QDoubleSpinBox {{
                font-size: 14px;
                font-weight: bold;
                padding: 4px 10px;
                background: #101722;
                border: 1.5px solid {PALETTE['accent']};
                border-radius: 8px;
                color: #ffffff;
            }}
            QDoubleSpinBox:focus {{
                border: 2px solid #38bdf8;
                background: #131c2a;
            }}
        """)
        col_venta.addWidget(self.spin_precio_venta)
        row_precios.addLayout(col_venta)

        lay_num.addLayout(row_precios)

        # Indicador de rentabilidad en tiempo real
        self.lbl_margen = QLabel(f"📈 Ganancia estimada: {CURRENCY} 0.00 (0%)")
        self.lbl_margen.setStyleSheet("color: #10b981; font-size: 11px; font-weight: bold; border: none; background: transparent;")
        lay_num.addWidget(self.lbl_margen)

        self.spin_precio_compra.valueChanged.connect(self._actualizar_margen)
        self.spin_precio_venta.valueChanged.connect(self._actualizar_margen)

        # Fila Stocks
        row_stocks = QHBoxLayout()
        row_stocks.setSpacing(12)

        col_st = QVBoxLayout()
        col_st.setSpacing(4)
        lbl_st = QLabel("STOCK INICIAL")
        lbl_st.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: bold; letter-spacing: 0.8px; border: none; background: transparent;")
        col_st.addWidget(lbl_st)
        self.lbl_stock = lbl_st

        self.input_stock = QLineEdit("1")
        self.input_stock.setFixedHeight(40)
        self.input_stock.setPlaceholderText("Ej. 10 o 1.5")
        self.input_stock.setStyleSheet(f"""
            QLineEdit {{
                font-size: 13px;
                font-weight: bold;
                padding: 6px 12px;
                background: #101722;
                border: 1.5px solid #2e3c50;
                border-radius: 8px;
                color: #ffffff;
            }}
            QLineEdit:focus {{
                border: 2px solid {PALETTE['accent']};
            }}
        """)
        self.input_stock.returnPressed.connect(lambda: self.input_stock_min.setFocus())
        col_st.addWidget(self.input_stock)
        row_stocks.addLayout(col_st)

        col_st_min = QVBoxLayout()
        col_st_min.setSpacing(4)
        lbl_stm = QLabel("STOCK MÍNIMO (ALERTA)")
        lbl_stm.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: bold; letter-spacing: 0.8px; border: none; background: transparent;")
        col_st_min.addWidget(lbl_stm)

        self.input_stock_min = QLineEdit("5")
        self.input_stock_min.setFixedHeight(40)
        self.input_stock_min.setPlaceholderText("Ej. 5")
        self.input_stock_min.setStyleSheet(f"""
            QLineEdit {{
                font-size: 13px;
                font-weight: bold;
                padding: 6px 12px;
                background: #101722;
                border: 1.5px solid #2e3c50;
                border-radius: 8px;
                color: #ffffff;
            }}
            QLineEdit:focus {{
                border: 2px solid {PALETTE['accent']};
            }}
        """)
        self.input_stock_min.returnPressed.connect(self._guardar)
        col_st_min.addWidget(self.input_stock_min)
        row_stocks.addLayout(col_st_min)

        lay_num.addLayout(row_stocks)

        # Checkbox Activo
        self.chk_activo = QCheckBox("✓  Producto activo para venta inmediata en caja")
        self.chk_activo.setChecked(True)
        self.chk_activo.setStyleSheet("""
            QCheckBox {
                color: #f1f5f9;
                font-size: 12px;
                font-weight: 500;
                spacing: 8px;
                border: none;
                background: transparent;
            }
            QCheckBox::indicator {
                width: 18px;
                height: 18px;
                border-radius: 5px;
                border: 1.5px solid #475569;
                background: #101722;
            }
            QCheckBox::indicator:checked {
                background: #0ea5e9;
                border-color: #38bdf8;
            }
        """)
        lay_num.addWidget(self.chk_activo)

        root.addWidget(card_num)

        # ── Card 3: Presentaciones de compra ──────────────────────────
        card_pres = QFrame()
        card_pres.setStyleSheet("""
            QFrame {
                background: #16202e;
                border: 1px solid #283548;
                border-radius: 12px;
            }
        """)
        lay_pres = QVBoxLayout(card_pres)
        lay_pres.setContentsMargins(16, 12, 16, 12)
        lay_pres.setSpacing(8)

        lbl_pres = QLabel("PRESENTACIONES DE COMPRA")
        lbl_pres.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: bold; letter-spacing: 0.8px; border: none; background: transparent;")
        lay_pres.addWidget(lbl_pres)

        lbl_pres_nota = QLabel(
            "El stock y las ventas se manejan en unidades. Las presentaciones "
            "(caja, six pack, etc.) solo se usan al registrar compras."
        )
        lbl_pres_nota.setWordWrap(True)
        lbl_pres_nota.setStyleSheet("color: #94a3b8; font-size: 11px; border: none; background: transparent;")
        lay_pres.addWidget(lbl_pres_nota)

        self.tabla_presentaciones = QTableWidget(0, 3)
        self.tabla_presentaciones.setHorizontalHeaderLabels([
            "Presentación", "Unidades por empaque", ""
        ])
        self.tabla_presentaciones.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.tabla_presentaciones.setColumnWidth(1, 150)
        self.tabla_presentaciones.setColumnWidth(2, 96)
        self.tabla_presentaciones.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tabla_presentaciones.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tabla_presentaciones.verticalHeader().setVisible(False)
        self.tabla_presentaciones.verticalHeader().setDefaultSectionSize(40)
        self.tabla_presentaciones.verticalHeader().setMinimumSectionSize(40)
        self.tabla_presentaciones.setMaximumHeight(156)
        self.tabla_presentaciones.setStyleSheet("""
            QTableWidget {
                background: #101722;
                color: #f1f5f9;
                border: 1px solid #2e3c50;
                border-radius: 6px;
                gridline-color: #1e293b;
            }
            QTableWidget::item {
                padding: 0px 6px;
            }
            QHeaderView::section {
                background: #1e293b;
                color: #94a3b8;
                font-size: 11px;
                font-weight: bold;
                border: none;
                padding: 4px;
            }
        """)
        lay_pres.addWidget(self.tabla_presentaciones)

        row_pres = QHBoxLayout()
        row_pres.setSpacing(8)
        self.input_pres_nombre = QLineEdit()
        self.input_pres_nombre.setFixedHeight(34)
        self.input_pres_nombre.setPlaceholderText("Ej. Caja, Six pack...")
        self.input_pres_nombre.setStyleSheet("""
            QLineEdit {
                font-size: 12px;
                padding: 4px 10px;
                background: #101722;
                border: 1.5px solid #2e3c50;
                border-radius: 6px;
                color: #ffffff;
            }
            QLineEdit:focus { border: 2px solid #0ea5e9; }
        """)
        self.input_pres_nombre.returnPressed.connect(self._agregar_presentacion)
        row_pres.addWidget(self.input_pres_nombre, 1)

        self.spin_pres_unidades = QSpinBox()
        self.spin_pres_unidades.setFixedHeight(34)
        self.spin_pres_unidades.setFixedWidth(110)
        self.spin_pres_unidades.setMinimum(1)
        self.spin_pres_unidades.setMaximum(100000)
        self.spin_pres_unidades.setValue(6)
        self.spin_pres_unidades.setPrefix("x ")
        self.spin_pres_unidades.setToolTip("Unidades contenidas en una presentación")
        row_pres.addWidget(self.spin_pres_unidades)

        self.btn_agregar_presentacion = QPushButton("+ Agregar")
        self.btn_agregar_presentacion.setFixedHeight(34)
        self.btn_agregar_presentacion.setAutoDefault(False)
        self.btn_agregar_presentacion.setCursor(Qt.PointingHandCursor)
        self.btn_agregar_presentacion.setStyleSheet("""
            QPushButton {
                background: #0284c7;
                color: #ffffff;
                border: none;
                border-radius: 6px;
                padding: 0 12px;
                font-size: 12px;
                font-weight: bold;
            }
            QPushButton:hover { background: #0ea5e9; }
        """)
        self.btn_agregar_presentacion.clicked.connect(self._agregar_presentacion)
        row_pres.addWidget(self.btn_agregar_presentacion)
        lay_pres.addLayout(row_pres)

        root.addWidget(card_pres)

        # ── Botones de Acción (Footer) ─────────────────────────────────
        btn_row = QHBoxLayout()
        btn_row.setSpacing(12)
        btn_row.addStretch()

        btn_cancel = QPushButton("Cancelar")
        btn_cancel.setToolTip("Cancelar (Esc)")
        btn_cancel.setFixedHeight(44)
        btn_cancel.setAutoDefault(False)
        btn_cancel.setCursor(Qt.PointingHandCursor)
        btn_cancel.setStyleSheet("""
            QPushButton {
                background: #1e293b;
                color: #cbd5e1;
                border: 1px solid #334155;
                border-radius: 10px;
                font-size: 13px;
                font-weight: 600;
                padding: 0 18px;
            }
            QPushButton:hover {
                background: #334155;
                color: #ffffff;
            }
        """)
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_cancel)

        self.btn_save = QPushButton("Guardar")
        self.btn_save.setToolTip("Guardar producto")
        self.btn_save.setFixedHeight(44)
        self.btn_save.setAutoDefault(False)
        self.btn_save.setCursor(Qt.PointingHandCursor)
        self.btn_save.setStyleSheet(f"""
            QPushButton {{
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 #0284c7, stop:1 #0369a1);
                color: #ffffff;
                border: 1px solid #38bdf8;
                border-radius: 10px;
                font-size: 14px;
                font-weight: bold;
                letter-spacing: 0.5px;
                padding: 0 24px;
            }}
            QPushButton:hover {{
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 #0ea5e9, stop:1 #0284c7);
                border-color: #7dd3fc;
            }}
            QPushButton:pressed {{
                background: #0369a1;
            }}
        """)
        self.btn_save.clicked.connect(self._guardar)
        btn_row.addWidget(self.btn_save)
        self._btn_row, self._btn_cancel = btn_row, btn_cancel

        root.addLayout(btn_row)

        self.btn_reconocer.setAutoDefault(False)

        # Atajos de teclado para guardar rápidamente sin necesidad de mouse
        QShortcut(QKeySequence(Qt.Key_Return), self.spin_precio_venta, lambda: self.input_stock.setFocus())
        QShortcut(QKeySequence(Qt.Key_Enter), self.spin_precio_venta, lambda: self.input_stock.setFocus())
        QShortcut(QKeySequence(Qt.Key_Return), self.input_stock, lambda: self.input_stock_min.setFocus())
        QShortcut(QKeySequence(Qt.Key_Enter), self.input_stock, lambda: self.input_stock_min.setFocus())
        QShortcut(QKeySequence(Qt.Key_Return), self.input_stock_min, self._guardar)
        QShortcut(QKeySequence(Qt.Key_Enter), self.input_stock_min, self._guardar)
        QShortcut(QKeySequence("Ctrl+Return"), self, self._guardar)
        QShortcut(QKeySequence("Ctrl+Enter"), self, self._guardar)

    def _actualizar_margen(self):
        compra = Decimal(str(self.spin_precio_compra.value()))
        venta = Decimal(str(self.spin_precio_venta.value()))
        ganancia = venta - compra
        if venta > 0:
            porcentaje = (ganancia / venta) * Decimal("100")
            signo = "+" if ganancia >= 0 else ""
            color = "#10b981" if ganancia >= 0 else "#f43f5e"
            self.lbl_margen.setText(f"📈 Ganancia estimada: {signo}{CURRENCY} {ganancia:.2f} ({signo}{porcentaje:.1f}%)")
            self.lbl_margen.setStyleSheet(f"color: {color}; font-size: 11px; font-weight: bold; border: none; background: transparent;")
        else:
            self.lbl_margen.setText(f"📈 Ganancia estimada: {CURRENCY} 0.00 (0%)")
            self.lbl_margen.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: bold; border: none; background: transparent;")

    def _on_codigo_enter(self):
        codigo = normalizar_codigo_barras(self.input_codigo.text())
        if not codigo:
            self.lbl_scanner_status.setText("⚠ Ingrese o escanee un código de barras.")
            self.lbl_scanner_status.setStyleSheet("color: #f59e0b; font-size: 11px;")
            return

        self.input_codigo.setText(codigo)
        self._procesar_codigo_escaneado()

    def _procesar_codigo_escaneado(self):
        codigo = normalizar_codigo_barras(self.input_codigo.text())
        if not codigo:
            return

        try:
            QApplication.beep()
        except Exception:
            logger.debug("No se pudo emitir el aviso sonoro del lector de códigos.", exc_info=True)

        # 1. Verificar si ya existe en la base de datos local
        existente = self.session.query(Producto).filter_by(codigo_barras=codigo).first()
        if existente and (not self.producto or existente.id != self.producto.id):
            self.lbl_scanner_status.setText(
                f"⚠ Ya existe en el sistema: '{existente.descripcion}' ({CURRENCY} {existente.precio_venta_bs:.2f})"
            )
            self.lbl_scanner_status.setStyleSheet("color: #f59e0b; font-size: 11px; font-weight: bold;")
            resp = QMessageBox.question(
                self,
                "Producto ya registrado",
                f"El código '{codigo}' ya está asignado al producto:\n\n"
                f"• {existente.descripcion}\n"
                f"• Precio: {CURRENCY} {existente.precio_venta_bs:.2f}\n"
                f"• Stock: {existente.stock_actual}\n\n"
                "¿Desea cargar sus datos para editarlo?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if resp == QMessageBox.Yes:
                self.producto = existente
                self.setWindowTitle("✏ Editar Producto")
                self._cargar_datos()
                self.input_desc.setFocus()
            return

        # 2. Consultar datos en internet si no tiene descripción aún
        self.lbl_scanner_status.setText(f"✓ Código '{codigo}' capturado. Reconociendo producto...")
        self.lbl_scanner_status.setStyleSheet("color: #38bdf8; font-size: 11px; font-weight: bold;")

        # Si el usuario ya escribió una descripción, no sobrescribirla
        if self.input_desc.text().strip():
            self.spin_precio_venta.setFocus()
            self.spin_precio_venta.selectAll()
            return

        # Iniciar worker en segundo plano para no congelar la UI
        if self._worker_reconocimiento and self._worker_reconocimiento.isRunning():
            self._worker_reconocimiento.terminate()

        self._worker_reconocimiento = ReconocimientoBarcodeWorker(codigo)
        self._worker_reconocimiento.resultado.connect(self._on_resultado_reconocimiento)
        self._worker_reconocimiento.start()

    def _on_resultado_reconocimiento(self, datos: dict):
        if datos and datos.get("descripcion"):
            desc = datos["descripcion"]
            self.input_desc.setText(desc)

            # Unidad de medida
            um = datos.get("unidad_medida", "UN")
            idx_um = self.combo_um.findText(um)
            if idx_um >= 0:
                self.combo_um.setCurrentIndex(idx_um)

            # Categoría sugerida
            cat_txt = (datos.get("categoria_texto") or "").lower()
            if cat_txt:
                for i in range(self.combo_cat.count()):
                    cat_nom = self.combo_cat.itemText(i).lower()
                    if cat_nom in cat_txt or any(palabra in cat_txt for palabra in cat_nom.split()):
                        self.combo_cat.setCurrentIndex(i)
                        break

            self.lbl_scanner_status.setText(f"✨ ¡Producto reconocido automáticamente!: {desc}")
            self.lbl_scanner_status.setStyleSheet("color: #22c55e; font-size: 11px; font-weight: bold;")

            # Si ya se completó la descripción, enfocar el precio de venta
            self.spin_precio_venta.setFocus()
            self.spin_precio_venta.selectAll()
        else:
            codigo = self.input_codigo.text().strip()
            self.lbl_scanner_status.setText(f"✓ Código '{codigo}' asignado. Ingrese el nombre del producto.")
            self.lbl_scanner_status.setStyleSheet("color: #22c55e; font-size: 11px;")
            self.input_desc.setFocus()
            self.input_desc.selectAll()

    def _cargar_datos(self):
        p = self.producto
        self.input_codigo.setText(p.codigo_barras)
        self.input_desc.setText(p.descripcion)
        idx = self.combo_cat.findData(p.categoria_id)
        if idx >= 0:
            self.combo_cat.setCurrentIndex(idx)
        um_idx = self.combo_um.findText(p.unidad_medida)
        if um_idx >= 0:
            self.combo_um.setCurrentIndex(um_idx)
        self.spin_precio_compra.setValue(float(p.precio_compra_bs))
        self.spin_precio_venta.setValue(float(p.precio_venta_bs))
        self._actualizar_margen()

        st = p.stock_actual
        st_txt = str(int(st)) if st == int(st) else f"{st:.3f}".rstrip('0').rstrip('.')
        self.input_stock.setText(st_txt)
        self.lbl_stock.setText("STOCK ACTUAL (CAMBIO CON MOTIVO)")

        st_min = p.stock_minimo
        st_min_txt = str(int(st_min)) if st_min == int(st_min) else f"{st_min:.3f}".rstrip('0').rstrip('.')
        self.input_stock_min.setText(st_min_txt)

        self.chk_activo.setChecked(p.activo)
        self.lbl_scanner_status.setText(f"✓ Editando producto: {p.descripcion}")
        self.lbl_scanner_status.setStyleSheet("color: #38bdf8; font-size: 11px;")
        self._cargar_presentaciones()

    # ── Presentaciones de compra ─────────────────────────────────────────
    def _cargar_presentaciones(self):
        """Carga las presentaciones guardadas; 'Unidad' siempre está presente."""
        self._presentaciones = []
        prod_id = getattr(self.producto, "id", None)
        if prod_id is not None:
            filas = (
                self.session.query(Presentacion)
                .filter_by(producto_id=prod_id)
                .order_by(Presentacion.id)
                .all()
            )
            for pres in filas:
                self._presentaciones.append({
                    "id": pres.id,
                    "nombre": pres.nombre,
                    "unidades": int(pres.unidades_por_presentacion or 1),
                })
        if not any(
            str(d.get("nombre", "")).strip().casefold() == UNIDAD.casefold()
            for d in self._presentaciones
        ):
            self._presentaciones.insert(0, {
                "id": None, "nombre": UNIDAD, "unidades": 1
            })
        self._refrescar_tabla_presentaciones()

    def _refrescar_tabla_presentaciones(self):
        if not hasattr(self, "tabla_presentaciones"):
            return
        self.tabla_presentaciones.setRowCount(len(self._presentaciones))
        for i, datos in enumerate(self._presentaciones):
            es_unidad = (
                str(datos.get("nombre", "")).strip().casefold() == UNIDAD.casefold()
            )
            self.tabla_presentaciones.setRowHeight(i, 40)
            self.tabla_presentaciones.removeCellWidget(i, 2)
            it_nom = QTableWidgetItem(str(datos.get("nombre", "")))
            self.tabla_presentaciones.setItem(i, 0, it_nom)
            it_uni = QTableWidgetItem(str(int(datos.get("unidades", 1))))
            it_uni.setTextAlignment(Qt.AlignCenter)
            self.tabla_presentaciones.setItem(i, 1, it_uni)
            if es_unidad:
                it_fija = QTableWidgetItem("Fija")
                it_fija.setTextAlignment(Qt.AlignCenter)
                it_fija.setForeground(Qt.gray)
                self.tabla_presentaciones.setItem(i, 2, it_fija)
            else:
                contenedor = QWidget()
                lay_btn = QHBoxLayout(contenedor)
                lay_btn.setContentsMargins(4, 4, 4, 4)
                lay_btn.setSpacing(0)
                btn = QPushButton("Quitar")
                btn.setAutoDefault(False)
                btn.setCursor(Qt.PointingHandCursor)
                btn.setFixedHeight(28)
                btn.setMinimumWidth(60)
                btn.setStyleSheet("""
                    QPushButton {
                        background: #7f1d1d;
                        color: #fee2e2;
                        border: 1px solid #b91c1c;
                        border-radius: 5px;
                        font-size: 11px;
                        font-weight: bold;
                        padding: 2px 10px;
                        min-height: 0px;
                    }
                    QPushButton:hover {
                        background: #991b1b;
                        border-color: #f87171;
                        color: #ffffff;
                    }
                    QPushButton:pressed { background: #450a0a; }
                """)
                btn.clicked.connect(lambda _, fila=i: self._quitar_presentacion(fila))
                lay_btn.addStretch()
                lay_btn.addWidget(btn)
                lay_btn.addStretch()
                self.tabla_presentaciones.setCellWidget(i, 2, contenedor)

    def _agregar_presentacion(self):
        nombre = self.input_pres_nombre.text().strip()
        if not nombre:
            QMessageBox.warning(self, "Presentación", "Ingrese el nombre de la presentación.")
            self.input_pres_nombre.setFocus()
            return
        if nombre.casefold() == UNIDAD.casefold():
            QMessageBox.warning(
                self, "Presentación",
                f"'{UNIDAD}' ya existe y no se puede agregar ni modificar.",
            )
            return
        if len(nombre) > 60:
            QMessageBox.warning(
                self, "Presentación",
                "El nombre de la presentación admite como máximo 60 caracteres.",
            )
            return
        for datos in self._presentaciones:
            if str(datos.get("nombre", "")).strip().casefold() == nombre.casefold():
                QMessageBox.warning(
                    self, "Presentación",
                    f"Ya existe una presentación llamada '{nombre}' para este producto.",
                )
                return
        unidades = int(self.spin_pres_unidades.value())
        if unidades <= 0:
            QMessageBox.warning(
                self, "Presentación",
                "Las unidades por empaque deben ser un número entero mayor a 0.",
            )
            return
        self._presentaciones.append({
            "id": None, "nombre": nombre, "unidades": unidades
        })
        self._refrescar_tabla_presentaciones()
        self.input_pres_nombre.clear()
        self.spin_pres_unidades.setValue(6)
        self.input_pres_nombre.setFocus()

    def _quitar_presentacion(self, indice: int):
        if not (0 <= indice < len(self._presentaciones)):
            return
        datos = self._presentaciones[indice]
        if str(datos.get("nombre", "")).strip().casefold() == UNIDAD.casefold():
            return
        del self._presentaciones[indice]
        self._refrescar_tabla_presentaciones()

    def _guardar_presentaciones(self):
        """Sincroniza las presentaciones del producto en la sesión activa."""
        prod_id = getattr(self.producto, "id", None)
        if prod_id is None:
            raise ValueError("El producto debe guardarse antes de sus presentaciones.")
        existentes = (
            self.session.query(Presentacion)
            .filter_by(producto_id=prod_id)
            .order_by(Presentacion.id)
            .all()
        )
        por_id = {p.id: p for p in existentes}
        deseadas = list(self._presentaciones)
        if not any(
            str(d.get("nombre", "")).strip().casefold() == UNIDAD.casefold()
            for d in deseadas
        ):
            deseadas.insert(0, {"id": None, "nombre": UNIDAD, "unidades": 1})

        conservar: set[int] = set()
        nombres_vistos: set[str] = set()
        for datos in deseadas:
            nombre = str(datos.get("nombre", "")).strip()
            if not nombre or nombre.casefold() in nombres_vistos:
                continue
            nombres_vistos.add(nombre.casefold())
            es_unidad = nombre.casefold() == UNIDAD.casefold()
            unidades = 1 if es_unidad else int(datos.get("unidades", 1))
            if not es_unidad and unidades <= 0:
                raise ValueError(
                    f"Las unidades por empaque de '{nombre}' deben ser mayores a 0."
                )
            obj = por_id.get(datos.get("id"))
            if obj is None:
                obj = next(
                    (p for p in existentes
                     if p.nombre.strip().casefold() == nombre.casefold()),
                    None,
                )
            if obj is not None:
                if str(obj.nombre).strip().casefold() != UNIDAD.casefold() or es_unidad:
                    obj.nombre = UNIDAD if es_unidad else nombre
                    obj.unidades_por_presentacion = unidades
                conservar.add(obj.id)
            else:
                nuevo = Presentacion(
                    producto_id=prod_id,
                    nombre=UNIDAD if es_unidad else nombre,
                    unidades_por_presentacion=unidades,
                )
                self.session.add(nuevo)
                self.session.flush()
                conservar.add(nuevo.id)
                por_id[nuevo.id] = nuevo

        for obj in existentes:
            if obj.id in conservar:
                continue
            if obj.es_unidad or str(obj.nombre).strip().casefold() == UNIDAD.casefold():
                continue
            if getattr(obj, "detalles_compra", None):
                raise ValueError(
                    f"No se puede eliminar la presentación '{obj.nombre}' porque "
                    "tiene compras registradas."
                )
            self.session.delete(obj)

    @staticmethod
    def _parse_cantidad(texto: str, etiqueta: str, permitir_vacio: bool = True) -> Decimal:
        """Convierte el texto a Decimal no negativo con máximo 3 decimales.

        Un valor vacío equivale a 0 (si se permite); un texto no numérico,
        negativo o con más de 3 decimales produce ValueError en lugar de
        guardarse silenciosamente como 0.
        """
        limpio = (texto or "").strip().replace(",", ".")
        if not limpio:
            if permitir_vacio:
                return Decimal("0")
            raise ValueError(f"{etiqueta} es obligatorio.")
        try:
            valor = Decimal(limpio)
        except Exception:
            raise ValueError(f"{etiqueta} debe ser un número válido (ej. 10 o 1.5).")
        if not valor.is_finite():
            raise ValueError(f"{etiqueta} debe ser un número válido (ej. 10 o 1.5).")
        if valor < 0:
            raise ValueError(f"{etiqueta} no puede ser negativo.")
        if valor != valor.quantize(Decimal("0.001")):
            raise ValueError(f"{etiqueta} admite como máximo 3 decimales.")
        return valor

    def _guardar(self):
        codigo = normalizar_codigo_barras(self.input_codigo.text())
        desc   = self.input_desc.text().strip()

        if not codigo or not desc:
            QMessageBox.warning(self, "Error", "Código y descripción son obligatorios.")
            return

        if self.spin_precio_venta.value() <= 0:
            QMessageBox.warning(self, "Error", "El precio de venta debe ser mayor a 0.")
            return

        # Verificar duplicado
        existente = self.session.query(Producto).filter_by(codigo_barras=codigo).first()
        if existente and (not self.producto or existente.id != self.producto.id):
            QMessageBox.warning(self, "Error", f"Ya existe un producto con código '{codigo}'.")
            return

        # Validar cantidades: un número mal escrito da error, no se convierte en 0.
        try:
            val_st = self._parse_cantidad(self.input_stock.text(), "El stock")
            val_min = self._parse_cantidad(self.input_stock_min.text(), "El stock mínimo")
        except ValueError as e:
            QMessageBox.warning(self, "Error", str(e))
            return

        unidad = (self.combo_um.currentText() or "").strip().upper() or "UN"
        if unidad not in UNIDADES_CON_FRACCION:
            for etiqueta, valor in (
                ("El stock", val_st),
                ("El stock mínimo", val_min),
            ):
                if valor != valor.quantize(Decimal("1")):
                    QMessageBox.warning(
                        self,
                        "Error",
                        f"{etiqueta} de un producto ({unidad}) no admite "
                        "fracciones (solo enteros).",
                    )
                    return

        es_nuevo = self.producto is None
        stock_anterior = Decimal("0") if es_nuevo else Decimal(str(self.producto.stock_actual))

        # Si se edita un producto existente y cambia el stock, pedir motivo y
        # registrar un ajuste de inventario en lugar de sobrescribir el stock.
        if not es_nuevo and val_st != stock_anterior:
            motivo, ok = QInputDialog.getText(
                self,
                "Motivo del ajuste de stock",
                f"El stock de '{self.producto.descripcion}' cambia de "
                f"{stock_anterior} a {val_st}.\n\n"
                "Indique el motivo del ajuste (se registrará en el historial):",
            )
            if not ok:
                return
            motivo = (motivo or "").strip()
            if not motivo:
                QMessageBox.warning(
                    self, "Motivo requerido",
                    "Debe indicar el motivo para cambiar el stock del producto.",
                )
                return
            if self.usuario is None or getattr(self.usuario, "id", None) is None:
                QMessageBox.warning(
                    self, "Usuario requerido",
                    "Se requiere un usuario autenticado para registrar el ajuste de stock.",
                )
                return
        else:
            motivo = None

        activo_nuevo = self.chk_activo.isChecked()

        if es_nuevo:
            self.producto = Producto(codigo_barras=codigo)
            self.session.add(self.producto)

        self.producto.codigo_barras = codigo
        self.producto.descripcion   = desc
        self.producto.categoria_id  = self.combo_cat.currentData()
        self.producto.unidad_medida = self.combo_um.currentText()
        self.producto.precio_compra_bs = Decimal(str(self.spin_precio_compra.value()))
        self.producto.precio_venta_bs  = Decimal(str(self.spin_precio_venta.value()))
        self.producto.stock_minimo  = val_min

        try:
            if es_nuevo:
                # El stock inicial de un producto nuevo se carga una sola vez; los
                # cambios posteriores obligan a un ajuste con motivo.
                self.producto.stock_actual = val_st
            else:
                self.session.flush()
                diferencia = val_st - stock_anterior
                if diferencia != 0:
                    usuario = self.usuario
                    if hasattr(self.session, "get"):
                        usuario_sesion = self.session.get(type(usuario), usuario.id)
                        if usuario_sesion is not None:
                            usuario = usuario_sesion
                    tipo = (
                        AjusteInventario.TIPO_ENTRADA
                        if diferencia > 0 else AjusteInventario.TIPO_SALIDA
                    )
                    ajustar_stock(
                        self.session,
                        usuario,
                        self.producto,
                        abs(diferencia),
                        tipo,
                        motivo,
                    )

            self.producto.activo = activo_nuevo
            self.session.flush()
            self._guardar_presentaciones()
            self.session.commit()
            self.accept()
        except ValueError as e:
            self.session.rollback()
            QMessageBox.warning(self, "Validación", str(e))
        except Exception as e:
            self.session.rollback()
            QMessageBox.critical(self, "Error", f"No se pudo guardar: {e}")

    def closeEvent(self, event):
        if self._worker_reconocimiento and self._worker_reconocimiento.isRunning():
            self._worker_reconocimiento.terminate()
            self._worker_reconocimiento.wait(200)
        super().closeEvent(event)

    def reject(self):
        if self._worker_reconocimiento and self._worker_reconocimiento.isRunning():
            self._worker_reconocimiento.terminate()
            self._worker_reconocimiento.wait(200)
        super().reject()


class ProductosWidget(QWidget):
    """Panel de gestión de catálogo de productos."""

    datos_actualizados = pyqtSignal(str)

    def __init__(self, usuario=None, parent=None):
        super().__init__(parent)
        self.usuario = usuario
        self.session = SessionLocal()
        self._pagina_actual = 1
        self._total_registros = 0
        self._build_ui()
        self._cargar_productos()
        normalizar_botones(self)
        igualar_fila(self._acciones_productos, self._btn_editar, self._btn_toggle,
                     tipo="standard", max_ancho=180)

    def actualizar(self):
        """Recarga el catálogo conservando el filtro de búsqueda actual."""
        try:
            self.session.expire_all()
        except Exception:
            logger.exception("No se pudo refrescar la sesión de productos.")
            mostrar_aviso_secundario(
                self, "No se pudo refrescar la sesión de productos; el detalle quedó en el registro."
            )
        self._cargar_productos(self.input_buscar.text())

    def _build_ui(self):
        self._timer_busqueda = QTimer(self)
        self._timer_busqueda.setSingleShot(True)
        self._timer_busqueda.setInterval(300)
        self._timer_busqueda.timeout.connect(self._buscar_ahora)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(12)

        es_admin = (self.usuario is None or self.usuario.es_admin())

        # Encabezado
        hdr = QHBoxLayout()
        lbl_titulo_txt = "Catálogo de Productos" if es_admin else "Consulta de Precios y Stock"
        lbl = QLabel(lbl_titulo_txt)
        lbl.setObjectName("subtitle")
        hdr.addWidget(lbl)
        hdr.addStretch()

        self.input_buscar = QLineEdit()
        self.input_buscar.setPlaceholderText("🔍 Buscar por código o descripción...")
        self.input_buscar.setFixedWidth(280)
        self.input_buscar.textChanged.connect(self._on_texto_busqueda)
        self.input_buscar.returnPressed.connect(self._on_enter_buscar)
        hdr.addWidget(self.input_buscar)

        btn_nuevo = QPushButton("+ Nuevo Producto")
        btn_nuevo.setObjectName("btn_primary")
        btn_nuevo.clicked.connect(self._nuevo_producto)
        hdr.addWidget(btn_nuevo)

        if not es_admin:
            btn_nuevo.hide()

        lay.addLayout(hdr)

        # Tabla
        self.tabla = QTableWidget(0, 9)
        self.tabla.setHorizontalHeaderLabels([
            "Código", "Descripción", "Categoría", "UM",
            f"P. Compra {CURRENCY}", f"P. Venta {CURRENCY}",
            "Stock", "Stock Mín.", "Estado"
        ])
        self.tabla.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.tabla.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tabla.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tabla.setAlternatingRowColors(True)
        if es_admin:
            self.tabla.doubleClicked.connect(self._editar_producto)
        self.tabla.verticalHeader().setVisible(False)

        # Si es cajero, ocultar columna 4 (P. Compra) para proteger costos
        if not es_admin:
            self.tabla.setColumnHidden(4, True)

        lay.addWidget(self.tabla, 1)

        # Botones inferiores
        btn_row = QHBoxLayout()
        btn_editar = QPushButton("✏ Editar")
        btn_editar.clicked.connect(self._editar_producto)
        btn_row.addWidget(btn_editar)

        btn_toggle = QPushButton("Estado")
        btn_toggle.setToolTip("Activar o desactivar el producto seleccionado")
        btn_toggle.setObjectName("btn_warning")
        btn_toggle.clicked.connect(self._toggle_activo)
        btn_row.addWidget(btn_toggle)
        self._acciones_productos = btn_row
        self._btn_editar = btn_editar
        self._btn_toggle = btn_toggle

        if not es_admin:
            btn_editar.hide()
            btn_toggle.hide()

        btn_row.addStretch()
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
        btn_row.addWidget(self.btn_anterior)

        self.btn_siguiente = QPushButton("Siguiente ▶")
        self.btn_siguiente.setFixedHeight(34)
        self.btn_siguiente.setCursor(Qt.PointingHandCursor)
        self.btn_siguiente.setStyleSheet(estilo_pag)
        self.btn_siguiente.clicked.connect(lambda: self._cambiar_pagina(1))
        btn_row.addWidget(self.btn_siguiente)

        self.lbl_total_prods = QLabel("")
        self.lbl_total_prods.setStyleSheet(f"color: {PALETTE['text_muted']};")
        btn_row.addWidget(self.lbl_total_prods)

        lay.addLayout(btn_row)

    def _query_productos_filtrados(self, filtro: str = "", columnas=None):
        """Consulta base con el filtro de búsqueda (sin paginar)."""
        if columnas is None:
            query = self.session.query(Producto)
        else:
            query = self.session.query(*columnas)
        filtro_txt = (filtro or "").strip()
        if filtro_txt:
            like = f"%{filtro_txt}%"
            query = query.filter(or_(
                Producto.descripcion.ilike(like),
                Producto.codigo_barras.ilike(like),
            ))
        return query

    def _on_texto_busqueda(self, _texto: str):
        self._timer_busqueda.start()

    def _buscar_ahora(self):
        self._pagina_actual = 1
        self._cargar_productos(self.input_buscar.text())

    def _filtrar(self, texto: str):
        self._timer_busqueda.stop()
        self._pagina_actual = 1
        self._cargar_productos(texto)

    def _cambiar_pagina(self, delta: int):
        total_paginas = max(1, (self._total_registros + PAGE_SIZE - 1) // PAGE_SIZE)
        destino = self._pagina_actual + delta
        if 1 <= destino <= total_paginas:
            self._pagina_actual = destino
            self._cargar_productos(self.input_buscar.text())

    def _cargar_productos(self, filtro: str = ""):
        base = self._query_productos_filtrados(filtro, [Producto.id]).subquery()
        total = int(self.session.query(func.count(base.c.id)).scalar() or 0)
        self._total_registros = total
        total_paginas = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        if self._pagina_actual > total_paginas:
            self._pagina_actual = total_paginas
        offset = (self._pagina_actual - 1) * PAGE_SIZE

        productos = (
            self._query_productos_filtrados(filtro)
            .options(joinedload(Producto.categoria))
            .order_by(Producto.id)
            .limit(PAGE_SIZE)
            .offset(offset)
            .all()
        )

        self.tabla.setRowCount(len(productos))
        for i, p in enumerate(productos):
            st_txt = str(int(p.stock_actual)) if p.stock_actual == int(p.stock_actual) else f"{p.stock_actual:.3f}".rstrip('0').rstrip('.')
            min_txt = str(int(p.stock_minimo)) if p.stock_minimo == int(p.stock_minimo) else f"{p.stock_minimo:.3f}".rstrip('0').rstrip('.')
            items = [
                p.codigo_barras,
                p.descripcion,
                p.categoria.nombre if p.categoria else "",
                p.unidad_medida,
                f"{p.precio_compra_bs:.2f}",
                f"{p.precio_venta_bs:.2f}",
                st_txt,
                min_txt,
                "✓ Activo" if p.activo else "✗ Inactivo",
            ]
            for j, val in enumerate(items):
                cell = QTableWidgetItem(val)
                if j == 6 and p.stock_bajo:  # stock bajo → naranja
                    cell.setForeground(Qt.yellow)
                self.tabla.setItem(i, j, cell)
            self.tabla.item(i, 0).setData(Qt.UserRole, p.id)

        if total == 0:
            texto_conteo = "0 de 0 | Pág. 1/1"
        else:
            texto_conteo = (
                f"{offset + 1}-{offset + len(productos)} de {total} "
                f"| Pág. {self._pagina_actual}/{total_paginas}"
            )
        self.lbl_total_prods.setText(texto_conteo)
        self.btn_anterior.setEnabled(self._pagina_actual > 1)
        self.btn_siguiente.setEnabled(self._pagina_actual < total_paginas)

    def _on_enter_buscar(self):
        txt = normalizar_codigo_barras(self.input_buscar.text())
        if not txt:
            return
        self._timer_busqueda.stop()
        self._pagina_actual = 1
        self._cargar_productos(self.input_buscar.text())

        # Si coincide con algún código en la tabla, seleccionarlo
        for row in range(self.tabla.rowCount()):
            cod_item = self.tabla.item(row, 0)
            if cod_item and cod_item.text().strip().lower() == txt.lower():
                self.tabla.selectRow(row)
                self.tabla.scrollToItem(cod_item)
                return

        # Si no existe en el catálogo y es admin, ofrecer registrarlo
        es_admin = (self.usuario is None or self.usuario.es_admin())
        if self.tabla.rowCount() == 0 and es_admin and len(txt) >= 4:
            resp = QMessageBox.question(
                self,
                "Producto no registrado",
                f"El código '{txt}' no está registrado en el catálogo.\n\n"
                f"¿Desea registrar este nuevo producto con la máquina ahora?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if resp == QMessageBox.Yes:
                dlg = ProductoDialog(self.session, parent=self, codigo_inicial=txt,
                                     usuario=self.usuario)
                if dlg.exec():
                    self.input_buscar.clear()
                    self._cargar_productos()
                    self.datos_actualizados.emit("producto")

    def _nuevo_producto(self):
        dlg = ProductoDialog(self.session, parent=self, usuario=self.usuario)
        if dlg.exec():
            self._cargar_productos(self.input_buscar.text())
            self.datos_actualizados.emit("producto")

    def _editar_producto(self):
        row = self.tabla.currentRow()
        if row < 0:
            return
        prod_id = self.tabla.item(row, 0).data(Qt.UserRole)
        prod = self.session.get(Producto, prod_id)
        if prod:
            dlg = ProductoDialog(self.session, prod, parent=self, usuario=self.usuario)
            if dlg.exec():
                self._cargar_productos(self.input_buscar.text())
                self.datos_actualizados.emit("producto")

    def _toggle_activo(self):
        row = self.tabla.currentRow()
        if row < 0:
            return
        prod_id = self.tabla.item(row, 0).data(Qt.UserRole)
        prod = self.session.get(Producto, prod_id)
        if prod:
            prod.activo = not prod.activo
            self.session.commit()
            self._cargar_productos(self.input_buscar.text())
            self.datos_actualizados.emit("producto")

    def closeEvent(self, event):
        if hasattr(self, "_timer_busqueda"):
            self._timer_busqueda.stop()
        self.session.close()
        super().closeEvent(event)
