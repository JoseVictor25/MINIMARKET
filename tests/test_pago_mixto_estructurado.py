"""
tests/test_pago_mixto_estructurado.py – Punto 13: pago mixto estructurado.

Cubre:
  - Los montos de QR y efectivo se guardan en columnas propias (centavos).
  - El servicio y el diálogo de cobro bloquean un QR mayor al total.
  - Reportes y caja usan las columnas y no el texto de observación.
  - La migración desglosa una sola vez las ventas mixtas antiguas, con
    respaldo previo e idempotencia.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base, _migrar_esquema
import models  # noqa: F401
from models.categoria import Categoria
from models.producto import Producto
from models.usuario import Usuario
from models.venta import Venta
from services.caja_service import abrir_caja, obtener_resumen_caja
from services.reporte_service import obtener_desglose_metodos_pago
from services.venta_service import registrar_venta

_app = QApplication.instance() or QApplication([])


class PagoMixtoEstructuradoTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.engine = create_engine(
            f"sqlite:///{self.tmp_path / 'pago_mixto.db'}",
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
        self.cat = Categoria(nombre="Pruebas", descripcion="")
        self.session.add_all([self.admin, self.cat])
        self.session.flush()

        self.prod = Producto(
            codigo_barras="P001",
            descripcion="Producto",
            categoria_id=self.cat.id,
            unidad_medida="UN",
            precio_compra_bs=Decimal("10.00"),
            precio_venta_bs=Decimal("20.00"),
            stock_actual=Decimal("10"),
            stock_minimo=Decimal("1"),
            activo=True,
        )
        self.session.add(self.prod)
        self.session.flush()
        self.caja = abrir_caja(
            self.session, self.admin.id, turno="Mañana",
            monto_inicial_bs=Decimal("0.00"),
        )
        self.session.commit()
        self.prod_id = self.prod.id
        self.caja_id = self.caja.id

    def tearDown(self):
        self.session.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def _rango_hoy(self):
        hoy = datetime.now()
        inicio = hoy.replace(hour=0, minute=0, second=0, microsecond=0)
        return inicio, inicio + timedelta(days=1) - timedelta(seconds=1)

    def test_servicio_guarda_montos_y_reportes_ignoran_el_texto(self):
        venta = registrar_venta(
            self.session,
            self.admin,
            [{"producto": self.prod, "cantidad": Decimal("1")}],
            metodo_pago="mixto",
            # Texto engañoso: debe ignorarse porque hay columnas propias.
            observacion="Pago Mixto: QR Bs 999.00 + Efectivo Bs 0.00",
            sesion_caja_id=self.caja_id,
            monto_qr_bs=Decimal("7.50"),
            monto_efectivo_bs=Decimal("12.50"),
        )
        self.session.commit()
        self.session.refresh(venta)

        self.assertEqual(venta.total_bs, Decimal("20.00"))
        self.assertEqual(venta._monto_qr_c, 750)
        self.assertEqual(venta._monto_efectivo_c, 1250)
        self.assertEqual(venta.monto_qr_bs, Decimal("7.50"))
        self.assertEqual(venta.monto_efectivo_bs, Decimal("12.50"))

        inicio, fin = self._rango_hoy()
        pagos = {
            p["metodo"]: p
            for p in obtener_desglose_metodos_pago(self.session, inicio, fin)
        }
        self.assertEqual(pagos["qr"]["monto"], Decimal("7.50"))
        self.assertEqual(pagos["efectivo"]["monto"], Decimal("12.50"))
        self.assertEqual(pagos["qr"]["transacciones"], 1)
        self.assertEqual(pagos["efectivo"]["transacciones"], 1)

        resumen = obtener_resumen_caja(self.session, self.caja_id)
        self.assertEqual(resumen["ventas_qr"], Decimal("7.50"))
        self.assertEqual(resumen["ventas_efectivo"], Decimal("12.50"))
        self.assertEqual(resumen["total_ventas"], Decimal("20.00"))
        self.assertEqual(resumen["total_efectivo_esperado"], Decimal("12.50"))

    def test_servicio_bloquea_qr_mayor_al_total_y_validaciones(self):
        with self.assertRaises(ValueError):
            registrar_venta(
                self.session, self.admin,
                [{"producto": self.prod, "cantidad": Decimal("1")}],
                metodo_pago="mixto", sesion_caja_id=self.caja_id,
                monto_qr_bs=Decimal("20.01"), monto_efectivo_bs=Decimal("0.00"),
            )
        self.session.rollback()
        self.assertEqual(self.session.query(Venta).count(), 0)
        self.session.refresh(self.prod)
        self.assertEqual(self.prod.stock_actual, Decimal("10"))

        with self.assertRaises(ValueError):
            registrar_venta(
                self.session, self.admin,
                [{"producto": self.prod, "cantidad": Decimal("1")}],
                metodo_pago="mixto", sesion_caja_id=self.caja_id,
                monto_qr_bs=Decimal("5.00"), monto_efectivo_bs=Decimal("5.00"),
            )
        self.session.rollback()
        with self.assertRaises(ValueError):
            registrar_venta(
                self.session, self.admin,
                [{"producto": self.prod, "cantidad": Decimal("1")}],
                metodo_pago="mixto", sesion_caja_id=self.caja_id,
            )
        self.session.rollback()
        self.assertEqual(self.session.query(Venta).count(), 0)

    def test_dialogo_cobro_bloquea_qr_mayor_al_total(self):
        from ui.pos_widget import CobrarDialog

        prod = self.session.get(Producto, self.prod_id)
        dlg = CobrarDialog(
            total=Decimal("20.00"),
            session=self.session,
            items=[{"producto": prod, "cantidad": Decimal("1")}],
            usuario=self.admin,
            cliente=None,
            sesion_caja_id=self.caja_id,
        )
        try:
            dlg.metodo_pago = "mixto"
            dlg.input_mixto_qr.setText("25.00")
            dlg.input_mixto_efectivo.setText("0.00")
            dlg._actualizar_mixto()
            self.assertFalse(dlg.btn_confirmar.isEnabled())
            self.assertIn("supera", dlg.lbl_mixto_vuelto.text().lower())

            # Aunque se llame directo a _confirmar, no registra la venta.
            dlg.monto_qr = Decimal("25.00")
            dlg.monto_efectivo = Decimal("0.00")
            dlg.chk_mixto_qr_confirmado.setChecked(True)
            dlg._confirmar()
            self.assertFalse(dlg.venta_confirmada)
            self.assertIn("superar", dlg.lbl_error.text().lower())
            self.assertEqual(self.session.query(Venta).count(), 0)
        finally:
            dlg.close()


class MigracionPagoMixtoTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db_path = self.tmp_path / "legacy.db"
        self.backups = self.tmp_path / "respaldos"

    def tearDown(self):
        self.tmp.cleanup()

    def _crear_esquema_legacy(self):
        con = sqlite3.connect(str(self.db_path))
        con.executescript(
            """
            CREATE TABLE usuarios (
                id INTEGER PRIMARY KEY,
                username VARCHAR(50),
                password_hash VARCHAR(200),
                nombre_completo VARCHAR(100),
                rol VARCHAR(20),
                activo BOOLEAN NOT NULL DEFAULT 1
            );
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
            INSERT INTO ventas
                (id, numero_transaccion, fecha, estado, metodo_pago, observacion, usuario_id)
            VALUES
                (1, 1, '2026-01-10 10:00:00', 'completada', 'mixto',
                 'Pago Mixto: QR Bs 5.50 + Efectivo Bs 4.50', 1),
                (2, 2, '2026-01-10 11:00:00', 'completada', 'mixto',
                 'Pago mixto sin desglose', 1),
                (3, 3, '2026-01-10 12:00:00', 'completada', 'efectivo',
                 'Pago Mixto: QR Bs 1.00 + Efectivo Bs 19.00', 1);

            CREATE TABLE detalle_ventas (
                id INTEGER PRIMARY KEY,
                venta_id INTEGER NOT NULL,
                producto_id INTEGER NOT NULL,
                cantidad_m INTEGER NOT NULL,
                precio_unitario_c INTEGER NOT NULL
            );
            INSERT INTO detalle_ventas
                (id, venta_id, producto_id, cantidad_m, precio_unitario_c)
            VALUES
                (1, 1, 1, 1000, 1000),
                (2, 2, 1, 500, 1000),
                (3, 3, 1, 1000, 1000);
            """
        )
        con.commit()
        con.close()

    def test_migracion_desglosa_ventas_mixtas_una_sola_vez(self):
        self._crear_esquema_legacy()
        engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            stats = {}
            respaldo = _migrar_esquema(
                engine, db_path=self.db_path, backup_dir=self.backups,
                stats=stats,
            )
            self.assertIsNotNone(respaldo)
            self.assertTrue(Path(respaldo).exists())
            self.assertEqual(stats["ventas_mixtas_migradas"], 2)

            # El respaldo es previo: no tiene las columnas nuevas.
            copia = sqlite3.connect(str(respaldo))
            try:
                columnas_copia = [
                    r[1] for r in copia.execute("PRAGMA table_info(ventas)")
                ]
                self.assertNotIn("monto_qr_c", columnas_copia)
                self.assertNotIn("monto_efectivo_c", columnas_copia)
            finally:
                copia.close()

            con = sqlite3.connect(str(self.db_path))
            try:
                valores = con.execute(
                    "SELECT id, monto_qr_c, monto_efectivo_c "
                    "FROM ventas ORDER BY id"
                ).fetchall()
                self.assertEqual(valores, [
                    (1, 550, 450),
                    (2, 0, 500),
                    (3, None, None),
                ])
            finally:
                con.close()

            # Segunda ejecución: no cambia nada ni crea otro respaldo.
            respaldos_antes = list(self.backups.iterdir())
            stats2 = {}
            segundo = _migrar_esquema(
                engine, db_path=self.db_path, backup_dir=self.backups,
                stats=stats2,
            )
            self.assertIsNone(segundo)
            self.assertEqual(stats2["ventas_mixtas_migradas"], 0)
            self.assertEqual(list(self.backups.iterdir()), respaldos_antes)

            con = sqlite3.connect(str(self.db_path))
            try:
                self.assertEqual(
                    con.execute(
                        "SELECT id, monto_qr_c, monto_efectivo_c "
                        "FROM ventas ORDER BY id"
                    ).fetchall(),
                    valores,
                )
            finally:
                con.close()
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main(verbosity=2)
