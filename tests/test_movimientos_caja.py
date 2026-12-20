"""
tests/test_movimientos_caja.py – Punto 14: movimientos de caja.

Cubre:
  - Retiros, gastos y pagos a proveedores en efectivo se registran por sesión.
  - Todos reducen el efectivo esperado al cerrar y se listan por fecha.
  - Validaciones: tipo, monto positivo, descripción, propietario y caja abierta.
  - Al cerrar se guarda una copia del resumen y reimprimir el arqueo no cambia
    sus cifras aunque cambien los datos subyacentes.
  - Migración idempotente con respaldo previo de columna y tabla nuevas.
  - El diálogo registra movimientos y la tarjeta de caja los muestra.
"""
from __future__ import annotations

import base64
import os
import re
import sqlite3
import sys
import tempfile
import unittest
import zlib
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QLabel
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from database import Base, _migrar_esquema
import models  # noqa: F401
from models.caja import MovimientoCaja, SesionCaja
from models.categoria import Categoria
from models.producto import Producto
from models.usuario import Usuario
from models.venta import Venta
from services.caja_service import (
    CajaNoAutorizadaError,
    abrir_caja,
    cerrar_caja,
    construir_layout_arqueo,
    generar_ticket_arqueo_pdf,
    listar_movimientos_caja,
    obtener_resumen_caja,
    registrar_movimiento_caja,
)
from services.venta_service import registrar_venta

_app = QApplication.instance() or QApplication([])


def _texto_pdf(data: bytes) -> str:
    """Extrae el texto de los streams comprimidos de ReportLab."""
    fragmentos = []
    for match in re.finditer(rb"stream\r?\n(.*?)endstream", data, re.S):
        contenido = match.group(1).strip()
        try:
            raw = base64.a85decode(contenido, adobe=True)
            fragmentos.append(zlib.decompress(raw).decode("latin-1", errors="replace"))
        except Exception:
            continue
    return "\n".join(fragmentos)


class MovimientosCajaTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.engine = create_engine(
            f"sqlite:///{self.tmp_path / 'caja.db'}",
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
            username="cajero", nombre_completo="Cajero Uno", rol="cajero", activo=True,
        )
        self.cajero.set_password("Clave123")
        self.otro = Usuario(
            username="otro", nombre_completo="Otro Cajero", rol="cajero", activo=True,
        )
        self.otro.set_password("Clave123")
        self.cat = Categoria(nombre="Pruebas", descripcion="")
        self.session.add_all([self.admin, self.cajero, self.otro, self.cat])
        self.session.flush()

        self.prod = Producto(
            codigo_barras="P001",
            descripcion="Producto",
            categoria_id=self.cat.id,
            unidad_medida="UN",
            precio_compra_bs=Decimal("10.00"),
            precio_venta_bs=Decimal("20.00"),
            stock_actual=Decimal("20"),
            stock_minimo=Decimal("1"),
            activo=True,
        )
        self.session.add(self.prod)
        self.session.flush()
        self.caja = abrir_caja(
            self.session, self.cajero.id, turno="Mañana",
            monto_inicial_bs=Decimal("50.00"),
        )
        self.session.commit()
        self.caja_id = self.caja.id
        self.cajero_id = self.cajero.id
        self.prod_id = self.prod.id

    def tearDown(self):
        self.session.close()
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

    def _vender_efectivo(self, cantidad=Decimal("1")):
        venta = registrar_venta(
            self.session,
            self.cajero,
            [{"producto": self.prod, "cantidad": cantidad}],
            metodo_pago="efectivo",
            sesion_caja_id=self.caja_id,
        )
        self.session.flush()
        return venta

    def test_movimientos_reducen_efectivo_esperado_y_se_listan(self):
        self._vender_efectivo(Decimal("1"))  # 20.00 en efectivo
        base = datetime(2026, 5, 1, 9, 0, 0)
        registrar_movimiento_caja(
            self.session, self.caja_id, self.cajero_id, "retiro",
            Decimal("10.50"), "Retiro para cambio", fecha=base,
        )
        registrar_movimiento_caja(
            self.session, self.caja_id, self.cajero_id, "gasto",
            Decimal("5.25"), "Pago de luz", fecha=base + timedelta(minutes=1),
        )
        registrar_movimiento_caja(
            self.session, self.caja_id, self.cajero_id, "pago_proveedor",
            Decimal("15.00"), "Factura A-1", fecha=base + timedelta(minutes=2),
        )
        self.session.commit()

        resumen = obtener_resumen_caja(self.session, self.caja_id)
        self.assertEqual(resumen["base_inicial"], Decimal("50.00"))
        self.assertEqual(resumen["ventas_efectivo"], Decimal("20.00"))
        self.assertEqual(resumen["retiros_efectivo"], Decimal("10.50"))
        self.assertEqual(resumen["gastos_efectivo"], Decimal("5.25"))
        self.assertEqual(resumen["pagos_proveedores_efectivo"], Decimal("15.00"))
        self.assertEqual(resumen["total_egresos_efectivo"], Decimal("30.75"))
        self.assertEqual(resumen["total_efectivo_esperado"], Decimal("39.25"))
        self.assertEqual(resumen["cantidad_movimientos"], 3)

        movimientos = listar_movimientos_caja(self.session, self.caja_id)
        self.assertEqual([m.tipo for m in movimientos], [
            "retiro", "gasto", "pago_proveedor",
        ])
        self.assertEqual([m.monto_bs for m in movimientos], [
            Decimal("10.50"), Decimal("5.25"), Decimal("15.00"),
        ])
        self.assertEqual(movimientos[2].descripcion, "Factura A-1")
        self.assertEqual(movimientos[0].tipo_etiqueta, "Retiro de efectivo")

    def test_validaciones_de_movimientos(self):
        with self.assertRaises(CajaNoAutorizadaError):
            registrar_movimiento_caja(
                self.session, self.caja_id, self.otro.id, "retiro",
                Decimal("1.00"), "Ajeno",
            )
        self.session.rollback()

        for tipo in ("", "otro", None):
            with self.assertRaises(ValueError):
                registrar_movimiento_caja(
                    self.session, self.caja_id, self.cajero_id, tipo,
                    Decimal("1.00"), "Desc",
                )
        for monto in (
            Decimal("0"), Decimal("-1"), "abc", "NaN", "Infinity", None,
        ):
            with self.assertRaises(ValueError):
                registrar_movimiento_caja(
                    self.session, self.caja_id, self.cajero_id, "gasto",
                    monto, "Desc",
                )
        for desc in ("", "   ", None, "x" * 301):
            with self.assertRaises(ValueError):
                registrar_movimiento_caja(
                    self.session, self.caja_id, self.cajero_id, "retiro",
                    Decimal("1.00"), desc,
                )
        self.assertEqual(self.session.query(MovimientoCaja).count(), 0)

        cerrar_caja(
            self.session, self.caja_id, Decimal("50.00"),
            usuario_id=self.cajero_id,
        )
        self.session.commit()
        with self.assertRaises(ValueError):
            registrar_movimiento_caja(
                self.session, self.caja_id, self.cajero_id, "gasto",
                Decimal("1.00"), "Caja cerrada",
            )
        self.session.rollback()
        self.assertEqual(self.session.query(MovimientoCaja).count(), 0)

    def test_cierre_guarda_resumen_y_reimprimir_no_cambia_cifras(self):
        self._vender_efectivo(Decimal("2"))  # 40.00
        registrar_movimiento_caja(
            self.session, self.caja_id, self.cajero_id, "retiro",
            Decimal("10.00"), "Retiro",
        )
        registrar_movimiento_caja(
            self.session, self.caja_id, self.cajero_id, "gasto",
            Decimal("5.00"), "Gasto",
        )
        registrar_movimiento_caja(
            self.session, self.caja_id, self.cajero_id, "pago_proveedor",
            Decimal("15.00"), "Pago proveedor",
        )
        self.session.flush()

        sesion_cerrada, resumen_cierre = cerrar_caja(
            self.session, self.caja_id, Decimal("60.00"),
            observacion="Cuadrada", usuario_id=self.cajero_id,
        )
        self.session.commit()
        self.assertIsNotNone(sesion_cerrada._resumen_cierre_json)
        self.assertEqual(sesion_cerrada.diferencia_bs, Decimal("0.00"))
        self.assertEqual(
            resumen_cierre["total_efectivo_esperado"], Decimal("60.00")
        )
        self.assertEqual(
            resumen_cierre["estado"], SesionCaja.ESTADO_CERRADA
        )
        self.assertIsNotNone(resumen_cierre["fecha_cierre"])

        pdf1 = self.tmp_path / "arqueo1.pdf"
        generar_ticket_arqueo_pdf(self.session, self.caja_id, destino=pdf1)
        texto1 = _texto_pdf(pdf1.read_bytes())
        self.assertIn("60.00", texto1)
        self.assertIn("Retiros", texto1)

        # Alterar datos subyacentes después del cierre no debe afectar el arqueo.
        self.session.execute(text(
            "UPDATE ventas SET estado = 'anulada' WHERE sesion_caja_id = :caja"
        ), {"caja": self.caja_id})
        self.session.execute(text(
            "UPDATE movimientos_caja SET monto_c = 99999 "
            "WHERE sesion_caja_id = :caja"
        ), {"caja": self.caja_id})
        self.session.commit()
        self.session.expire_all()

        resumen_reimpreso = obtener_resumen_caja(self.session, self.caja_id)
        self.assertEqual(resumen_reimpreso["ventas_efectivo"], Decimal("40.00"))
        self.assertEqual(resumen_reimpreso["retiros_efectivo"], Decimal("10.00"))
        self.assertEqual(resumen_reimpreso["total_egresos_efectivo"], Decimal("30.00"))
        self.assertEqual(
            resumen_reimpreso["total_efectivo_esperado"], Decimal("60.00")
        )
        self.assertEqual(
            resumen_reimpreso["fecha_cierre"], resumen_cierre["fecha_cierre"]
        )

        layout = construir_layout_arqueo(self.session, self.caja_id)
        valores = {
            op["lineas"][0]: op["value"]
            for op in layout.ops if op.get("tipo") == "fila"
        }
        self.assertEqual(valores["Efectivo Esperado:"], "Bs 60.00")
        self.assertEqual(valores["(-) Retiros de Efectivo:"], "Bs 10.00")
        self.assertEqual(valores["(-) Pagos a Proveedores:"], "Bs 15.00")

        pdf2 = self.tmp_path / "arqueo2.pdf"
        generar_ticket_arqueo_pdf(self.session, self.caja_id, destino=pdf2)
        texto2 = _texto_pdf(pdf2.read_bytes())
        self.assertIn("60.00", texto2)
        self.assertNotIn("999.99", texto2)

    def test_dialogo_registra_y_tarjeta_muestra_salidas(self):
        from ui.caja_dialog import MovimientosCajaDialog
        from ui.caja_widget import CajaWidget

        cajero = self.session.get(Usuario, self.cajero_id)
        with patch("ui.caja_dialog.get_session", self.fake_get_session):
            dlg = MovimientosCajaDialog(self.caja_id, cajero)
            try:
                idx = dlg.combo_tipo.findData("pago_proveedor")
                self.assertGreaterEqual(idx, 0)
                dlg.combo_tipo.setCurrentIndex(idx)
                dlg.input_monto.setText("12.34")
                dlg.input_descripcion.setText("Factura 99")
                dlg._registrar()

                self.assertTrue(dlg.actualizado)
                self.assertEqual(dlg.tabla.rowCount(), 1)
                self.assertEqual(dlg.tabla.item(0, 1).text(), "Pago a proveedor en efectivo")
                self.assertEqual(dlg.tabla.item(0, 3).text(), "12.34")
                self.assertIn("registrado", dlg.lbl_estado.text().lower())

                dlg.input_monto.setText("abc")
                dlg.input_descripcion.setText("Otra")
                dlg._registrar()
                self.assertEqual(dlg.tabla.rowCount(), 1)
                self.assertIn("monto", dlg.lbl_estado.text().lower())
            finally:
                dlg.close()

        mov = self.session.query(MovimientoCaja).one()
        self.assertEqual(mov.monto_bs, Decimal("12.34"))

        with patch("ui.caja_widget.get_session", self.fake_get_session):
            widget = CajaWidget(cajero)
            try:
                textos = [lbl.text() for lbl in widget.card_actual.findChildren(QLabel)]
                self.assertTrue(any(
                    "Salidas de efectivo" in t and "12.34" in t for t in textos
                ))
                self.assertTrue(any(
                    "37.66" in t for t in textos
                ))
            finally:
                widget.close()


class MigracionMovimientosCajaTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db_path = self.tmp_path / "legacy.db"
        self.backups = self.tmp_path / "respaldos"

    def tearDown(self):
        self.tmp.cleanup()

    def _crear_legacy(self):
        con = sqlite3.connect(str(self.db_path))
        con.executescript(
            """
            CREATE TABLE usuarios (
                id INTEGER PRIMARY KEY,
                username VARCHAR(50)
            );
            CREATE TABLE sesiones_caja (
                id INTEGER PRIMARY KEY,
                fecha_apertura DATETIME,
                fecha_cierre DATETIME,
                turno VARCHAR(50) NOT NULL,
                estado VARCHAR(20) NOT NULL,
                monto_inicial_c INTEGER NOT NULL DEFAULT 0,
                monto_final_efectivo_c INTEGER,
                diferencia_c INTEGER,
                observacion VARCHAR(300),
                usuario_id INTEGER NOT NULL
            );
            INSERT INTO usuarios (id, username) VALUES (1, 'cajero');
            INSERT INTO sesiones_caja
                (id, fecha_apertura, turno, estado, monto_inicial_c, usuario_id)
            VALUES (1, '2026-01-10 08:00:00', 'Mañana', 'cerrada', 5000, 1);
            """
        )
        con.commit()
        con.close()

    def test_migracion_agrega_columna_y_tabla_con_respaldo_idempotente(self):
        self._crear_legacy()
        engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            respaldo = _migrar_esquema(
                engine, db_path=self.db_path, backup_dir=self.backups,
            )
            self.assertIsNotNone(respaldo)
            self.assertTrue(Path(respaldo).exists())

            copia = sqlite3.connect(str(respaldo))
            try:
                columnas_copia = [
                    r[1] for r in copia.execute("PRAGMA table_info(sesiones_caja)")
                ]
                self.assertNotIn("resumen_cierre_json", columnas_copia)
                self.assertIsNone(copia.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name='movimientos_caja'"
                ).fetchone())
            finally:
                copia.close()

            con = sqlite3.connect(str(self.db_path))
            try:
                columnas = [
                    r[1] for r in con.execute("PRAGMA table_info(sesiones_caja)")
                ]
                self.assertIn("resumen_cierre_json", columnas)
                tablas = {
                    r[0] for r in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                self.assertIn("movimientos_caja", tablas)
                columnas_mov = [
                    r[1] for r in con.execute("PRAGMA table_info(movimientos_caja)")
                ]
                for nombre in (
                    "sesion_caja_id", "usuario_id", "tipo", "monto_c",
                    "descripcion", "fecha",
                ):
                    self.assertIn(nombre, columnas_mov)
                indices = {
                    r[0] for r in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    )
                }
                self.assertIn("ix_movimientos_caja_sesion_caja_id", indices)
                self.assertEqual(
                    con.execute(
                        "SELECT resumen_cierre_json FROM sesiones_caja WHERE id=1"
                    ).fetchone(),
                    (None,),
                )
            finally:
                con.close()

            respaldos_antes = list(self.backups.iterdir())
            segundo = _migrar_esquema(
                engine, db_path=self.db_path, backup_dir=self.backups,
            )
            self.assertIsNone(segundo)
            self.assertEqual(list(self.backups.iterdir()), respaldos_antes)
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main(verbosity=2)
