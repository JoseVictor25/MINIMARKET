"""
tests/test_compras_seguras.py – Punto 4: compras validadas y anulables.

Cubre:
  - Validación de cantidad, precio, lista vacía y factura repetida por proveedor
    en el servicio (no solo en la pantalla).
  - Eliminación del usuario de respaldo en la pantalla de compra.
  - Anulación de compra con auditoría y reversión de stock.
  - Migración con índice único, respaldo previo y detección de duplicados.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QMessageBox
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base, _migrar_esquema
import models  # noqa: F401
from models.categoria import Categoria
from models.compra import Compra
from models.producto import Producto
from models.proveedor import Proveedor
from models.usuario import Usuario
from services.compra_service import (
    PermisoDenegadoError,
    anular_compra,
    registrar_compra,
)

_app = QApplication.instance() or QApplication([])


class ComprasSegurasTest(unittest.TestCase):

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

        self.admin = Usuario(
            username="admin", nombre_completo="Admin", rol="admin", activo=True,
        )
        self.admin.set_password("Clave123")
        self.cajero = Usuario(
            username="cajero", nombre_completo="Cajero", rol="cajero", activo=True,
        )
        self.cajero.set_password("Clave123")
        self.cat = Categoria(nombre="Pruebas", descripcion="Pruebas")
        self.prov = Proveedor(nit="123", razon_social="Proveedor Uno")
        self.prov2 = Proveedor(nit="456", razon_social="Proveedor Dos")
        self.session.add_all([self.admin, self.cajero, self.cat, self.prov, self.prov2])
        self.session.flush()

        self.prod = Producto(
            codigo_barras="P001",
            descripcion="Producto",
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

    def tearDown(self):
        self.session.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def _stock(self):
        self.session.expire_all()
        return self.session.get(Producto, self.prod_id).stock_actual

    def _item(self, cantidad="5", precio="8.50"):
        return [{
            "producto": self.prod,
            "cantidad": Decimal(cantidad),
            "precio_unitario_bs": Decimal(precio),
        }]

    def test_registra_compra_valida(self):
        compra = registrar_compra(
            self.session, self.admin, self.prov, "F-001", self._item(),
        )
        self.session.commit()

        self.assertEqual(compra.estado, Compra.ESTADO_COMPLETADA)
        self.assertEqual(self._stock(), Decimal("15"))
        self.session.refresh(self.prod)
        self.assertEqual(self.prod.precio_compra_bs, Decimal("8.50"))

    def test_cantidad_invalida_se_rechaza_en_servicio(self):
        for cantidad in ("0", "-1", "1.2345"):
            with self.assertRaises(ValueError):
                registrar_compra(
                    self.session, self.admin, self.prov, "F-001",
                    self._item(cantidad=cantidad),
                )
        self.session.rollback()
        self.assertEqual(self.session.query(Compra).count(), 0)
        self.assertEqual(self._stock(), Decimal("10"))

    def test_precio_invalido_se_rechaza_en_servicio(self):
        for precio in ("0", "-2", "1.234"):
            with self.assertRaises(ValueError):
                registrar_compra(
                    self.session, self.admin, self.prov, "F-001",
                    self._item(precio=precio),
                )
        self.session.rollback()
        self.assertEqual(self.session.query(Compra).count(), 0)
        self.assertEqual(self._stock(), Decimal("10"))

    def test_lista_vacia_y_sin_usuario_se_rechazan(self):
        with self.assertRaises(ValueError):
            registrar_compra(self.session, self.admin, self.prov, "F-001", [])
        with self.assertRaises(ValueError):
            registrar_compra(self.session, None, self.prov, "F-001", self._item())
        self.assertEqual(self.session.query(Compra).count(), 0)

    def test_factura_repetida_mismo_proveedor_se_rechaza(self):
        registrar_compra(self.session, self.admin, self.prov, "F-001", self._item())
        self.session.commit()

        with self.assertRaises(ValueError):
            registrar_compra(self.session, self.admin, self.prov, "F-001", self._item())
        self.session.rollback()
        self.assertEqual(self.session.query(Compra).count(), 1)
        self.assertEqual(self._stock(), Decimal("15"))

        # La misma factura de otro proveedor sí se permite.
        registrar_compra(self.session, self.admin, self.prov2, "F-001", self._item())
        self.session.commit()
        self.assertEqual(self.session.query(Compra).count(), 2)

    def test_anular_compra_revierte_stock_y_audita(self):
        compra = registrar_compra(
            self.session, self.admin, self.prov, "F-001", self._item(),
            observacion="Compra de reposición",
        )
        self.session.commit()
        compra_id = compra.id
        self.assertEqual(self._stock(), Decimal("15"))

        anular_compra(self.session, compra, self.admin, "Factura equivocada")
        self.session.commit()

        self.session.expire_all()
        compra = self.session.get(Compra, compra_id)
        self.assertEqual(compra.estado, Compra.ESTADO_ANULADA)
        self.assertEqual(compra.motivo_anulacion, "Factura equivocada")
        self.assertEqual(compra.anulado_por_id, self.admin.id)
        self.assertIsNotNone(compra.fecha_anulacion)
        self.assertEqual(compra.observacion, "Compra de reposición")
        self.assertEqual(self._stock(), Decimal("10"))

        with self.assertRaises(ValueError):
            anular_compra(self.session, compra, self.admin, "Otra vez")

    def test_cajero_no_puede_anular_compra(self):
        compra = registrar_compra(self.session, self.admin, self.prov, "F-001", self._item())
        self.session.commit()
        with self.assertRaises(PermisoDenegadoError):
            anular_compra(self.session, compra, self.cajero, "Intento")
        self.session.rollback()
        self.assertEqual(compra.estado, Compra.ESTADO_COMPLETADA)
        self.assertEqual(self._stock(), Decimal("15"))

    def test_motivo_obligatorio_en_anulacion(self):
        compra = registrar_compra(self.session, self.admin, self.prov, "F-001", self._item())
        self.session.commit()
        with self.assertRaises(ValueError):
            anular_compra(self.session, compra, self.admin, "  ")
        self.session.rollback()
        self.assertEqual(compra.estado, Compra.ESTADO_COMPLETADA)

    def test_no_anula_si_stock_insuficiente_para_revertir(self):
        compra = registrar_compra(self.session, self.admin, self.prov, "F-001", self._item())
        self.session.commit()
        # Simular que parte del stock comprado ya se vendió.
        self.prod.stock_actual = Decimal("2")
        self.session.commit()

        with self.assertRaises(ValueError):
            anular_compra(self.session, compra, self.admin, "Devolución")
        self.session.rollback()
        self.assertEqual(self._stock(), Decimal("2"))
        self.assertEqual(compra.estado, Compra.ESTADO_COMPLETADA)

    def test_pantalla_no_usa_usuario_de_respaldo(self):
        from ui.compras_widget import NuevaCompraDialog

        dlg = NuevaCompraDialog(usuario=None, session=self.session)
        dlg.input_factura.setText("UI-001")
        dlg.combo_prov.setCurrentIndex(dlg.combo_prov.findData(self.prov.id))
        dlg._items = [{
            "producto": self.prod,
            "cantidad": Decimal("1"),
            "precio_unitario_bs": Decimal("5.00"),
        }]

        with patch("ui.compras_widget.QMessageBox.warning") as warn:
            dlg._guardar()

        self.assertTrue(warn.called)
        self.assertIn("usuario autenticado", warn.call_args[0][2].lower())
        self.session.expire_all()
        self.assertEqual(self.session.query(Compra).count(), 0)
        self.assertEqual(self._stock(), Decimal("10"))
        dlg.close()

    def test_interfaz_anula_compra_con_motivo(self):
        from ui.compras_widget import ComprasWidget

        compra = registrar_compra(self.session, self.admin, self.prov, "F-UI", self._item())
        self.session.commit()
        compra_id = compra.id

        with patch("ui.compras_widget.SessionLocal", self.Session):
            widget = ComprasWidget(self.admin)

        compra_widget = widget.session.get(Compra, compra_id)
        with patch.object(widget, "_get_compra_seleccionada", return_value=compra_widget), \
             patch("ui.compras_widget.QMessageBox.question", return_value=QMessageBox.Yes), \
             patch(
                 "ui.compras_widget.QInputDialog.getText",
                 return_value=("Pedido duplicado", True),
             ) as pedir_motivo, \
             patch("ui.compras_widget.QMessageBox.information") as informar:
            widget._anular_compra()

        pedir_motivo.assert_called_once()
        informar.assert_called_once()
        self.session.expire_all()
        self.assertEqual(
            self.session.get(Compra, compra_id).motivo_anulacion,
            "Pedido duplicado",
        )
        self.assertEqual(self._stock(), Decimal("10"))
        widget.close()


class MigracionComprasTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db_path = self.tmp_path / "vieja.db"
        self.backups = self.tmp_path / "respaldos"

    def tearDown(self):
        self.tmp.cleanup()

    def _crear_esquema_viejo(self, con_duplicado: bool):
        con = sqlite3.connect(str(self.db_path))
        con.executescript(
            """
            CREATE TABLE usuarios (id INTEGER PRIMARY KEY, username VARCHAR(50));
            CREATE TABLE proveedores (id INTEGER PRIMARY KEY, nit VARCHAR(20));
            CREATE TABLE compras (
                id INTEGER PRIMARY KEY,
                numero_factura VARCHAR(50) NOT NULL,
                fecha DATETIME,
                observacion VARCHAR(300),
                usuario_id INTEGER NOT NULL,
                proveedor_id INTEGER NOT NULL
            );
            INSERT INTO compras (numero_factura, usuario_id, proveedor_id, observacion)
            VALUES ('F-001', 1, 1, 'Original');
            """
        )
        if con_duplicado:
            con.execute(
                "INSERT INTO compras (numero_factura, usuario_id, proveedor_id) "
                "VALUES ('F-001', 1, 1)"
            )
        con.commit()
        con.close()

    def test_detecta_duplicados_sin_modificar_datos(self):
        self._crear_esquema_viejo(con_duplicado=True)
        engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            with self.assertRaises(RuntimeError) as ctx:
                _migrar_esquema(engine, db_path=self.db_path, backup_dir=self.backups)
            self.assertIn("duplicadas", str(ctx.exception).lower())
            con = sqlite3.connect(str(self.db_path))
            try:
                columnas = [r[1] for r in con.execute("PRAGMA table_info(compras)")]
                self.assertNotIn("estado", columnas)
                self.assertEqual(con.execute("SELECT COUNT(*) FROM compras").fetchone(), (2,))
                indice = con.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' "
                    "AND name='uq_compras_proveedor_factura'"
                ).fetchone()
                self.assertIsNone(indice)
            finally:
                con.close()
        finally:
            engine.dispose()

    def test_migracion_crea_columnas_indice_unico_y_respaldo(self):
        self._crear_esquema_viejo(con_duplicado=False)
        engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            respaldo = _migrar_esquema(
                engine, db_path=self.db_path, backup_dir=self.backups,
            )
            self.assertIsNotNone(respaldo)
            self.assertTrue(respaldo.exists())

            # Respaldo previo: la tabla vieja no tenía estado.
            copia = sqlite3.connect(str(respaldo))
            try:
                columnas_copia = [r[1] for r in copia.execute("PRAGMA table_info(compras)")]
                self.assertNotIn("estado", columnas_copia)
            finally:
                copia.close()

            con = sqlite3.connect(str(self.db_path))
            try:
                columnas = [r[1] for r in con.execute("PRAGMA table_info(compras)")]
                for nueva in ("estado", "motivo_anulacion", "fecha_anulacion", "anulado_por_id"):
                    self.assertIn(nueva, columnas)
                self.assertEqual(
                    con.execute("SELECT estado, observacion FROM compras").fetchone(),
                    ("completada", "Original"),
                )
                # El índice único impide duplicar factura del mismo proveedor.
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute(
                        "INSERT INTO compras (numero_factura, usuario_id, proveedor_id) "
                        "VALUES ('F-001', 1, 1)"
                    )
            finally:
                con.close()

            respaldos_antes = list(self.backups.iterdir())
            segundo = _migrar_esquema(
                engine, db_path=self.db_path, backup_dir=self.backups,
            )
            self.assertIsNone(segundo)
            self.assertEqual(len(list(self.backups.iterdir())), len(respaldos_antes))
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main(verbosity=2)
