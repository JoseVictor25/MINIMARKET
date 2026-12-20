"""
tests/test_pantalla_compra_presentaciones.py – Pantalla de compra por presentación.

Cubre la Fase 3 (corrida 3A), paso 5:
  - Presentación y empaque ocultos si el producto solo tiene "Unidad".
  - Tres modos de ingreso del costo: por presentación, por unidad y total de línea.
  - Vista previa con el costo promedio ponderado nuevo como base única.
  - Margen sobre costo y precio sugerido redondeado hacia arriba a 0.50 Bs.
  - Casilla de actualizar precio desmarcada por defecto.
  - Enter agrega la línea; se fusiona solo con misma presentación y mismo precio.
  - Se recuerda la última presentación usada por producto.
  - Gestión de presentaciones en ProductoDialog y exportación de compras con
    presentación, unidades al stock y costo por unidad.
"""
from __future__ import annotations

import os
from decimal import Decimal
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models  # noqa: F401
from database import Base
from models.categoria import Categoria
from models.compra import Compra, DetalleCompra
from models.presentacion import Presentacion, UNIDAD
from models.producto import Producto
from models.proveedor import Proveedor
from models.usuario import Usuario
from services.compra_service import registrar_compra
from services.export_service import (
    _filas_reporte_compras,
    exportar_compras_excel,
    exportar_compras_pdf,
)


_APP = None


def _app():
    global _APP
    from PyQt5.QtWidgets import QApplication
    if _APP is None:
        _APP = QApplication.instance() or QApplication([])
    return _APP


@pytest.fixture(autouse=True)
def _qt_application():
    return _app()


@pytest.fixture()
def entorno(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'pantalla_compra.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False,
                           expire_on_commit=False)
    session = Session()

    admin = Usuario(
        username="admin", nombre_completo="Admin", rol="admin", activo=True,
    )
    admin.set_password("Clave123")
    categoria = Categoria(nombre="Limpieza", descripcion="")
    proveedor = Proveedor(nit="123456", razon_social="Distribuidora Uno")
    session.add_all([admin, categoria, proveedor])
    session.flush()

    producto = Producto(
        codigo_barras="P001",
        descripcion="Lavandina 1L",
        categoria_id=categoria.id,
        unidad_medida="UN",
        precio_compra_bs=Decimal("15.50"),
        precio_venta_bs=Decimal("25.00"),
        stock_actual=Decimal("6"),
        stock_minimo=Decimal("1"),
        activo=True,
    )
    session.add(producto)
    session.flush()
    caja = Presentacion(
        producto_id=producto.id,
        nombre="Caja",
        unidades_por_presentacion=12,
    )
    session.add(caja)
    session.commit()

    datos = {
        "session": session,
        "admin": admin,
        "categoria": categoria,
        "proveedor": proveedor,
        "producto": producto,
        "caja": caja,
        "Session": Session,
        "engine": engine,
        "tmp_path": tmp_path,
    }
    try:
        yield datos
    finally:
        session.close()
        engine.dispose()


def _seleccionar_producto(dlg, prod_id):
    idx = dlg.combo_prod.findData(prod_id)
    assert idx >= 0
    dlg.combo_prod.setCurrentIndex(idx)
    _app().processEvents()


def _seleccionar_presentacion(dlg, nombre):
    for i in range(dlg.combo_presentacion.count()):
        pres = dlg._presentaciones_actuales[i]
        if str(pres.nombre).casefold() == nombre.casefold():
            dlg.combo_presentacion.setCurrentIndex(i)
            _app().processEvents()
            return
    raise AssertionError(f"No se encontró la presentación {nombre}")


def test_presentacion_oculta_si_solo_unidad_y_empaque_solo_lectura(entorno):
    from PyQt5.QtWidgets import QLineEdit
    from ui.compras_widget import NuevaCompraDialog

    session = entorno["session"]
    admin = entorno["admin"]
    producto = entorno["producto"]

    # Producto que solo tiene "Unidad": no se muestran presentación ni empaque.
    prod_unidad = Producto(
        codigo_barras="P002",
        descripcion="Producto suelto",
        categoria_id=entorno["categoria"].id,
        unidad_medida="UN",
        precio_compra_bs=Decimal("5.00"),
        precio_venta_bs=Decimal("8.00"),
        stock_actual=Decimal("2"),
        stock_minimo=Decimal("1"),
        activo=True,
    )
    session.add(prod_unidad)
    session.commit()

    dlg = NuevaCompraDialog(usuario=admin, session=session)
    dlg.show()
    _app().processEvents()
    _seleccionar_producto(dlg, prod_unidad.id)
    assert dlg.combo_presentacion.isHidden()
    assert dlg.lbl_presentacion.isHidden()
    assert dlg.lbl_empaque.isHidden()

    # Producto con Caja x12: presentación visible y empaque de solo lectura.
    _seleccionar_producto(dlg, producto.id)
    assert not dlg.combo_presentacion.isHidden()
    assert dlg.combo_presentacion.count() == 2
    _seleccionar_presentacion(dlg, "Caja")
    assert not dlg.lbl_empaque.isHidden()
    assert "12" in dlg.lbl_empaque.text()
    assert "solo lectura" in dlg.lbl_empaque.text().lower()
    assert isinstance(dlg.lbl_empaque, QLineEdit) is False
    assert dlg.combo_modo_costo.count() == 3
    assert dlg.chk_actualizar_precio.isChecked() is False
    dlg.close()


def test_tres_modos_de_costo_vista_previa_margen_y_redondeo(entorno):
    from ui.compras_widget import NuevaCompraDialog, calcular_precio_sugerido

    assert calcular_precio_sugerido(Decimal("15.72"), Decimal("20")) == Decimal("19.00")
    assert calcular_precio_sugerido(Decimal("10.01"), Decimal("0")) == Decimal("10.50")
    assert calcular_precio_sugerido(Decimal("10.00"), Decimal("0")) == Decimal("10.00")

    dlg = NuevaCompraDialog(usuario=entorno["admin"], session=entorno["session"])
    dlg.show()
    _app().processEvents()
    _seleccionar_producto(dlg, entorno["producto"].id)
    _seleccionar_presentacion(dlg, "Caja")
    dlg.input_cant.setText("1")

    # 1) Costo por presentación: 190.00 la caja de 12.
    dlg.input_precio.setText("190.00")
    datos = dlg._calcular_linea_actual()
    assert datos["precio_unitario_bs"] == Decimal("190.00")
    assert datos["total_linea_bs"] == Decimal("190.00")
    assert datos["unidades_stock"] == Decimal("12")
    assert datos["costo_por_unidad"] == Decimal("15.83")
    assert dlg._costo_promedio_nuevo_vista == Decimal("15.72")
    assert "15.72" in dlg.lbl_stock_actual.text()
    assert "15.83" in dlg.lbl_vista_previa.text()
    # Ganancia bruta con base en el costo promedio nuevo y stock resultante 18.
    assert "costo promedio nuevo" in dlg.lbl_ganancia_bruta.text().lower()
    assert "167.04" in dlg.lbl_ganancia_bruta.text()

    # 2) Costo por unidad: 15.00 por unidad -> 180.00 la caja.
    dlg.combo_modo_costo.setCurrentText(NuevaCompraDialog.MODO_POR_UNIDAD)
    dlg.input_precio.setText("15.00")
    datos = dlg._calcular_linea_actual()
    assert datos["total_linea_bs"] == Decimal("180.00")
    assert datos["precio_unitario_bs"] == Decimal("180.00")
    assert datos["costo_por_unidad"] == Decimal("15.00")

    # 3) Total de la línea: 200.00 por 12 unidades -> 16.67 por unidad.
    dlg.combo_modo_costo.setCurrentText(NuevaCompraDialog.MODO_TOTAL_LINEA)
    dlg.input_precio.setText("200.00")
    datos = dlg._calcular_linea_actual()
    assert datos["total_linea_bs"] == Decimal("200.00")
    assert datos["precio_unitario_bs"] == Decimal("200.00")
    assert datos["costo_por_unidad"] == Decimal("16.67")

    # Sección de margen plegable y rotulada "Margen sobre costo".
    assert dlg.panel_margen.isHidden()
    dlg.btn_margen.setChecked(True)
    _app().processEvents()
    assert not dlg.panel_margen.isHidden()
    dlg.combo_modo_costo.setCurrentText(NuevaCompraDialog.MODO_POR_PRESENTACION)
    dlg.input_precio.setText("190.00")
    dlg.input_margen.setText("20")
    assert "Margen sobre costo" in dlg.btn_margen.text()
    assert "19.00" in dlg.lbl_precio_sugerido.text()
    assert "redondeo hacia arriba" in dlg.lbl_precio_sugerido.text().lower()
    dlg.close()


def test_enter_agrega_linea_y_fusiona_solo_misma_presentacion_y_precio(entorno):
    from PyQt5.QtCore import Qt
    from PyQt5.QtTest import QTest
    from ui.compras_widget import NuevaCompraDialog

    dlg = NuevaCompraDialog(usuario=entorno["admin"], session=entorno["session"])
    dlg.show()
    _app().processEvents()
    _seleccionar_producto(dlg, entorno["producto"].id)
    _seleccionar_presentacion(dlg, "Caja")
    dlg.input_cant.setText("1")
    dlg.input_precio.setText("190.00")
    QTest.keyClick(dlg.input_precio, Qt.Key_Return)
    _app().processEvents()
    assert len(dlg._items) == 1
    assert dlg._items[0]["cantidad"] == Decimal("1")
    assert dlg._items[0]["presentacion_nombre"] == "Caja"
    assert dlg.tabla.rowCount() == 1

    # Misma presentación y mismo precio: se fusiona la cantidad.
    dlg.input_cant.setText("2")
    dlg.input_precio.setText("190.00")
    QTest.keyClick(dlg.input_precio, Qt.Key_Return)
    _app().processEvents()
    assert len(dlg._items) == 1
    assert dlg._items[0]["cantidad"] == Decimal("3")
    assert dlg.tabla.rowCount() == 1

    # Mismo producto y presentación, distinto precio: no se fusiona.
    dlg.input_cant.setText("1")
    dlg.input_precio.setText("195.00")
    dlg._agregar_item()
    assert len(dlg._items) == 2

    # Misma unidad pero distinta presentación: no se fusiona.
    _seleccionar_presentacion(dlg, UNIDAD)
    dlg.input_cant.setText("1")
    dlg.input_precio.setText("15.50")
    dlg._agregar_item()
    assert len(dlg._items) == 3
    assert dlg.tabla.rowCount() == 3
    # 3 cajas (36) + 1 caja (12) + 1 unidad = 49 unidades al stock.
    assert dlg.lbl_total_unidades.text().endswith("49")
    dlg.close()


def test_ultima_presentacion_recordada_por_producto(entorno):
    import ui.compras_widget as modulo
    from ui.compras_widget import NuevaCompraDialog

    modulo._ULTIMA_PRESENTACION_POR_PRODUCTO.clear()
    dlg = NuevaCompraDialog(usuario=entorno["admin"], session=entorno["session"])
    _seleccionar_producto(dlg, entorno["producto"].id)
    _seleccionar_presentacion(dlg, "Caja")
    dlg.input_cant.setText("1")
    dlg.input_precio.setText("190.00")
    dlg._agregar_item()
    dlg.close()

    dlg2 = NuevaCompraDialog(usuario=entorno["admin"], session=entorno["session"])
    _seleccionar_producto(dlg2, entorno["producto"].id)
    pres_actual = dlg2._presentacion_actual()
    assert pres_actual.nombre == "Caja"
    assert dlg2.combo_presentacion.currentText().startswith("Caja")
    dlg2.close()
    modulo._ULTIMA_PRESENTACION_POR_PRODUCTO.clear()


def test_guardar_compra_por_caja_desde_ui_y_checkbox_desmarcado(entorno):
    from ui.compras_widget import NuevaCompraDialog

    session = entorno["session"]
    dlg = NuevaCompraDialog(usuario=entorno["admin"], session=session)
    dlg.input_factura.setText("F-UI-001")
    dlg.combo_prov.setCurrentIndex(dlg.combo_prov.findData(entorno["proveedor"].id))
    _seleccionar_producto(dlg, entorno["producto"].id)
    _seleccionar_presentacion(dlg, "Caja")
    dlg.input_cant.setText("1")
    dlg.input_precio.setText("190.00")
    dlg._agregar_item()
    assert dlg.chk_actualizar_precio.isChecked() is False

    with patch("ui.compras_widget.QMessageBox.information") as informar:
        dlg._guardar()
    assert informar.called

    session.expire_all()
    compra = session.query(Compra).one()
    detalle = session.query(DetalleCompra).one()
    prod = session.get(Producto, entorno["producto"].id)
    assert compra.numero_factura == "F-UI-001"
    assert detalle.presentacion_nombre == "Caja"
    assert detalle.unidades_por_presentacion == 12
    assert detalle.cantidad == Decimal("1")
    assert detalle.unidades_stock == Decimal("12")
    assert detalle.total_linea_bs == Decimal("190.00")
    assert detalle.precio_unitario_bs == Decimal("190.00")
    assert prod.stock_actual == Decimal("18")
    assert prod.costo_promedio_bs == Decimal("15.72")
    # La casilla estaba desmarcada: no se cambió el precio de compra de referencia.
    assert prod.precio_compra_bs == Decimal("15.50")
    dlg.close()


def test_detalle_y_exportacion_muestran_presentacion_unidades_y_costo(entorno):
    from ui.compras_widget import DetalleCompraDialog

    session = entorno["session"]
    compra = registrar_compra(
        session,
        entorno["admin"],
        entorno["proveedor"],
        "F-EXP-001",
        [{
            "producto": entorno["producto"],
            "presentacion": entorno["caja"],
            "cantidad": Decimal("1"),
            "precio_unitario_bs": Decimal("190.00"),
        }],
    )
    session.commit()

    filas = _filas_reporte_compras([compra])
    assert len(filas) == 1
    assert filas[0]["presentacion"] == "Caja"
    assert filas[0]["unidades"] == Decimal("12")
    assert filas[0]["precio_presentacion"] == Decimal("190.00")
    assert filas[0]["costo_unidad"] == Decimal("15.83")
    assert filas[0]["total_linea"] == Decimal("190.00")

    ruta_xlsx = str(entorno["tmp_path"] / "compras.xlsx")
    ruta_pdf = str(entorno["tmp_path"] / "compras.pdf")
    resultado_xlsx = exportar_compras_excel([compra], ruta_xlsx, "Prueba")
    resultado_pdf = exportar_compras_pdf([compra], ruta_pdf, "Prueba")
    assert os.path.exists(resultado_xlsx) and os.path.getsize(resultado_xlsx) > 0
    assert os.path.exists(resultado_pdf) and os.path.getsize(resultado_pdf) > 0

    from services import export_service
    if export_service.HAS_OPENPYXL:
        import openpyxl
        wb = openpyxl.load_workbook(ruta_xlsx)
        ws = wb.active
        encabezados = [ws.cell(row=6, column=c).value for c in range(1, 13)]
        assert "Presentación" in encabezados
        assert "Unidades al stock" in encabezados
        valores = [ws.cell(row=7, column=c).value for c in range(1, 13)]
        assert "Caja" in valores
        assert 12 in valores
        assert 190 in valores

    dlg = DetalleCompraDialog(compra)
    dlg.show()
    _app().processEvents()
    from PyQt5.QtWidgets import QTableWidget
    tabla = dlg.findChild(QTableWidget)
    assert tabla is not None
    assert tabla.columnCount() == 8
    assert "Presentación" in [tabla.horizontalHeaderItem(i).text() for i in range(8)]
    assert tabla.item(0, 2).text() == "Caja"
    assert tabla.item(0, 4).text() == "12"
    assert tabla.item(0, 6).text() == "15.83"
    dlg.close()


def test_inventario_usa_costo_promedio_como_base_unica(entorno):
    from services.inventario_reportes_service import _datos_inventario
    from ui.inventario_widget import InventarioWidget

    session = entorno["session"]
    registrar_compra(
        session,
        entorno["admin"],
        entorno["proveedor"],
        "F-INV-001",
        [{
            "producto": entorno["producto"],
            "presentacion": entorno["caja"],
            "cantidad": Decimal("1"),
            "precio_unitario_bs": Decimal("190.00"),
        }],
        actualizar_precio_compra=False,
    )
    session.commit()

    prod = session.get(Producto, entorno["producto"].id)
    assert prod.precio_compra_bs == Decimal("15.50")
    assert prod.costo_promedio_bs == Decimal("15.72")

    _, filas, _ = _datos_inventario([prod])
    assert filas[0][6] == "15.72"

    with patch("ui.inventario_widget.SessionLocal", entorno["Session"]):
        widget = InventarioWidget(entorno["admin"])
    try:
        assert widget.tabla_inv.item(0, 5).text() == "15.72"
        # Inversión = stock 18 * costo promedio 15.72 = 282.96
        assert "282.96" in widget.kpi_costo.lbl_val.text()
    finally:
        widget.close()


def test_producto_dialog_gestiona_presentaciones(entorno):
    from ui.productos_widget import ProductoDialog

    session = entorno["session"]
    producto = entorno["producto"]
    dlg = ProductoDialog(session, producto, usuario=entorno["admin"])
    assert dlg.tabla_presentaciones.rowCount() == 2  # Unidad y Caja
    nombres = [dlg.tabla_presentaciones.item(i, 0).text() for i in range(2)]
    assert nombres == [UNIDAD, "Caja"]

    # No se puede duplicar ni quitar "Unidad".
    dlg.input_pres_nombre.setText("caja")
    dlg.spin_pres_unidades.setValue(24)
    with patch("ui.productos_widget.QMessageBox.warning") as warn:
        dlg._agregar_presentacion()
    assert warn.called
    assert dlg.tabla_presentaciones.rowCount() == 2
    dlg._quitar_presentacion(0)
    assert dlg.tabla_presentaciones.rowCount() == 2

    # Agregar Six pack x6 y guardar.
    dlg.input_pres_nombre.setText("Six pack")
    dlg.spin_pres_unidades.setValue(6)
    dlg._agregar_presentacion()
    assert dlg.tabla_presentaciones.rowCount() == 3
    with patch("ui.productos_widget.QMessageBox.warning"), \
         patch("ui.productos_widget.QMessageBox.critical"):
        dlg._guardar()

    session.expire_all()
    pres = (
        session.query(Presentacion)
        .filter_by(producto_id=producto.id)
        .order_by(Presentacion.id)
        .all()
    )
    assert [(p.nombre, p.unidades_por_presentacion) for p in pres] == [
        (UNIDAD, 1), ("Caja", 12), ("Six pack", 6),
    ]

    # Producto nuevo con presentaciones creadas antes de guardar.
    nuevo = ProductoDialog(session, usuario=entorno["admin"])
    nuevo.input_codigo.setText("NUEVO-01")
    nuevo.input_desc.setText("Producto nuevo")
    nuevo.spin_precio_compra.setValue(10.0)
    nuevo.spin_precio_venta.setValue(15.0)
    nuevo.input_stock.setText("4")
    nuevo.input_stock_min.setText("1")
    nuevo.input_pres_nombre.setText("Caja")
    nuevo.spin_pres_unidades.setValue(10)
    nuevo._agregar_presentacion()
    with patch("ui.productos_widget.QMessageBox.warning"), \
         patch("ui.productos_widget.QMessageBox.critical"):
        nuevo._guardar()

    session.expire_all()
    creado = session.query(Producto).filter_by(codigo_barras="NUEVO-01").one()
    pres_nuevo = (
        session.query(Presentacion)
        .filter_by(producto_id=creado.id)
        .order_by(Presentacion.id)
        .all()
    )
    assert [(p.nombre, p.unidades_por_presentacion) for p in pres_nuevo] == [
        (UNIDAD, 1), ("Caja", 10),
    ]


def test_tabla_presentaciones_boton_quitar_dentro_de_la_celda(entorno):
    """El botón Quitar queda con texto legible y dentro de su celda, aun con el estilo global."""
    from pathlib import Path
    from PyQt5.QtCore import QPoint
    from PyQt5.QtGui import QFontDatabase
    from PyQt5.QtWidgets import QPushButton
    from ui.productos_widget import ProductoDialog
    from ui.styles import STYLESHEET

    session = entorno["session"]
    for nombre, uni in [("Six pack", 6), ("Fardo", 24), ("Docena", 12)]:
        session.add(Presentacion(
            producto_id=entorno["producto"].id,
            nombre=nombre,
            unidades_por_presentacion=uni,
        ))
    session.commit()

    app = _app()
    # En modo offscreen sin fuentes del sistema las métricas no representan
    # el texto real; cargar una fuente instalada para medir el recorte.
    if not QFontDatabase().families():
        fuente = Path(r"C:\Windows\Fonts\segoeui.ttf")
        if fuente.exists():
            QFontDatabase.addApplicationFont(str(fuente))
    estilo_anterior = app.styleSheet()
    app.setStyleSheet(STYLESHEET)
    dlg = ProductoDialog(session, entorno["producto"], usuario=entorno["admin"])
    try:
        dlg.show()
        app.processEvents()
        # Dar al diálogo su alto completo para que la tabla muestre sus filas.
        dlg.resize(dlg.width(), max(dlg.height(), dlg.sizeHint().height()))
        app.processEvents()
        tabla = dlg.tabla_presentaciones
        assert tabla.rowCount() == 5  # Unidad + Caja + 3 nuevas

        # La fila de "Unidad" no tiene botón (es fija).
        assert tabla.cellWidget(0, 2) is None
        assert tabla.item(0, 2).text() == "Fija"

        rects_botones = []
        for i in range(1, tabla.rowCount()):
            alto_fila = tabla.rowHeight(i)
            assert alto_fila >= 38
            contenedor = tabla.cellWidget(i, 2)
            assert contenedor is not None
            botones = contenedor.findChildren(QPushButton)
            assert len(botones) == 1
            btn = botones[0]
            assert btn.text() == "Quitar"
            assert btn.height() <= alto_fila - 8  # margen arriba y abajo
            assert btn.sizeHint().height() <= alto_fila - 8
            assert btn.sizeHint().height() <= btn.height()
            # Alto de fuente + padding vertical (4) + bordes (2) sin recorte.
            assert btn.fontMetrics().height() + 6 <= btn.height()
            # El texto debe caber con su padding horizontal (20) y bordes (2).
            ancho_texto = btn.fontMetrics().horizontalAdvance(btn.text())
            assert ancho_texto > 0
            assert ancho_texto + 22 <= btn.width()
            assert btn.sizeHint().width() <= btn.width()
            assert "padding: 2px 10px" in btn.styleSheet()
            assert "min-height: 0px" in btn.styleSheet()
            assert "font-size: 11px" in btn.styleSheet()

            celda = tabla.visualRect(tabla.model().index(i, 2))
            origen = btn.mapTo(tabla.viewport(), QPoint(0, 0))
            rect_btn = btn.rect().translated(origen)
            assert celda.contains(rect_btn)
            assert rect_btn.top() >= celda.top() + 3
            assert rect_btn.bottom() <= celda.bottom() - 3
            assert rect_btn.left() >= celda.left() + 3
            assert rect_btn.right() <= celda.right() - 3
            rects_botones.append(rect_btn)

        # Los botones de filas consecutivas no se superponen.
        for arriba, abajo in zip(rects_botones, rects_botones[1:]):
            assert arriba.bottom() < abajo.top()

        # Al quitar una fila, la tabla se recompone y los botones siguen dentro.
        contenedor = tabla.cellWidget(2, 2)
        contenedor.findChild(QPushButton).click()
        app.processEvents()
        assert tabla.rowCount() == 4
        assert [tabla.item(i, 0).text() for i in range(4)] == [
            UNIDAD, "Caja", "Fardo", "Docena",
        ]
        for i in range(1, 4):
            btn = tabla.cellWidget(i, 2).findChild(QPushButton)
            assert btn is not None
            assert btn.sizeHint().height() <= btn.height()
            assert btn.sizeHint().width() <= btn.width()
            assert btn.fontMetrics().horizontalAdvance(btn.text()) + 22 <= btn.width()
            celda = tabla.visualRect(tabla.model().index(i, 2))
            rect_btn = btn.rect().translated(
                btn.mapTo(tabla.viewport(), QPoint(0, 0))
            )
            assert celda.contains(rect_btn)
    finally:
        dlg.close()
        app.setStyleSheet(estilo_anterior)


def test_pdf_compras_encabezados_y_estados_no_se_parten_a_mitad_de_palabra():
    """Cada palabra de encabezado y cada estado caben en su columna sin cortes."""
    from reportlab.lib.units import mm
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from services import export_service

    encabezados = export_service._ENCABEZADOS_COMPRAS_PDF
    anchos_mm = export_service._ANCHOS_COMPRAS_PDF_MM
    fuente = export_service._FUENTE_TABLA_COMPRAS_PDF
    padding = 2 * export_service._PADDING_HORIZONTAL_COMPRAS_PDF

    assert len(encabezados) == len(anchos_mm) == 12
    # La tabla debe caber en el ancho útil de una A4 horizontal (297 - 2×14 mm).
    assert sum(anchos_mm) * mm <= (297 - 28) * mm + 0.01

    for encabezado, ancho_mm in zip(encabezados, anchos_mm):
        ancho_col = ancho_mm * mm
        assert stringWidth(encabezado, "Helvetica-Bold", fuente) + padding <= ancho_col + 0.01
        for palabra in encabezado.split():
            assert stringWidth(palabra, "Helvetica-Bold", fuente) + padding <= ancho_col + 0.01, (
                f"La palabra '{palabra}' del encabezado '{encabezado}' no cabe en {ancho_mm} mm"
            )

    idx_estado = encabezados.index("Estado")
    ancho_estado = anchos_mm[idx_estado] * mm
    for estado in ("COMPLETADA", "ANULADA"):
        assert stringWidth(estado, "Helvetica", fuente) + padding <= ancho_estado + 0.01, (
            f"El estado {estado} no cabe en la columna Estado"
        )


def _texto_contenido_pdf(ruta: str) -> str:
    """Extrae el texto de los streams del PDF generado por ReportLab."""
    import base64
    import re
    import zlib
    from pathlib import Path

    data = Path(ruta).read_bytes()
    partes = []
    for m in re.finditer(rb"stream\n(.*?)endstream", data, re.S):
        raw = m.group(1).strip()
        contenido = None
        for decodificar in (
            lambda r: zlib.decompress(base64.a85decode(r, adobe=True)),
            zlib.decompress,
            lambda r: r,
        ):
            try:
                contenido = decodificar(raw)
                break
            except Exception:
                continue
        if contenido:
            partes.append(contenido.decode("latin-1"))
    return "\n".join(partes)


def test_compras_anuladas_no_suman_en_el_total_invertido(entorno, tmp_path):
    """El PDF y el Excel listan la compra anulada, pero no la suman al total invertido."""
    from services import export_service

    session = entorno["session"]
    item = lambda precio: [{
        "producto": entorno["producto"],
        "presentacion": entorno["caja"],
        "cantidad": Decimal("1"),
        "precio_unitario_bs": Decimal(precio),
    }]
    compra_ok = registrar_compra(
        session, entorno["admin"], entorno["proveedor"], "F-TOT-001", item("190.00"),
    )
    compra_anulada = registrar_compra(
        session, entorno["admin"], entorno["proveedor"], "F-TOT-002", item("200.00"),
    )
    compra_anulada.estado = Compra.ESTADO_ANULADA
    compra_anulada.motivo_anulacion = "Error de ingreso"
    session.commit()

    compras = [compra_ok, compra_anulada]
    assert sum((c.total_bs for c in compras), Decimal("0.00")) == Decimal("390.00")
    assert export_service._total_compras_completadas(compras) == Decimal("190.00")

    ruta_pdf = str(tmp_path / "compras_anulada.pdf")
    exportar_compras_pdf(compras, ruta_pdf, "Prueba")
    texto = _texto_contenido_pdf(ruta_pdf)
    assert "TOTAL INVERTIDO EN COMPRAS" in texto
    assert "Bs 190.00" in texto
    assert "390.00" not in texto
    # La compra anulada sigue apareciendo en el listado con su estado.
    assert "ANULADA" in texto
    assert "F-TOT-002" in texto

    ruta_xlsx = str(tmp_path / "compras_anulada.xlsx")
    exportar_compras_excel(compras, ruta_xlsx, "Prueba")
    if export_service.HAS_OPENPYXL:
        import openpyxl
        ws = openpyxl.load_workbook(ruta_xlsx).active
        assert ws["B4"].value == "Bs 190.00"
        assert float(ws.cell(row=ws.max_row, column=11).value) == 190.0
        estados = {str(ws.cell(row=fila, column=12).value).upper() for fila in (7, 8)}
        assert estados == {"COMPLETADA", "ANULADA"}
