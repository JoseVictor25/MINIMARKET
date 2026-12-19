"""Punto 11: trabajo pesado fuera de la interfaz (QThread, diálogo y sesión propia)."""
from __future__ import annotations

import os
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import (
    QApplication, QFileDialog, QLabel, QMainWindow, QMessageBox,
    QPushButton, QVBoxLayout, QWidget,
)
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models  # noqa: F401
from database import Base
from models.categoria import Categoria
from models.producto import Producto
from models.usuario import Usuario
from models.venta import DetalleVenta, Venta

from ui.trabajo_async import ControladorTrabajo

_app = QApplication.instance() or QApplication([])


def _esperar_control(controlador, timeout: float = 15.0) -> None:
    inicio = time.monotonic()
    while controlador.activo:
        _app.processEvents()
        if time.monotonic() - inicio > timeout:
            raise AssertionError("La tarea en segundo plano no terminó a tiempo")
        time.sleep(0.005)
    for _ in range(5):
        _app.processEvents()


def _crear_base_temporal(tmp_path: Path, nombre: str = "pruebas.db"):
    engine = create_engine(
        f"sqlite:///{tmp_path / nombre}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(
        bind=engine, autoflush=False, autocommit=False, expire_on_commit=False,
    )
    return engine, Session


def test_trabajador_usa_sesion_propia_y_muestra_dialogo_indeterminado(tmp_path):
    engine, Session = _crear_base_temporal(tmp_path)
    s = Session()
    cat = Categoria(nombre="Pruebas", descripcion="")
    s.add(cat)
    s.flush()
    s.add(Producto(
        codigo_barras="P001", descripcion="Producto", unidad_medida="UN",
        _precio_compra_c=1000, _precio_venta_c=1234,
        _stock_actual_m=1000, _stock_minimo_m=100, activo=True,
        categoria_id=cat.id,
    ))
    s.commit()
    s.close()

    widget = QWidget()
    widget.show()
    lay = QVBoxLayout(widget)
    btn_habilitado = QPushButton("Habilitado", widget)
    btn_deshabilitado = QPushButton("Deshabilitado", widget)
    btn_deshabilitado.setEnabled(False)
    lay.addWidget(btn_habilitado)
    lay.addWidget(btn_deshabilitado)

    controlador = ControladorTrabajo(widget)
    hilo_principal = threading.get_ident()
    inicio = threading.Event()
    liberar = threading.Event()
    creadas: list[tuple[object, int]] = []
    datos: dict = {}

    def fabrica():
        sesion = Session()
        creadas.append((sesion, threading.get_ident()))
        return sesion

    def tarea(session):
        datos["sesion"] = session
        datos["hilo"] = threading.get_ident()
        datos["cantidad"] = session.query(Producto).count()
        inicio.set()
        liberar.wait(5)
        return "resultado-ok"

    exitos: list[tuple[object, int]] = []
    errores: list[object] = []

    def al_exito(resultado):
        exitos.append((resultado, threading.get_ident()))

    def al_error(error):
        errores.append(error)

    try:
        assert controlador.ejecutar(
            tarea, al_exito=al_exito, al_error=al_error,
            session_factory=fabrica,
        ) is True
        assert inicio.wait(5), "La tarea no comenzó en segundo plano"
        _app.processEvents()

        # Mientras corre: diálogo modal indeterminado sin porcentaje y botones desactivados.
        dialogo = controlador.dialogo
        assert dialogo is not None and dialogo.isVisible()
        assert controlador.activo is True
        assert dialogo.windowTitle() == "Generando..."
        assert dialogo.barra.minimum() == 0 and dialogo.barra.maximum() == 0
        assert dialogo.barra.isTextVisible() is False
        assert all("%" not in lbl.text() for lbl in dialogo.findChildren(QLabel))
        assert btn_habilitado.isEnabled() is False
        assert btn_deshabilitado.isEnabled() is False
        assert exitos == [] and errores == []

        # No se permite lanzar otra tarea encima de la actual.
        assert controlador.ejecutar(
            lambda: None, al_exito=al_exito, al_error=al_error,
        ) is False

        # La sesión se creó dentro del hilo trabajador y no es la de la UI.
        assert len(creadas) == 1
        sesion_worker, hilo_creacion = creadas[0]
        assert hilo_creacion == datos["hilo"] != hilo_principal
        assert datos["sesion"] is sesion_worker
        assert datos["cantidad"] == 1
        assert not hasattr(widget, "session")

        liberar.set()
        _esperar_control(controlador)

        assert controlador.activo is False
        assert controlador.dialogo is None
        assert not dialogo.isVisible()
        assert exitos == [("resultado-ok", hilo_principal)]
        assert errores == []
        assert btn_habilitado.isEnabled() is True
        assert btn_deshabilitado.isEnabled() is False
    finally:
        liberar.set()
        if controlador.activo:
            _esperar_control(controlador)
        widget.close()
        engine.dispose()


def test_error_en_tarea_restaura_botones_y_no_bloquea_la_ui():
    widget = QWidget()
    widget.show()
    lay = QVBoxLayout(widget)
    boton = QPushButton("Exportar", widget)
    lay.addWidget(boton)
    controlador = ControladorTrabajo(widget)
    hilo_principal = threading.get_ident()
    errores: list[tuple[BaseException, int]] = []
    exitos: list[object] = []

    def al_error(error):
        errores.append((error, threading.get_ident()))

    try:
        assert controlador.ejecutar(
            lambda: (_ for _ in ()).throw(RuntimeError("fallo controlado")),
            al_exito=lambda r: exitos.append(r),
            al_error=al_error,
        )
        _esperar_control(controlador)

        assert exitos == []
        assert len(errores) == 1
        error, hilo_error = errores[0]
        assert isinstance(error, RuntimeError)
        assert str(error) == "fallo controlado"
        assert hilo_error == hilo_principal
        assert boton.isEnabled() is True
        assert controlador.dialogo is None
        assert controlador.activo is False

        # La interfaz sigue respondiendo para una nueva tarea.
        resultados: list[object] = []
        assert controlador.ejecutar(
            lambda: 7,
            al_exito=resultados.append,
            al_error=lambda e: (_ for _ in ()).throw(AssertionError(e)),
        )
        _esperar_control(controlador)
        assert resultados == [7]
    finally:
        widget.close()


def test_reporte_pdf_y_excel_en_segundo_plano(tmp_path):
    engine, Session = _crear_base_temporal(tmp_path, "reportes.db")

    s = Session()
    admin = Usuario(
        username="admin", nombre_completo="Administrador", rol="admin", activo=True,
    )
    admin.set_password("Clave123")
    cat = Categoria(nombre="Abarrotes", descripcion="")
    s.add_all([admin, cat])
    s.flush()
    prod = Producto(
        codigo_barras="R001", descripcion="Arroz reporte", unidad_medida="UN",
        _precio_compra_c=700, _precio_venta_c=1000,
        _stock_actual_m=10_000, _stock_minimo_m=1_000, activo=True,
        categoria_id=cat.id,
    )
    s.add(prod)
    s.flush()
    venta = Venta(
        numero_transaccion=9001,
        fecha=datetime.now().replace(microsecond=0),
        estado=Venta.ESTADO_COMPLETADA,
        metodo_pago="efectivo",
        qr_confirmado=False,
        usuario_id=admin.id,
    )
    s.add(venta)
    s.flush()
    s.add(DetalleVenta(
        venta_id=venta.id, producto_id=prod.id,
        _cantidad_m=2000, _precio_unitario_c=1000,
    ))
    s.commit()
    admin_id = admin.id
    s.close()

    @contextmanager
    def sesion_temporal():
        sesion = Session()
        try:
            yield sesion
        finally:
            sesion.close()

    from ui import reportes_widget as modulo

    pdf_path = tmp_path / "reporte.pdf"
    xlsx_path = tmp_path / "ventas.xlsx"
    pdf_original = modulo.generar_reporte_pdf

    def generar_en_ruta(session, inicio, fin, cajero_id, destino=None):
        return pdf_original(session, inicio, fin, cajero_id, destino=pdf_path)

    sesiones_trabajador: list[tuple[object, int]] = []
    hilo_principal = threading.get_ident()

    def fabrica(session_local=Session):
        sesion = session_local()
        sesiones_trabajador.append((sesion, threading.get_ident()))
        return sesion

    try:
        with patch("ui.reportes_widget.SessionLocal", Session), \
             patch("ui.reportes_widget.get_session", sesion_temporal):
            widget = modulo.ReportesWidget(admin)
        # La fábrica se fija en la construcción del panel, como en producción.
        widget._session_factory = fabrica

        with patch("ui.reportes_widget.generar_reporte_pdf", side_effect=generar_en_ruta), \
             patch("ui.reportes_widget.os.startfile"):
            widget._generar_pdf()
            _esperar_control(widget._trabajo)

        assert pdf_path.is_file() and pdf_path.read_bytes().startswith(b"%PDF")
        assert len(sesiones_trabajador) == 1
        assert sesiones_trabajador[0][1] != hilo_principal

        with patch(
            "ui.reportes_widget.QFileDialog.getSaveFileName",
            return_value=(str(xlsx_path), ""),
        ), patch("ui.reportes_widget.QMessageBox.question", return_value=QMessageBox.No):
            widget._exportar_excel()
            _esperar_control(widget._trabajo)

        assert xlsx_path.is_file() and xlsx_path.stat().st_size > 0
        assert len(sesiones_trabajador) == 2
        assert sesiones_trabajador[1][1] != hilo_principal
        assert sesiones_trabajador[1][0] is not sesiones_trabajador[0][0]
        widget.close()
    finally:
        engine.dispose()


def test_inventario_exporta_reporte_con_sesion_propia(tmp_path):
    engine, Session = _crear_base_temporal(tmp_path, "inventario.db")
    s = Session()
    cat = Categoria(nombre="Bebidas", descripcion="")
    s.add(cat)
    s.flush()
    s.add(Producto(
        codigo_barras="INV001", descripcion="Jugo de prueba", unidad_medida="UN",
        _precio_compra_c=500, _precio_venta_c=800,
        _stock_actual_m=5_000, _stock_minimo_m=1_000,
        categoria_id=cat.id, activo=True,
    ))
    usuario = Usuario(
        username="cajero", nombre_completo="Cajero", rol="admin", activo=True,
    )
    usuario.set_password("Clave123")
    s.add(usuario)
    s.commit()
    s.close()

    from ui.inventario_widget import InventarioWidget

    xlsx_path = tmp_path / "inventario.xlsx"
    sesiones: list[tuple[object, int]] = []
    hilo_principal = threading.get_ident()

    def fabrica():
        sesion = Session()
        sesiones.append((sesion, threading.get_ident()))
        return sesion

    try:
        with patch("ui.inventario_widget.SessionLocal", Session):
            widget = InventarioWidget(usuario)
        sesiones_ui = len(sesiones)
        assert sesiones_ui == 0  # la UI usa su sesión directa, no la fábrica
        widget._session_factory = fabrica
        widget.combo_reporte.setCurrentIndex(0)  # Inventario completo

        with patch(
            "ui.inventario_widget.QFileDialog.getSaveFileName",
            return_value=(str(xlsx_path), ""),
        ), patch(
            "ui.inventario_widget.QMessageBox.question",
            return_value=QMessageBox.No,
        ), patch("ui.inventario_widget.QMessageBox.critical") as critico:
            widget._exportar_reporte_excel()
            _esperar_control(widget._trabajo)

        critico.assert_not_called()
        assert xlsx_path.is_file() and xlsx_path.stat().st_size > 0
        assert len(sesiones) == 1
        sesion_worker, hilo_worker = sesiones[0]
        assert hilo_worker != hilo_principal
        assert sesion_worker is not widget.session
        widget.close()
    finally:
        engine.dispose()


def test_respaldo_manual_se_ejecuta_fuera_de_la_ui(tmp_path):
    db_path = tmp_path / "base_respaldo.db"
    conexion = sqlite3.connect(str(db_path))
    conexion.execute("CREATE TABLE marca (id INTEGER PRIMARY KEY, nombre TEXT)")
    conexion.execute("INSERT INTO marca (nombre) VALUES ('respaldo-ok')")
    conexion.commit()
    conexion.close()

    backup_dir = tmp_path / "respaldos"
    backup_dir.mkdir()
    from ui import main_window as modulo

    mw = modulo.MainWindow.__new__(modulo.MainWindow)
    QMainWindow.__init__(mw)
    mw.show()
    boton = QPushButton("Respaldar", mw)

    inicio = threading.Event()
    liberar = threading.Event()
    respaldo_original = modulo.respaldar_base_de_datos

    def respaldo_lento(origen, destino):
        inicio.set()
        liberar.wait(5)
        return respaldo_original(origen, destino)

    info: list[tuple] = []
    criticos: list[tuple] = []

    try:
        with patch.object(modulo, "DB_PATH", db_path), \
             patch(
                 "ui.main_window.QFileDialog.getExistingDirectory",
                 return_value=str(backup_dir),
             ), \
             patch(
                 "ui.main_window.respaldar_base_de_datos",
                 side_effect=respaldo_lento,
             ), \
             patch(
                 "ui.main_window.QMessageBox.information",
                 side_effect=lambda *a, **k: info.append(a),
             ), \
             patch(
                 "ui.main_window.QMessageBox.critical",
                 side_effect=lambda *a, **k: criticos.append(a),
             ):
            mw._respaldar()
            assert inicio.wait(5), "El respaldo no arrancó en segundo plano"
            _app.processEvents()

            controlador = mw._trabajo_respaldo
            assert controlador.activo is True
            assert controlador.dialogo is not None
            assert controlador.dialogo.isVisible()
            assert not boton.isEnabled()
            assert info == [] and criticos == []

            liberar.set()
            _esperar_control(controlador)

        assert controlador.activo is False
        assert boton.isEnabled() is True
        assert criticos == []
        assert len(info) == 1
        archivos = list(backup_dir.glob("minimarket_backup_*.db"))
        assert len(archivos) == 1
        assert str(archivos[0]) in info[0][2]

        copia = sqlite3.connect(str(archivos[0]))
        try:
            fila = copia.execute("SELECT nombre FROM marca").fetchone()
        finally:
            copia.close()
        assert fila == ("respaldo-ok",)
    finally:
        liberar.set()
        controlador = getattr(mw, "_trabajo_respaldo", None)
        if controlador is not None and controlador.activo:
            _esperar_control(controlador)
        mw.hide()
