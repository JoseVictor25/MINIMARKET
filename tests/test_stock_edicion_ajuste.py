"""
tests/test_stock_edicion_ajuste.py – Punto 2: stock editado solo vía ajuste.

Al editar un producto, el stock no se sobrescribe directamente: se pide un
motivo y se registra un AjusteInventario. Un número mal escrito o con más de
3 decimales genera error y no se guarda como 0.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QDialog
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
import models  # noqa: F401
from models.ajuste_inventario import AjusteInventario
from models.categoria import Categoria
from models.producto import Producto
from models.usuario import Usuario
from ui.productos_widget import ProductoDialog

_app = QApplication.instance() or QApplication([])


class StockEdicionAjusteTest(unittest.TestCase):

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
        self.session = self.Session()

        self.cat = Categoria(nombre="Pruebas", descripcion="Categoría de prueba")
        self.user = Usuario(
            username="admin", nombre_completo="Admin", rol="admin", activo=True,
        )
        self.user.set_password("Clave123")
        self.session.add_all([self.cat, self.user])
        self.session.flush()

        self.prod = Producto(
            codigo_barras="P001",
            descripcion="Producto de prueba",
            categoria_id=self.cat.id,
            unidad_medida="UN",
            precio_compra_bs=Decimal("5.00"),
            precio_venta_bs=Decimal("8.00"),
            stock_actual=Decimal("10"),
            stock_minimo=Decimal("2"),
            activo=True,
        )
        self.session.add(self.prod)
        self.session.commit()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def test_cambio_de_stock_pide_motivo_y_crea_ajuste(self):
        self.prod.unidad_medida = "KG"
        self.session.commit()
        dlg = ProductoDialog(self.session, self.prod, usuario=self.user)
        dlg.input_stock.setText("12.5")

        with patch(
            "ui.productos_widget.QInputDialog.getText",
            return_value=("Conteo físico", True),
        ) as pedir_motivo, patch("ui.productos_widget.QMessageBox.warning") as warn:
            dlg._guardar()

        self.assertEqual(dlg.result(), QDialog.Accepted)
        pedir_motivo.assert_called_once()
        warn.assert_not_called()

        self.session.refresh(self.prod)
        self.assertEqual(self.prod.stock_actual, Decimal("12.5"))

        ajustes = self.session.query(AjusteInventario).all()
        self.assertEqual(len(ajustes), 1)
        self.assertEqual(ajustes[0].tipo, AjusteInventario.TIPO_ENTRADA)
        self.assertEqual(ajustes[0].cantidad, Decimal("2.5"))
        self.assertEqual(ajustes[0].motivo, "Conteo físico")
        self.assertEqual(ajustes[0].usuario_id, self.user.id)

    def test_producto_un_rechaza_stock_fraccionario(self):
        dlg = ProductoDialog(self.session, self.prod, usuario=self.user)
        dlg.input_stock.setText("12.5")
        with patch(
            "ui.productos_widget.QMessageBox.warning",
        ) as warn, patch("ui.productos_widget.QInputDialog.getText") as pedir_motivo:
            dlg._guardar()

        self.assertTrue(warn.called)
        self.assertIn("no admite fracciones", warn.call_args[0][2])
        pedir_motivo.assert_not_called()
        self.assertNotEqual(dlg.result(), QDialog.Accepted)
        self.session.refresh(self.prod)
        self.assertEqual(self.prod.stock_actual, Decimal("10"))
        self.assertEqual(self.session.query(AjusteInventario).count(), 0)

    def test_bajar_stock_crea_ajuste_de_salida(self):
        dlg = ProductoDialog(self.session, self.prod, usuario=self.user)
        dlg.input_stock.setText("4")
        with patch(
            "ui.productos_widget.QInputDialog.getText",
            return_value=("Producto vencido", True),
        ):
            dlg._guardar()

        self.session.refresh(self.prod)
        self.assertEqual(self.prod.stock_actual, Decimal("4"))
        ajuste = self.session.query(AjusteInventario).one()
        self.assertEqual(ajuste.tipo, AjusteInventario.TIPO_SALIDA)
        self.assertEqual(ajuste.cantidad, Decimal("6"))

    def test_stock_mal_escrito_da_error_y_no_guarda_cero(self):
        dlg = ProductoDialog(self.session, self.prod, usuario=self.user)
        dlg.input_stock.setText("dos")

        with patch("ui.productos_widget.QMessageBox.warning") as warn:
            with patch("ui.productos_widget.QInputDialog.getText") as pedir_motivo:
                dlg._guardar()

        self.assertNotEqual(dlg.result(), QDialog.Accepted)
        self.assertTrue(warn.called)
        self.assertIn("número válido", warn.call_args[0][2])
        pedir_motivo.assert_not_called()
        self.session.refresh(self.prod)
        self.assertEqual(self.prod.stock_actual, Decimal("10"))
        self.assertEqual(self.session.query(AjusteInventario).count(), 0)

    def test_stock_con_mas_de_tres_decimales_se_rechaza(self):
        dlg = ProductoDialog(self.session, self.prod, usuario=self.user)
        dlg.input_stock.setText("10.1234")
        with patch("ui.productos_widget.QMessageBox.warning") as warn:
            dlg._guardar()

        self.assertTrue(warn.called)
        self.assertIn("3 decimales", warn.call_args[0][2])
        self.session.refresh(self.prod)
        self.assertEqual(self.prod.stock_actual, Decimal("10"))

    def test_stock_minimo_mal_escrito_no_se_guarda_como_cero(self):
        dlg = ProductoDialog(self.session, self.prod, usuario=self.user)
        dlg.input_stock_min.setText("abc")
        with patch("ui.productos_widget.QMessageBox.warning") as warn:
            dlg._guardar()

        self.assertTrue(warn.called)
        self.session.refresh(self.prod)
        self.assertEqual(self.prod.stock_minimo, Decimal("2"))

    def test_cambiar_stock_sin_motivo_no_guarda(self):
        dlg = ProductoDialog(self.session, self.prod, usuario=self.user)
        dlg.input_stock.setText("20")
        with patch(
            "ui.productos_widget.QInputDialog.getText",
            return_value=("   ", True),
        ), patch("ui.productos_widget.QMessageBox.warning") as warn:
            dlg._guardar()

        self.assertTrue(warn.called)
        self.assertNotEqual(dlg.result(), QDialog.Accepted)
        self.session.refresh(self.prod)
        self.assertEqual(self.prod.stock_actual, Decimal("10"))
        self.assertEqual(self.session.query(AjusteInventario).count(), 0)

    def test_cancelar_motivo_no_guarda(self):
        dlg = ProductoDialog(self.session, self.prod, usuario=self.user)
        dlg.input_stock.setText("20")
        with patch(
            "ui.productos_widget.QInputDialog.getText",
            return_value=("", False),
        ), patch("ui.productos_widget.QMessageBox.warning") as warn:
            dlg._guardar()

        warn.assert_not_called()
        self.session.refresh(self.prod)
        self.assertEqual(self.prod.stock_actual, Decimal("10"))

    def test_producto_nuevo_guarda_stock_inicial_valido(self):
        dlg = ProductoDialog(self.session, usuario=self.user)
        dlg.input_codigo.setText("NUEVO01")
        dlg.input_desc.setText("Producto nuevo")
        dlg.spin_precio_venta.setValue(8.0)
        dlg.input_stock.setText("3")
        with patch("ui.productos_widget.QMessageBox.warning") as warn:
            dlg._guardar()

        warn.assert_not_called()
        self.assertEqual(dlg.result(), QDialog.Accepted)
        nuevo = self.session.query(Producto).filter_by(codigo_barras="NUEVO01").one()
        self.assertEqual(nuevo.stock_actual, Decimal("3"))

    def test_producto_nuevo_con_stock_mal_escrito_no_se_crea(self):
        dlg = ProductoDialog(self.session, usuario=self.user)
        dlg.input_codigo.setText("NUEVO02")
        dlg.input_desc.setText("Producto nuevo malo")
        dlg.spin_precio_venta.setValue(8.0)
        dlg.input_stock.setText("??")
        with patch("ui.productos_widget.QMessageBox.warning") as warn:
            dlg._guardar()

        self.assertTrue(warn.called)
        self.assertIsNone(
            self.session.query(Producto).filter_by(codigo_barras="NUEVO02").first()
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
