"""Punto 9: autocompletado del POS con consulta SQL limitada a 20 productos."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialog
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from database import Base
import models  # noqa: F401
from models.categoria import Categoria
from models.producto import Producto
from models.usuario import Usuario

_app = QApplication.instance() or QApplication([])


class AutocompletadoPOSBaseTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.engine = create_engine(
            f"sqlite:///{self.tmp_path / 'pruebas.db'}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine, autoflush=False, autocommit=False,
            expire_on_commit=False,
        )
        s = self.Session()
        self.admin = Usuario(
            username="admin_pos", nombre_completo="Admin POS",
            rol="admin,cajero", activo=True,
        )
        self.admin.set_password("Clave123")
        self.categoria = Categoria(nombre="Pruebas POS", descripcion="")
        s.add_all([self.admin, self.categoria])
        s.flush()
        self.admin_id = self.admin.id
        self.categoria_id = self.categoria.id
        s.commit()
        s.close()

    def tearDown(self):
        self.engine.dispose()
        self.tmp.cleanup()

    @contextmanager
    def fake_get_session(self):
        s = self.Session()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    def _admin(self):
        s = self.Session()
        try:
            return s.get(Usuario, self.admin_id)
        finally:
            s.close()

    def _crear_producto(self, codigo: str, descripcion: str, stock: str = "10",
                        activo: bool = True, precio_venta_c: int = 1000,
                        unidad_medida: str = "UN") -> int:
        s = self.Session()
        try:
            p = Producto(
                codigo_barras=codigo,
                descripcion=descripcion,
                unidad_medida=unidad_medida,
                _precio_compra_c=500,
                _precio_venta_c=precio_venta_c,
                _stock_actual_m=int(Decimal(stock) * 1000),
                _stock_minimo_m=1000,
                activo=activo,
                categoria_id=self.categoria_id,
            )
            s.add(p)
            s.commit()
            return p.id
        finally:
            s.close()

    def _pos(self):
        from ui.pos_widget import POSWidget
        with patch("ui.pos_widget.SessionLocal", self.Session), \
             patch("ui.pos_widget.get_session", self.fake_get_session):
            return POSWidget(self._admin())

    @staticmethod
    def _buscar(pos, texto: str):
        pos.input_barcode.setText(texto)
        pos._on_barcode_text_edited(texto)
        pos._timer_autocomplete.stop()
        pos._buscar_sugerencias_autocompletado()

    def _productos_en_modelo(self, pos):
        return [
            pos._completer_model.item(i).data(Qt.UserRole)
            for i in range(pos._completer_model.rowCount())
        ]


class AutocompletadoPOSSQLTest(AutocompletadoPOSBaseTest):

    def test_debounce_limite_20_solo_activos_y_stock_de_la_consulta(self):
        activos_ids = []
        for i in range(25):
            activos_ids.append(self._crear_producto(
                f"B{i:03d}", f"Buscar Producto {i:02d}",
                stock="7" if i == 0 else "3",
            ))
        inactivo_id = self._crear_producto(
            "INA001", "Buscar Inactivo", stock="99", activo=False
        )
        self._crear_producto("OTRO1", "Otro Producto", stock="5")

        pos = self._pos()
        try:
            self.assertEqual(pos._completer_model.rowCount(), 0)
            self.assertEqual(pos._timer_autocomplete.interval(), 300)
            self.assertTrue(pos._timer_autocomplete.isSingleShot())

            pos.input_barcode.setText("Buscar")
            pos._on_barcode_text_edited("Buscar")
            self.assertTrue(pos._timer_autocomplete.isActive())
            self.assertEqual(pos._completer_model.rowCount(), 0)

            QTest.qWait(350)
            self.assertFalse(pos._timer_autocomplete.isActive())
            self.assertEqual(pos._completer_model.rowCount(), 20)

            productos = self._productos_en_modelo(pos)
            ids = [p.id for p in productos]
            self.assertEqual(len(ids), 20)
            self.assertEqual(len(set(ids)), 20)
            self.assertTrue(all(p.activo for p in productos))
            self.assertNotIn(inactivo_id, ids)
            self.assertTrue(all("buscar" in p.descripcion.lower() for p in productos))
            self.assertTrue(set(ids).issubset(activos_ids))

            primero = pos._completer_model.item(0).text()
            self.assertIn("Buscar Producto 00", primero)
            self.assertIn("Stock: 7 UN", primero)
            self.assertIn("[B000]", primero)
        finally:
            pos.close()

    def test_consulta_usa_sql_con_limit_y_el_stock_se_renueva(self):
        prod_id = self._crear_producto("S001", "Coca Cola", stock="9")
        pos = self._pos()
        try:
            consultas = []

            def capturar(conn, cursor, statement, parameters, context, executemany):
                if "from productos" in statement.lower():
                    consultas.append(statement)

            event.listen(self.engine, "before_cursor_execute", capturar)
            try:
                self._buscar(pos, "Coca")
            finally:
                event.remove(self.engine, "before_cursor_execute", capturar)

            self.assertTrue(consultas)
            self.assertTrue(any("limit" in sql.lower() for sql in consultas))
            self.assertEqual(pos._completer_model.rowCount(), 1)
            self.assertIn("Stock: 9 UN", pos._completer_model.item(0).text())

            # Invalidar no debe recargar el catálogo completo en memoria.
            consultas.clear()
            event.listen(self.engine, "before_cursor_execute", capturar)
            try:
                pos._actualizar_autocompletado()
            finally:
                event.remove(self.engine, "before_cursor_execute", capturar)
            self.assertEqual(pos._completer_model.rowCount(), 0)
            self.assertEqual(consultas, [])

            # Cambio externo de stock: la siguiente consulta devuelve el valor nuevo.
            pos.session.commit()
            s = self.Session()
            try:
                prod = s.get(Producto, prod_id)
                prod.stock_actual = Decimal("4")
                s.commit()
            finally:
                s.close()

            self._buscar(pos, "Coca")
            self.assertEqual(pos._completer_model.rowCount(), 1)
            self.assertIn("Stock: 4 UN", pos._completer_model.item(0).text())

            # actualizar() tampoco recarga productos: solo invalida sugerencias.
            consultas.clear()
            event.listen(self.engine, "before_cursor_execute", capturar)
            try:
                with patch("ui.pos_widget.get_session", self.fake_get_session):
                    pos.actualizar()
            finally:
                event.remove(self.engine, "before_cursor_execute", capturar)
            self.assertEqual(pos._completer_model.rowCount(), 0)
            self.assertEqual(consultas, [])
        finally:
            pos.close()

    def test_escaneo_exacto_es_independiente_del_autocompletado(self):
        prod_id = self._crear_producto("123456", "Coca Cola", stock="10")

        pos = self._pos()
        try:
            self.assertEqual(pos._completer_model.rowCount(), 0)
            pos.input_barcode.setText("2*123456")
            pos._agregar_por_barcode()

            self.assertEqual(len(pos._items), 1)
            self.assertEqual(pos._items[0]["producto"].id, prod_id)
            self.assertEqual(pos._items[0]["cantidad"], Decimal("2"))
            self.assertEqual(pos.input_barcode.text(), "")
            self.assertEqual(pos._completer_model.rowCount(), 0)
        finally:
            pos.close()

    def test_cantidad_en_autocompletado_y_activacion(self):
        prod_id = self._crear_producto("123456", "Coca Cola", stock="10")
        self._crear_producto("777777", "Otra Cosa", stock="10")

        pos = self._pos()
        try:
            self._buscar(pos, "3*Coca")
            self.assertEqual(pos._completer_model.rowCount(), 1)
            index = pos._completer_model.index(0, 0)
            pos._on_completer_item_activated(index)

            self.assertEqual(len(pos._items), 1)
            self.assertEqual(pos._items[0]["producto"].id, prod_id)
            self.assertEqual(pos._items[0]["cantidad"], Decimal("3"))
            inicio = time.monotonic()
            while pos.input_barcode.text() and time.monotonic() - inicio < 2.0:
                QTest.qWait(10)
            self.assertEqual(pos.input_barcode.text(), "")
        finally:
            pos.close()

    def test_stock_fraccionario_en_completer_y_redondeo_de_subtotal(self):
        self._crear_producto(
            "KG001", "Queso fresco", stock="1.25",
            precio_venta_c=99, unidad_medida="KG",
        )
        self._crear_producto("UN001", "Galleta", stock="5")

        pos = self._pos()
        try:
            self._buscar(pos, "Queso")
            self.assertEqual(pos._completer_model.rowCount(), 1)
            self.assertIn(
                "Stock: 1.25 KG", pos._completer_model.item(0).text()
            )

            pos.input_barcode.setText("0.333*KG001")
            pos._agregar_por_barcode()
            self.assertEqual(len(pos._items), 1)
            self.assertEqual(pos._items[0]["cantidad"], Decimal("0.333"))
            self.assertIn("0.333", pos.lbl_items_count.text())
            # 0.333 × 0.99 = 0.32967 -> subtotal redondeado a 0.33
            self.assertEqual(pos._total_actual, Decimal("0.33"))
            self.assertEqual(pos.tabla.item(0, 6).text(), "0.33")

            # Un producto UN rechaza cantidades fraccionarias en el POS.
            with patch("ui.pos_widget.QMessageBox.warning") as warn:
                pos.input_barcode.setText("1.5*UN001")
                pos._agregar_por_barcode()
            self.assertTrue(warn.called)
            self.assertEqual(len(pos._items), 1)
        finally:
            pos.close()


class EscaneoAmbiguoPOS16Test(AutocompletadoPOSBaseTest):
    """Punto 16: un código inexistente no agrega solo el primer producto coincidente."""

    def test_varias_coincidencias_muestra_lista_y_respeta_rechazo_o_eleccion(self):
        id_coca = self._crear_producto("111", "Coca Cola", stock="10")
        id_zero = self._crear_producto("222", "Coca Zero", stock="5")
        self._crear_producto("333", "Coca Light", stock="3", activo=False)

        pos = self._pos()
        try:
            from ui import pos_widget as modulo
            with patch.object(modulo, "SeleccionarProductoEscaneadoDialog") as dlg_cls:
                dlg_cls.return_value.exec.return_value = QDialog.Rejected
                pos.input_barcode.setText("Coca")
                pos._agregar_por_barcode()

                self.assertTrue(dlg_cls.called)
                coincidencias = dlg_cls.call_args[0][0]
                self.assertEqual([p.id for p in coincidencias], [id_coca, id_zero])
                self.assertEqual(dlg_cls.call_args[0][1], "Coca")
                self.assertEqual(len(pos._items), 0)
                self.assertEqual(pos.input_barcode.text(), "")
                self.assertIn("cancelado", pos.lbl_status.text().lower())

                # Si el cajero elige un producto de la lista, se agrega ese.
                dlg_cls.reset_mock()
                dlg_cls.return_value.exec.return_value = QDialog.Accepted
                dlg_cls.return_value.producto_seleccionado = pos.session.get(Producto, id_zero)
                pos.input_barcode.setText("Coca")
                pos._agregar_por_barcode()

                self.assertEqual(len(pos._items), 1)
                self.assertEqual(pos._items[0]["producto"].id, id_zero)
                self.assertEqual(pos.input_barcode.text(), "")
        finally:
            pos.close()

    def test_una_sola_coincidencia_tampoco_se_agrega_sin_confirmar(self):
        id_galleta = self._crear_producto("333", "Galleta de Soda", stock="8")
        pos = self._pos()
        try:
            from ui import pos_widget as modulo
            with patch.object(modulo, "SeleccionarProductoEscaneadoDialog") as dlg_cls:
                dlg_cls.return_value.exec.return_value = QDialog.Rejected
                pos.input_barcode.setText("Galleta")
                pos._agregar_por_barcode()
                self.assertTrue(dlg_cls.called)
                self.assertEqual([p.id for p in dlg_cls.call_args[0][0]], [id_galleta])
                self.assertEqual(len(pos._items), 0)

            with patch.object(modulo, "SeleccionarProductoEscaneadoDialog") as dlg_cls:
                dlg_cls.return_value.exec.return_value = QDialog.Accepted
                dlg_cls.return_value.producto_seleccionado = pos.session.get(Producto, id_galleta)
                pos.input_barcode.setText("Galleta")
                pos._agregar_por_barcode()
                self.assertEqual(len(pos._items), 1)
                self.assertEqual(pos._items[0]["producto"].id, id_galleta)
        finally:
            pos.close()

    def test_codigo_exacto_tiene_prioridad_sobre_coincidencias_de_descripcion(self):
        id_exacto = self._crear_producto("555", "Producto 555", stock="4")
        self._crear_producto("999", "Otra cosa 555", stock="4")
        pos = self._pos()
        try:
            from ui import pos_widget as modulo
            with patch.object(modulo, "SeleccionarProductoEscaneadoDialog") as dlg_cls:
                pos.input_barcode.setText("555")
                pos._agregar_por_barcode()
                self.assertFalse(dlg_cls.called)
                self.assertEqual(len(pos._items), 1)
                self.assertEqual(pos._items[0]["producto"].id, id_exacto)
        finally:
            pos.close()

    def test_dialogo_de_coincidencias_muestra_datos_y_devuelve_el_elegido(self):
        self._crear_producto("111", "Coca Cola", stock="10")
        id_zero = self._crear_producto("222", "Coca Zero", stock="2.5", unidad_medida="LT")

        from ui.pos_widget import SeleccionarProductoEscaneadoDialog
        s = self.Session()
        try:
            productos = s.query(Producto).order_by(Producto.descripcion).all()
            dlg = SeleccionarProductoEscaneadoDialog(productos, "Coca")
            dlg.show()
            _app.processEvents()
            try:
                self.assertEqual(dlg.tabla.rowCount(), 2)
                self.assertEqual(dlg.tabla.item(0, 0).text(), "111")
                self.assertEqual(dlg.tabla.item(0, 1).text(), "Coca Cola")
                self.assertIn("10", dlg.tabla.item(0, 2).text())
                self.assertEqual(dlg.tabla.item(0, 3).text(), "10.00")
                self.assertIn("2.5 LT", dlg.tabla.item(1, 2).text())

                dlg.tabla.selectRow(1)
                dlg._confirmar()
                self.assertIsNotNone(dlg.producto_seleccionado)
                self.assertEqual(dlg.producto_seleccionado.id, id_zero)
                self.assertEqual(dlg.result(), QDialog.Accepted)
            finally:
                dlg.close()
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
