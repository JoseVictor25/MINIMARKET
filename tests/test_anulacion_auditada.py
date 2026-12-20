"""
tests/test_anulacion_auditada.py – Punto 3: anulación con auditoría.

Cubre:
  - Solo un administrador puede anular (permiso exigido en el servicio).
  - Motivo obligatorio y auditoría (quién, cuándo, motivo).
  - La observación original de la venta se conserva.
  - Stock revertido y bloqueo de ventas de cajas cerradas.
  - Migración idempotente de columnas nuevas con respaldo previo.
  - Flujo de la interfaz pidiendo motivo.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QMessageBox
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base, _migrar_esquema
import models  # noqa: F401
from models.caja import SesionCaja
from models.categoria import Categoria
from models.producto import Producto
from models.usuario import Usuario
from models.venta import Venta
from services.venta_service import (
    PermisoDenegadoError,
    VentaNoEditableError,
    anular_venta,
    registrar_venta,
)

_app = QApplication.instance() or QApplication([])


class AnulacionAuditadaTest(unittest.TestCase):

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
        self.session.add_all([self.admin, self.cajero, self.cat])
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
        self.caja = SesionCaja(
            usuario_id=self.cajero.id,
            turno="Mañana",
            estado=SesionCaja.ESTADO_ABIERTA,
        )
        self.caja.monto_inicial_bs = Decimal("0.00")
        self.session.add_all([self.prod, self.caja])
        self.session.commit()

        self.venta = registrar_venta(
            self.session,
            self.cajero,
            [{"producto": self.prod, "cantidad": Decimal("2")}],
            metodo_pago="mixto",
            observacion="Pago Mixto: QR Bs 5.00 + Efectivo Bs 15.00",
            sesion_caja_id=self.caja.id,
            monto_qr_bs=Decimal("5.00"),
            monto_efectivo_bs=Decimal("15.00"),
        )
        self.session.commit()
        self.venta_id = self.venta.id
        self.prod_id = self.prod.id

    def tearDown(self):
        self.session.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def _venta(self):
        self.session.expire_all()
        return self.session.get(Venta, self.venta_id)

    def _stock(self):
        self.session.expire_all()
        return self.session.get(Producto, self.prod_id).stock_actual

    def test_admin_anula_con_motivo_auditoria_y_stock_revertido(self):
        venta = self._venta()
        observacion_original = venta.observacion
        self.assertEqual(self._stock(), Decimal("8"))

        anular_venta(self.session, venta, self.admin, "Error de cobro")
        self.session.commit()

        venta = self._venta()
        self.assertEqual(venta.estado, Venta.ESTADO_ANULADA)
        self.assertEqual(venta.motivo_anulacion, "Error de cobro")
        self.assertEqual(venta.anulado_por_id, self.admin.id)
        self.assertIsNotNone(venta.fecha_anulacion)
        self.assertEqual(venta.observacion, observacion_original)
        self.assertNotIn("[ANULADA]", venta.observacion or "")
        self.assertEqual(self._stock(), Decimal("10"))

    def test_cajero_no_puede_anular(self):
        venta = self._venta()
        with self.assertRaises(PermisoDenegadoError):
            anular_venta(self.session, venta, self.cajero, "Intento")
        self.session.rollback()

        venta = self._venta()
        self.assertEqual(venta.estado, Venta.ESTADO_COMPLETADA)
        self.assertIsNone(venta.motivo_anulacion)
        self.assertEqual(self._stock(), Decimal("8"))

    def test_motivo_obligatorio(self):
        venta = self._venta()
        for motivo in ("", "   ", None):
            with self.assertRaises(ValueError):
                anular_venta(self.session, venta, self.admin, motivo)
        self.session.rollback()
        self.assertEqual(self._venta().estado, Venta.ESTADO_COMPLETADA)

    def test_no_se_anula_venta_de_caja_cerrada(self):
        self.caja.estado = SesionCaja.ESTADO_CERRADA
        self.session.commit()

        venta = self._venta()
        with self.assertRaises(VentaNoEditableError):
            anular_venta(self.session, venta, self.admin, "Tarde")
        self.session.rollback()

        self.assertEqual(self._venta().estado, Venta.ESTADO_COMPLETADA)
        self.assertEqual(self._stock(), Decimal("8"))

    def test_interfaz_pide_motivo_y_anula(self):
        from ui.ventas_widget import VentasWidget

        with patch("ui.ventas_widget.SessionLocal", self.Session):
            widget = VentasWidget(self.admin)

        venta = widget.session.get(Venta, self.venta_id)
        with patch.object(widget, "_get_venta_seleccionada", return_value=venta), \
             patch("ui.ventas_widget.QMessageBox.question", return_value=QMessageBox.Yes), \
             patch(
                 "ui.ventas_widget.QInputDialog.getText",
                 return_value=("Pedido cancelado", True),
             ) as pedir_motivo, \
             patch("ui.ventas_widget.QMessageBox.information") as informar:
            widget._anular()

        pedir_motivo.assert_called_once()
        informar.assert_called_once()
        self.assertEqual(self._venta().motivo_anulacion, "Pedido cancelado")
        self.assertEqual(self._venta().anulado_por_id, self.admin.id)
        self.assertEqual(self._stock(), Decimal("10"))
        widget.close()

    def test_interfaz_cancelar_motivo_no_anula(self):
        from ui.ventas_widget import VentasWidget

        with patch("ui.ventas_widget.SessionLocal", self.Session):
            widget = VentasWidget(self.admin)

        venta = widget.session.get(Venta, self.venta_id)
        with patch.object(widget, "_get_venta_seleccionada", return_value=venta), \
             patch("ui.ventas_widget.QMessageBox.question", return_value=QMessageBox.Yes), \
             patch(
                 "ui.ventas_widget.QInputDialog.getText",
                 return_value=("", False),
             ):
            widget._anular()

        self.assertEqual(self._venta().estado, Venta.ESTADO_COMPLETADA)
        self.assertEqual(self._stock(), Decimal("8"))
        widget.close()


class MigracionColumnasTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db_path = self.tmp_path / "vieja.db"
        self.backups = self.tmp_path / "respaldos"

    def tearDown(self):
        self.tmp.cleanup()

    def test_migracion_agrega_columnas_respalda_y_es_idempotente(self):
        con = sqlite3.connect(str(self.db_path))
        con.executescript(
            """
            CREATE TABLE usuarios (id INTEGER PRIMARY KEY, username VARCHAR(50));
            CREATE TABLE sesiones_caja (id INTEGER PRIMARY KEY);
            CREATE TABLE ventas (
                id INTEGER PRIMARY KEY,
                numero_transaccion INTEGER UNIQUE NOT NULL,
                fecha DATETIME,
                estado VARCHAR(20) NOT NULL,
                metodo_pago VARCHAR(30) NOT NULL,
                observacion VARCHAR(300),
                usuario_id INTEGER NOT NULL
            );
            INSERT INTO ventas (numero_transaccion, estado, metodo_pago, observacion, usuario_id)
            VALUES (1, 'completada', 'efectivo', 'Nota original', 1);
            """
        )
        con.commit()
        con.close()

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

            # El respaldo debe ser previo: conserva la fila y no tiene la columna nueva.
            copia = sqlite3.connect(str(respaldo))
            try:
                columnas_copia = [r[1] for r in copia.execute("PRAGMA table_info(ventas)")]
                self.assertNotIn("motivo_anulacion", columnas_copia)
                self.assertEqual(
                    copia.execute("SELECT observacion FROM ventas").fetchone(),
                    ("Nota original",),
                )
            finally:
                copia.close()

            con = sqlite3.connect(str(self.db_path))
            try:
                columnas = [r[1] for r in con.execute("PRAGMA table_info(ventas)")]
                for nueva in ("motivo_anulacion", "fecha_anulacion", "anulado_por_id"):
                    self.assertIn(nueva, columnas)
                self.assertEqual(
                    con.execute("SELECT observacion FROM ventas").fetchone(),
                    ("Nota original",),
                )
            finally:
                con.close()

            # Ejecutar dos veces sin error ni respaldo adicional.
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
