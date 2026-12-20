"""
tests/test_validacion_servicios.py – Punto 5: validación en servicios y stock atómico.

Cubre:
  - registrar_venta rechaza listas vacías, cantidades <= 0, más de 3 decimales
    y productos inactivos antes de modificar la base.
  - ajustar_stock aplica las mismas validaciones de cantidad, motivo y producto
    activo.
  - El descuento de stock usa un UPDATE condicionado en la base: una sesión con
    stock desactualizado no puede sobrevender ni dejar stock negativo.
  - Las operaciones válidas con fracciones de hasta 3 decimales siguen funcionando.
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
from models.venta import Venta
from services.inventario_service import ajustar_stock
from services.venta_service import (
    StockInsuficienteError,
    registrar_venta,
)

_app = QApplication.instance() or QApplication([])


class TempDBTestCase(unittest.TestCase):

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

        self.user = Usuario(
            username="admin", nombre_completo="Admin", rol="admin", activo=True,
        )
        self.user.set_password("Clave123")
        self.cat = Categoria(nombre="Pruebas", descripcion="Categoría de prueba")
        self.session.add_all([self.user, self.cat])
        self.session.flush()

        self.prod = Producto(
            codigo_barras="P001",
            descripcion="Producto de prueba",
            categoria_id=self.cat.id,
            unidad_medida="UN",
            precio_compra_bs=Decimal("5.00"),
            precio_venta_bs=Decimal("10.00"),
            stock_actual=Decimal("10"),
            stock_minimo=Decimal("1"),
            activo=True,
        )
        self.session.add(self.prod)
        self.session.commit()
        self.prod_id = self.prod.id
        self.user_id = self.user.id

    def tearDown(self):
        self.session.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def _stock(self, session=None):
        s = session or self.session
        s.expire_all()
        return s.get(Producto, self.prod_id).stock_actual

    def _venta(self, items, session=None):
        s = session or self.session
        usuario = s.get(Usuario, self.user_id)
        return registrar_venta(
            s,
            usuario,
            items,
            metodo_pago="efectivo",
        )

    def _crear_fraccionable(self, codigo="KG01", unidad="KG", stock="10"):
        producto = Producto(
            codigo_barras=codigo,
            descripcion="Producto fraccionable",
            categoria_id=self.cat.id,
            unidad_medida=unidad,
            precio_compra_bs=Decimal("5.00"),
            precio_venta_bs=Decimal("10.00"),
            stock_actual=Decimal(stock),
            stock_minimo=Decimal("1"),
            activo=True,
        )
        self.session.add(producto)
        self.session.commit()
        return producto


class ValidacionVentaTest(TempDBTestCase):

    def test_rechaza_lista_vacia(self):
        for items in ([], None):
            with self.assertRaises(ValueError):
                self._venta(items)

        self.assertEqual(self.session.query(Venta).count(), 0)
        self.assertEqual(self._stock(), Decimal("10"))

    def test_rechaza_cantidades_invalidas(self):
        invalidas = (
            Decimal("0"), Decimal("-1"), Decimal("0.000"),
            Decimal("1.2345"), "0", "-2", "1.2345",
            "abc", None, True, "NaN", "Infinity",
        )
        for cantidad in invalidas:
            with self.subTest(cantidad=cantidad):
                with self.assertRaises(ValueError):
                    self._venta([{"producto": self.prod, "cantidad": cantidad}])

        self.assertEqual(self.session.query(Venta).count(), 0)
        self.assertEqual(self._stock(), Decimal("10"))

    def test_rechaza_producto_inactivo(self):
        self.prod.activo = False
        self.session.commit()

        with self.assertRaises(ValueError) as ctx:
            self._venta([{"producto": self.prod, "cantidad": Decimal("1")}])

        self.assertIn("inactivo", str(ctx.exception).lower())
        self.assertEqual(self.session.query(Venta).count(), 0)
        self.assertEqual(self._stock(), Decimal("10"))

    def test_rechaza_item_sin_producto_valido(self):
        for item in ({}, {"producto": None, "cantidad": Decimal("1")}, "no-es-dict"):
            with self.subTest(item=item):
                with self.assertRaises(ValueError):
                    self._venta([item])
        self.assertEqual(self.session.query(Venta).count(), 0)

    def test_acepta_cantidad_con_tres_decimales(self):
        prod_kg = self._crear_fraccionable()
        venta = self._venta([
            {"producto": prod_kg, "cantidad": Decimal("1.250")},
        ])
        self.session.commit()

        self.assertEqual(venta.detalles[0].cantidad, Decimal("1.25"))
        self.session.expire_all()
        self.assertEqual(
            self.session.get(Producto, prod_kg.id).stock_actual, Decimal("8.75")
        )

    def test_rechaza_fraccion_en_producto_un(self):
        with self.assertRaises(ValueError) as ctx:
            self._venta([{"producto": self.prod, "cantidad": Decimal("1.5")}])
        self.assertIn("no admite cantidades fraccionarias", str(ctx.exception))
        self.assertEqual(self.session.query(Venta).count(), 0)
        self.assertEqual(self._stock(), Decimal("10"))

    def test_lineas_repetidas_no_sobrevenden(self):
        self.prod.stock_actual = Decimal("5")
        self.session.commit()

        with self.assertRaises(StockInsuficienteError):
            self._venta([
                {"producto": self.prod, "cantidad": Decimal("3")},
                {"producto": self.prod, "cantidad": Decimal("3")},
            ])
        self.session.rollback()

        self.assertEqual(self.session.query(Venta).count(), 0)
        self.assertEqual(self._stock(), Decimal("5"))

    def test_sobreventa_con_stock_desactualizado_se_bloquea(self):
        """Dos sesiones no pueden vender la misma última unidad."""
        self.prod.stock_actual = Decimal("1")
        self.session.commit()

        s1 = self.Session()
        s2 = self.Session()
        try:
            p1 = s1.get(Producto, self.prod_id)
            p2 = s2.get(Producto, self.prod_id)
            # Cierra la transacción de lectura de s2 conservando el valor viejo.
            s2.commit()
            self.assertEqual(p2.stock_actual, Decimal("1"))

            self._venta(
                [{"producto": p1, "cantidad": Decimal("1")}],
                session=s1,
            )
            s1.commit()

            self.assertEqual(self._stock(s1), Decimal("0"))

            # s2 todavía cree que hay stock 1; el UPDATE condicionado lo rechaza.
            with self.assertRaises(StockInsuficienteError) as ctx:
                self._venta(
                    [{"producto": p2, "cantidad": Decimal("1")}],
                    session=s2,
                )
            s2.rollback()

            self.assertEqual(ctx.exception.disponible, Decimal("0"))
            self.assertEqual(ctx.exception.requerido, Decimal("1"))
        finally:
            s1.close()
            s2.close()

        self.assertEqual(self.session.query(Venta).count(), 1)
        self.assertEqual(self._stock(), Decimal("0"))


class ValidacionAjusteTest(TempDBTestCase):

    def _ajustar(self, cantidad, tipo=AjusteInventario.TIPO_ENTRADA,
                  motivo="Conteo físico", session=None, producto=None):
        s = session or self.session
        usuario = s.get(Usuario, self.user_id)
        return ajustar_stock(
            s, usuario, producto or self.prod, cantidad, tipo, motivo,
        )

    def test_rechaza_cantidades_invalidas(self):
        invalidas = (
            Decimal("0"), Decimal("-1"), Decimal("0.000"),
            Decimal("1.2345"), "0", "-2", "1.2345",
            "abc", None, True, "NaN", "Infinity",
        )
        for cantidad in invalidas:
            with self.subTest(cantidad=cantidad):
                with self.assertRaises(ValueError):
                    self._ajustar(cantidad)

        self.assertEqual(self.session.query(AjusteInventario).count(), 0)
        self.assertEqual(self._stock(), Decimal("10"))

    def test_rechaza_motivo_vacio(self):
        for motivo in ("", "   ", None):
            with self.assertRaises(ValueError):
                self._ajustar(Decimal("1"), motivo=motivo)

        self.assertEqual(self.session.query(AjusteInventario).count(), 0)
        self.assertEqual(self._stock(), Decimal("10"))

    def test_rechaza_producto_inactivo(self):
        self.prod.activo = False
        self.session.commit()

        with self.assertRaises(ValueError) as ctx:
            self._ajustar(Decimal("1"))

        self.assertIn("inactivo", str(ctx.exception).lower())
        self.assertEqual(self.session.query(AjusteInventario).count(), 0)
        self.assertEqual(self._stock(), Decimal("10"))

    def test_rechaza_salida_mayor_al_stock(self):
        with self.assertRaises(ValueError):
            self._ajustar(
                Decimal("11"), tipo=AjusteInventario.TIPO_SALIDA,
                motivo="Merma",
            )

        self.assertEqual(self.session.query(AjusteInventario).count(), 0)
        self.assertEqual(self._stock(), Decimal("10"))

    def test_ajustes_validos_con_fracciones(self):
        prod_kg = self._crear_fraccionable()
        a1 = self._ajustar(
            Decimal("2.500"), motivo="Reposición", producto=prod_kg,
        )
        self.session.commit()
        self.session.expire_all()
        self.assertEqual(
            self.session.get(Producto, prod_kg.id).stock_actual, Decimal("12.5")
        )
        self.assertEqual(a1.cantidad, Decimal("2.5"))

        a2 = self._ajustar(
            Decimal("1.250"), tipo=AjusteInventario.TIPO_SALIDA,
            motivo="Merma", producto=prod_kg,
        )
        self.session.commit()
        self.session.expire_all()
        self.assertEqual(
            self.session.get(Producto, prod_kg.id).stock_actual, Decimal("11.25")
        )
        self.assertEqual(a2.cantidad, Decimal("1.25"))

        self.assertEqual(self.session.query(AjusteInventario).count(), 2)

    def test_ajuste_rechaza_fraccion_en_producto_un(self):
        with self.assertRaises(ValueError) as ctx:
            self._ajustar(Decimal("1.5"), motivo="Conteo")
        self.assertIn("no admite cantidades fraccionarias", str(ctx.exception))
        self.assertEqual(self.session.query(AjusteInventario).count(), 0)
        self.assertEqual(self._stock(), Decimal("10"))

    def test_salida_con_stock_desactualizado_se_bloquea(self):
        """Una lectura vieja del producto no permite dejar stock negativo."""
        self.prod.stock_actual = Decimal("3")
        self.session.commit()

        s1 = self.Session()
        s2 = self.Session()
        try:
            p2 = s2.get(Producto, self.prod_id)
            s2.commit()
            self.assertEqual(p2.stock_actual, Decimal("3"))

            p1 = s1.get(Producto, self.prod_id)
            self._venta(
                [{"producto": p1, "cantidad": Decimal("3")}],
                session=s1,
            )
            s1.commit()
            self.assertEqual(self._stock(s1), Decimal("0"))

            # s2 aún cree que hay 3 unidades y pide una salida de 2.
            with self.assertRaises(ValueError) as ctx:
                ajustar_stock(
                    s2, s2.get(Usuario, self.user_id), p2,
                    Decimal("2"), AjusteInventario.TIPO_SALIDA, "Merma",
                )
            s2.rollback()
            self.assertIn("stock insuficiente", str(ctx.exception).lower())
        finally:
            s1.close()
            s2.close()

        self.assertEqual(self.session.query(AjusteInventario).count(), 0)
        self.assertEqual(self._stock(), Decimal("0"))


class ProductoDialogStockTest(TempDBTestCase):

    def test_desactivar_y_cambiar_stock_a_la_vez_sigue_funcionando(self):
        from ui.productos_widget import ProductoDialog

        dlg = ProductoDialog(self.session, self.prod, usuario=self.user)
        dlg.input_stock.setText("12")
        dlg.chk_activo.setChecked(False)

        with patch(
            "ui.productos_widget.QInputDialog.getText",
            return_value=("Conteo físico", True),
        ), patch("ui.productos_widget.QMessageBox.warning") as warn:
            dlg._guardar()

        self.assertEqual(dlg.result(), QDialog.Accepted)
        warn.assert_not_called()

        self.session.expire_all()
        prod = self.session.get(Producto, self.prod_id)
        self.assertEqual(prod.stock_actual, Decimal("12"))
        self.assertFalse(bool(prod.activo))
        self.assertEqual(self.session.query(AjusteInventario).count(), 1)
        dlg.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
