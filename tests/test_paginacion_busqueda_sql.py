"""Punto 8: listados y búsquedas en SQL con paginación fija y debounce."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QMessageBox
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import config
from database import Base
import models  # noqa: F401
from models.categoria import Categoria
from models.cliente import Cliente
from models.compra import Compra, DetalleCompra
from models.producto import Producto
from models.proveedor import Proveedor
from models.usuario import Usuario
from models.venta import DetalleVenta, Venta

_app = QApplication.instance() or QApplication([])


def _esperar_trabajo(widget, timeout: float = 15.0) -> None:
    """Procesa eventos hasta que la exportación en segundo plano termine."""
    inicio = time.monotonic()
    while widget._trabajo.activo:
        _app.processEvents()
        if time.monotonic() - inicio > timeout:
            raise AssertionError("La tarea en segundo plano no terminó a tiempo")
        time.sleep(0.01)
    _app.processEvents()


class PaginacionBaseTest(unittest.TestCase):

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
            username="admin", nombre_completo="Admin", rol="admin", activo=True,
        )
        self.admin.set_password("Clave123")
        self.categoria = Categoria(nombre="Pruebas", descripcion="")
        s.add_all([self.admin, self.categoria])
        s.flush()
        self.admin_id = self.admin.id
        self.categoria_id = self.categoria.id
        s.commit()
        s.close()

    def tearDown(self):
        self.engine.dispose()
        self.tmp.cleanup()

    def _admin(self):
        s = self.Session()
        try:
            return s.get(Usuario, self.admin_id)
        finally:
            s.close()

    def _crear_productos(self, cantidad: int, desde: int = 1) -> None:
        s = self.Session()
        s.add_all([
            Producto(
                codigo_barras=f"P{i:05d}",
                descripcion=f"Producto sintético {i}",
                unidad_medida="UN",
                _precio_compra_c=1000,
                _precio_venta_c=1234,
                _stock_actual_m=50_000,
                _stock_minimo_m=5_000,
                activo=True,
                categoria_id=self.categoria_id,
            )
            for i in range(desde, desde + cantidad)
        ])
        s.commit()
        s.close()


class VentasPaginacionTest(PaginacionBaseTest):

    def _crear_ventas(self) -> tuple[Decimal, int]:
        s = self.Session()
        cliente = Cliente(nit="900-BUSCADO", razon_social="Cliente Buscado")
        s.add(cliente)
        s.flush()
        base = datetime.now().replace(microsecond=0)
        total_num = 0
        for i in range(1, 208):
            anulada = i in (206, 207)
            venta = Venta(
                numero_transaccion=1000 + i,
                fecha=base + timedelta(minutes=i),
                estado=Venta.ESTADO_ANULADA if anulada else Venta.ESTADO_COMPLETADA,
                metodo_pago="efectivo",
                qr_confirmado=False,
                usuario_id=self.admin_id,
                cliente_id=cliente.id if i in (1, 2) else None,
            )
            s.add(venta)
            s.flush()
            cantidad_m = 1500 if i == 1 else 1000
            precio_c = 1234
            s.add(DetalleVenta(
                venta_id=venta.id,
                producto_id=1,
                _cantidad_m=cantidad_m,
                _precio_unitario_c=precio_c,
            ))
            if not anulada:
                total_num += cantidad_m * precio_c
        s.commit()
        s.close()
        return Decimal(total_num) / Decimal(100000), 207

    def test_paginacion_totales_sql_busqueda_y_exportacion(self):
        self._crear_productos(1)
        total_esperado, total_filas = self._crear_ventas()
        from ui.ventas_widget import VentasWidget

        with patch("ui.ventas_widget.SessionLocal", self.Session):
            w = VentasWidget(self._admin())
        w.combo_periodo.setCurrentIndex(0)  # Todos los registros

        self.assertEqual(config.PAGE_SIZE, 200)
        self.assertEqual(w.tabla.rowCount(), 200)
        self.assertEqual(w._total_registros, total_filas)
        self.assertEqual(w.lbl_conteo.text(), "1-200 de 207 | Pág. 1/2")
        self.assertFalse(w.btn_anterior.isEnabled())
        self.assertTrue(w.btn_siguiente.isEnabled())
        self.assertEqual(
            w.lbl_kpi_total.text(), f"{config.CURRENCY} {total_esperado:,.2f}"
        )
        self.assertEqual(w.lbl_kpi_cant.text(), "205 ventas")
        self.assertEqual(w.lbl_kpi_anul.text(), "2 anuladas")
        self.assertEqual(w._timer_busqueda.interval(), 300)
        self.assertTrue(w._timer_busqueda.isSingleShot())

        w._cambiar_pagina(1)
        self.assertEqual(w.tabla.rowCount(), 7)
        self.assertEqual(w._pagina_actual, 2)
        self.assertEqual(w.lbl_conteo.text(), "201-207 de 207 | Pág. 2/2")
        self.assertTrue(w.btn_anterior.isEnabled())
        self.assertFalse(w.btn_siguiente.isEnabled())

        # La búsqueda usa ilike en SQL y vuelve a la página 1 tras el debounce.
        w.input_buscar.setText("buscado")
        self.assertTrue(w._timer_busqueda.isActive())
        self.assertEqual(w._pagina_actual, 2)
        w._timer_busqueda.stop()
        w._buscar_ahora()
        self.assertEqual(w._pagina_actual, 1)
        self.assertEqual(w.tabla.rowCount(), 2)
        self.assertEqual(w.lbl_conteo.text(), "1-2 de 2 | Pág. 1/1")
        w.input_buscar.clear()
        w._timer_busqueda.stop()
        w._buscar_ahora()

        # Exportar incluye todo el filtro (207), no solo los 200 visibles.
        exportadas = []
        path = str(self.tmp_path / "ventas.xlsx")
        with patch(
            "ui.ventas_widget.QFileDialog.getSaveFileName",
            return_value=(path, ""),
        ), patch(
            "ui.ventas_widget.exportar_ventas_excel",
            side_effect=lambda lista, ruta, periodo: exportadas.extend(lista),
        ), patch(
            "ui.ventas_widget.QMessageBox.question",
            return_value=QMessageBox.No,
        ):
            w._exportar_excel()
            _esperar_trabajo(w)
        self.assertEqual(len(exportadas), total_filas)
        self.assertEqual(len(w._ventas_para_exportar()), total_filas)
        w.close()


class ComprasPaginacionTest(PaginacionBaseTest):

    def test_paginacion_totales_sql_busqueda_y_exportacion(self):
        self._crear_productos(1)
        s = self.Session()
        p1 = Proveedor(nit="800-1", razon_social="Proveedor Uno")
        p2 = Proveedor(nit="800-2", razon_social="Proveedor Dos")
        s.add_all([p1, p2])
        s.flush()
        base = datetime.now().replace(microsecond=0)
        total_num = 0
        for i in range(1, 210):
            anulada = i in (206, 207, 208, 209)
            compra = Compra(
                numero_factura=f"F-{i:04d}",
                fecha=base - timedelta(minutes=i),
                observacion=f"Compra {i}",
                estado=Compra.ESTADO_ANULADA if anulada else Compra.ESTADO_COMPLETADA,
                usuario_id=self.admin_id,
                proveedor_id=p1.id if i % 2 else p2.id,
            )
            s.add(compra)
            s.flush()
            cantidad_m = 1000 * ((i % 3) + 1)
            precio_c = 1000 + (i % 5) * 100
            s.add(DetalleCompra(
                compra_id=compra.id,
                producto_id=1,
                _cantidad_m=cantidad_m,
                _precio_unitario_c=precio_c,
            ))
            if not anulada:
                total_num += cantidad_m * precio_c
        s.commit()
        s.close()
        total_esperado = Decimal(total_num) / Decimal(100000)

        from ui.compras_widget import ComprasWidget

        with patch("ui.compras_widget.SessionLocal", self.Session):
            w = ComprasWidget(self._admin())
        w.combo_periodo.setCurrentIndex(0)  # Todos los registros

        self.assertEqual(w.tabla.rowCount(), 200)
        self.assertEqual(w._total_registros, 209)
        self.assertEqual(w.lbl_conteo.text(), "1-200 de 209 | Pág. 1/2")
        self.assertFalse(w.btn_anterior.isEnabled())
        self.assertTrue(w.btn_siguiente.isEnabled())
        self.assertEqual(
            w.lbl_kpi_total.text(), f"{config.CURRENCY} {total_esperado:,.2f}"
        )
        self.assertEqual(w.lbl_kpi_cant.text(), "209 compras")
        self.assertEqual(w.lbl_kpi_provs.text(), "2 proveedores")
        self.assertEqual(w._timer_busqueda.interval(), 300)
        self.assertTrue(w._timer_busqueda.isSingleShot())

        w._cambiar_pagina(1)
        self.assertEqual(w.tabla.rowCount(), 9)
        self.assertEqual(w.lbl_conteo.text(), "201-209 de 209 | Pág. 2/2")
        self.assertTrue(w.btn_anterior.isEnabled())
        self.assertFalse(w.btn_siguiente.isEnabled())

        w.input_buscar.setText("F-0001")
        self.assertTrue(w._timer_busqueda.isActive())
        self.assertEqual(w._pagina_actual, 2)
        w._timer_busqueda.stop()
        w._buscar_ahora()
        self.assertEqual(w._pagina_actual, 1)
        self.assertEqual(w.tabla.rowCount(), 1)
        self.assertEqual(w.lbl_conteo.text(), "1-1 de 1 | Pág. 1/1")
        w.input_buscar.clear()
        w._timer_busqueda.stop()
        w._buscar_ahora()

        self.assertEqual(len(w._compras_para_exportar()), 209)
        exportadas = []
        path = str(self.tmp_path / "compras.pdf")
        with patch(
            "ui.compras_widget.QFileDialog.getSaveFileName",
            return_value=(path, ""),
        ), patch(
            "ui.compras_widget.exportar_compras_pdf",
            side_effect=lambda lista, ruta, periodo: exportadas.extend(lista),
        ), patch(
            "ui.compras_widget.QMessageBox.question",
            return_value=QMessageBox.No,
        ):
            w._exportar_pdf()
            _esperar_trabajo(w)
        self.assertEqual(len(exportadas), 209)
        w.close()


class ProductosPaginacionTest(PaginacionBaseTest):

    def test_paginacion_busqueda_sql_y_botones(self):
        self._crear_productos(205)
        from ui.productos_widget import ProductosWidget

        with patch("ui.productos_widget.SessionLocal", self.Session):
            w = ProductosWidget(self._admin())

        self.assertEqual(w.tabla.rowCount(), 200)
        self.assertEqual(w._total_registros, 205)
        self.assertEqual(w.lbl_total_prods.text(), "1-200 de 205 | Pág. 1/2")
        self.assertFalse(w.btn_anterior.isEnabled())
        self.assertTrue(w.btn_siguiente.isEnabled())
        self.assertEqual(w._timer_busqueda.interval(), 300)
        self.assertTrue(w._timer_busqueda.isSingleShot())

        w._cambiar_pagina(1)
        self.assertEqual(w.tabla.rowCount(), 5)
        self.assertEqual(w.lbl_total_prods.text(), "201-205 de 205 | Pág. 2/2")
        self.assertTrue(w.btn_anterior.isEnabled())
        self.assertFalse(w.btn_siguiente.isEnabled())

        w.input_buscar.setText("P00005")
        self.assertTrue(w._timer_busqueda.isActive())
        self.assertEqual(w._pagina_actual, 2)
        w._timer_busqueda.stop()
        w._buscar_ahora()
        self.assertEqual(w._pagina_actual, 1)
        self.assertEqual(w.tabla.rowCount(), 1)
        self.assertEqual(w.lbl_total_prods.text(), "1-1 de 1 | Pág. 1/1")
        self.assertEqual(w.tabla.item(0, 0).text(), "P00005")
        w.close()


class BuscarProductoPaginacionTest(PaginacionBaseTest):

    def test_paginacion_solo_activos_y_busqueda(self):
        self._crear_productos(205)
        s = self.Session()
        s.add(Producto(
            codigo_barras="INACTIVO-999",
            descripcion="Producto inactivo",
            unidad_medida="UN",
            _precio_compra_c=100,
            _precio_venta_c=200,
            _stock_actual_m=1000,
            _stock_minimo_m=100,
            activo=False,
            categoria_id=self.categoria_id,
        ))
        s.commit()
        s.close()

        session = self.Session()
        from ui.pos_widget import BuscarProductoDialog

        d = BuscarProductoDialog(session)
        self.assertEqual(d.tabla.rowCount(), 200)
        self.assertEqual(d._total_registros, 205)
        self.assertEqual(d.lbl_conteo.text(), "1-200 de 205 | Pág. 1/2")
        self.assertTrue(d.btn_siguiente.isEnabled())

        d._cambiar_pagina(1)
        self.assertEqual(d.tabla.rowCount(), 5)
        self.assertEqual(d.lbl_conteo.text(), "201-205 de 205 | Pág. 2/2")
        self.assertFalse(d.btn_siguiente.isEnabled())

        d.input_buscar.setText("INACTIVO-999")
        self.assertTrue(d._timer_busqueda.isActive())
        d._timer_busqueda.stop()
        d._buscar_ahora()
        self.assertEqual(d._pagina_actual, 1)
        self.assertEqual(d.tabla.rowCount(), 0)
        self.assertEqual(d.lbl_conteo.text(), "0 de 0 | Pág. 1/1")

        d.input_buscar.setText("P00005")
        d._timer_busqueda.stop()
        d._buscar_ahora()
        self.assertEqual(d.tabla.rowCount(), 1)
        self.assertEqual(d.tabla.item(0, 0).text(), "P00005")
        d.close()
        session.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
