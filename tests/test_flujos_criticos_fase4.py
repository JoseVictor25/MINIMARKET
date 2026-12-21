"""
Punto 17: pruebas de los flujos críticos que faltaban.

Cubre:
  - Venta confirmada: el total del ticket, el reporte y la caja coinciden.
  - Anulación: revierte stock y saca la venta de reportes y caja.
  - Respaldo después de ventas recientes: al abrir el respaldo como base
    contiene las últimas ventas y sus detalles.
  - Migración de esquema sobre base antigua: respaldo previo, datos
    preservados e idempotencia al ejecutarla dos veces.
  - Prueba de carga con 50.000 ventas y 20.000 productos, marcada como lenta
    y activada solo con MINIMARKET_PRUEBA_CARGA=1.

Todas las pruebas usan bases SQLite temporales; nunca la base real.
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

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base, _migrar_esquema
import models  # noqa: F401
from models.categoria import Categoria
from models.producto import Producto
from models.usuario import Usuario
from models.venta import Venta
from services.caja_service import abrir_caja, obtener_resumen_caja
from services.reporte_service import obtener_metricas_generales
from services.ticket_service import construir_layout_ticket, generar_ticket_pdf
from services.venta_service import anular_venta, registrar_venta


class FlujosCriticosTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db_path = self.tmp_path / "flujos.db"
        self.engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine, autoflush=False, autocommit=False,
            expire_on_commit=False,
        )
        self.session = self.Session()

        self.admin = Usuario(
            username="admin", nombre_completo="Administrador",
            rol="admin", activo=True,
        )
        self.admin.set_password("Clave123")
        self.cat = Categoria(nombre="Pruebas", descripcion="")
        self.session.add_all([self.admin, self.cat])
        self.session.flush()

        self.prod_kg = Producto(
            codigo_barras="P001",
            descripcion="Arroz a granel",
            categoria_id=self.cat.id,
            unidad_medida="KG",
            precio_compra_bs=Decimal("7.00"),
            precio_venta_bs=Decimal("12.34"),
            stock_actual=Decimal("10"),
            stock_minimo=Decimal("1"),
            activo=True,
        )
        self.prod_un = Producto(
            codigo_barras="P002",
            descripcion="Galleta",
            categoria_id=self.cat.id,
            unidad_medida="UN",
            precio_compra_bs=Decimal("0.40"),
            precio_venta_bs=Decimal("0.99"),
            stock_actual=Decimal("10"),
            stock_minimo=Decimal("1"),
            activo=True,
        )
        self.session.add_all([self.prod_kg, self.prod_un])
        self.session.flush()
        self.caja = abrir_caja(
            self.session, self.admin.id, turno="Mañana",
            monto_inicial_bs=Decimal("100.00"),
        )
        self.session.commit()
        self.kg_id = self.prod_kg.id
        self.un_id = self.prod_un.id
        self.caja_id = self.caja.id
        self.admin_id = self.admin.id

    def tearDown(self):
        self.session.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def _registrar_venta_prueba(self):
        self.session.expire_all()
        admin = self.session.get(Usuario, self.admin_id)
        prod_kg = self.session.get(Producto, self.kg_id)
        prod_un = self.session.get(Producto, self.un_id)
        venta = registrar_venta(
            self.session,
            admin,
            [
                {"producto": prod_kg, "cantidad": Decimal("1.5")},
                {"producto": prod_un, "cantidad": Decimal("3")},
            ],
            metodo_pago="efectivo",
            sesion_caja_id=self.caja_id,
        )
        self.session.commit()
        self.session.refresh(venta)
        return venta

    def _rango_reporte(self):
        ahora = datetime.now()
        return ahora - timedelta(days=1), ahora + timedelta(days=1)

    @staticmethod
    def _total_en_layout(layout) -> str | None:
        for op in layout.ops:
            if op.get("tipo") == "fila" and op.get("lineas") == ["TOTAL:"]:
                return op.get("value")
        return None

    def test_venta_confirmada_ticket_reporte_y_caja_coinciden(self):
        venta = self._registrar_venta_prueba()

        # 1.5 KG × 12.34 = 18.51; 3 UN × 0.99 = 2.97; total = 21.48.
        self.assertEqual(venta.total_bs, Decimal("21.48"))
        self.assertTrue(venta.detalles)

        layout = construir_layout_ticket(venta)
        self.assertEqual(self._total_en_layout(layout), "Bs 21.48")

        pdf = generar_ticket_pdf(venta, destino=self.tmp_path / "ticket.pdf")
        self.assertTrue(pdf.exists())
        self.assertGreater(pdf.stat().st_size, 0)

        inicio, fin = self._rango_reporte()
        metricas = obtener_metricas_generales(self.session, inicio, fin)
        self.assertEqual(metricas["total_ventas"], venta.total_bs)
        self.assertEqual(metricas["cant_transacciones"], 1)

        resumen = obtener_resumen_caja(self.session, self.caja_id)
        self.assertEqual(resumen["total_ventas"], venta.total_bs)
        self.assertEqual(resumen["ventas_efectivo"], venta.total_bs)
        self.assertEqual(resumen["cantidad_ventas"], 1)

    def test_anulacion_revierte_stock_y_saca_venta_de_reporte_y_caja(self):
        venta = self._registrar_venta_prueba()
        venta_id = venta.id
        self.session.expire_all()

        admin = self.session.get(Usuario, self.admin_id)
        venta = self.session.get(Venta, venta_id)
        anular_venta(self.session, venta, admin, "Prueba de anulación")
        self.session.commit()

        self.session.expire_all()
        self.assertEqual(
            self.session.get(Producto, self.kg_id).stock_actual, Decimal("10")
        )
        self.assertEqual(
            self.session.get(Producto, self.un_id).stock_actual, Decimal("10")
        )

        inicio, fin = self._rango_reporte()
        metricas = obtener_metricas_generales(self.session, inicio, fin)
        self.assertEqual(metricas["total_ventas"], Decimal("0.00"))
        self.assertEqual(metricas["cant_transacciones"], 0)

        resumen = obtener_resumen_caja(self.session, self.caja_id)
        self.assertEqual(resumen["total_ventas"], Decimal("0.00"))
        self.assertEqual(resumen["cantidad_ventas"], 0)


class RespaldoConUltimasVentasTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db_path = self.tmp_path / "negocio.db"
        self.backups = self.tmp_path / "respaldos"
        self.engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine, autoflush=False, autocommit=False,
            expire_on_commit=False,
        )

    def tearDown(self):
        self.engine.dispose()
        self.tmp.cleanup()

    def test_respaldo_abre_como_base_con_ultimas_ventas_y_detalles(self):
        from services.ticket_service import respaldar_base_de_datos

        session = self.Session()
        try:
            admin = Usuario(
                username="admin", nombre_completo="Administrador",
                rol="admin", activo=True,
            )
            admin.set_password("Clave123")
            cat = Categoria(nombre="Pruebas", descripcion="")
            session.add_all([admin, cat])
            session.flush()
            prod = Producto(
                codigo_barras="P001",
                descripcion="Producto",
                categoria_id=cat.id,
                unidad_medida="UN",
                precio_compra_bs=Decimal("5.00"),
                precio_venta_bs=Decimal("8.00"),
                stock_actual=Decimal("20"),
                stock_minimo=Decimal("1"),
                activo=True,
            )
            session.add(prod)
            session.flush()
            caja = abrir_caja(
                session, admin.id, turno="Mañana",
                monto_inicial_bs=Decimal("50.00"),
            )
            session.commit()

            ventas_creadas = []
            for cantidad in ("1", "2"):
                session.expire_all()
                admin_tx = session.get(Usuario, admin.id)
                prod_tx = session.get(Producto, prod.id)
                venta = registrar_venta(
                    session,
                    admin_tx,
                    [{"producto": prod_tx, "cantidad": Decimal(cantidad)}],
                    metodo_pago="efectivo",
                    sesion_caja_id=caja.id,
                )
                session.commit()
                ventas_creadas.append(
                    (venta.id, venta.numero_transaccion, venta.total_bs)
                )
        finally:
            session.close()

        respaldo = respaldar_base_de_datos(self.db_path, self.backups)
        self.assertTrue(respaldo.exists())

        # Abrir el respaldo como base independiente, tal como se haría al
        # restaurarlo manualmente, y verificar las últimas ventas y detalles.
        copia = sqlite3.connect(str(respaldo))
        try:
            filas = copia.execute(
                "SELECT id, numero_transaccion FROM ventas ORDER BY id"
            ).fetchall()
            self.assertEqual(
                filas,
                [(vid, numero) for vid, numero, _total in ventas_creadas],
            )
            for venta_id, _numero, total_bs in ventas_creadas:
                total_c, detalles = copia.execute(
                    "SELECT COALESCE(SUM(CAST((cantidad_m * precio_unitario_c + 500) / 1000 "
                    "AS INTEGER)), 0), COUNT(*) FROM detalle_ventas WHERE venta_id = ?",
                    (venta_id,),
                ).fetchone()
                self.assertEqual(Decimal(total_c) / 100, total_bs)
                self.assertEqual(detalles, 1)
        finally:
            copia.close()


class MigracionConsolidadaTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db_path = self.tmp_path / "legacy.db"
        self.backups = self.tmp_path / "respaldos"

    def tearDown(self):
        self.tmp.cleanup()

    def test_migracion_conserva_datos_respalda_y_es_idempotente(self):
        con = sqlite3.connect(str(self.db_path))
        try:
            con.executescript(
                """
                CREATE TABLE usuarios (
                    id INTEGER PRIMARY KEY,
                    username VARCHAR(50),
                    password_hash VARCHAR(64)
                );
                CREATE TABLE sesiones_caja (
                    id INTEGER PRIMARY KEY,
                    usuario_id INTEGER NOT NULL
                );
                CREATE TABLE ventas (
                    id INTEGER PRIMARY KEY,
                    numero_transaccion INTEGER UNIQUE NOT NULL,
                    fecha DATETIME,
                    estado VARCHAR(20) NOT NULL,
                    metodo_pago VARCHAR(30) NOT NULL,
                    observacion VARCHAR(300),
                    usuario_id INTEGER NOT NULL
                );
                INSERT INTO usuarios (id, username, password_hash)
                VALUES (1, 'admin', 'hash-antiguo');
                INSERT INTO ventas
                    (id, numero_transaccion, estado, metodo_pago, observacion, usuario_id)
                VALUES (1, 1, 'completada', 'efectivo', 'Venta previa', 1);
                """
            )
            con.commit()
        finally:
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

            # El respaldo es previo a la migración.
            copia = sqlite3.connect(str(respaldo))
            try:
                columnas = [
                    r[1] for r in copia.execute("PRAGMA table_info(ventas)")
                ]
                self.assertNotIn("motivo_anulacion", columnas)
            finally:
                copia.close()

            con = sqlite3.connect(str(self.db_path))
            try:
                columnas = [
                    r[1] for r in con.execute("PRAGMA table_info(ventas)")
                ]
                self.assertIn("motivo_anulacion", columnas)
                self.assertIn("monto_qr_c", columnas)
                self.assertEqual(
                    con.execute(
                        "SELECT observacion FROM ventas WHERE id = 1"
                    ).fetchone(),
                    ("Venta previa",),
                )
            finally:
                con.close()

            # Segunda ejecución: sin error y sin crear otro respaldo.
            respaldos_antes = list(self.backups.iterdir())
            segundo = _migrar_esquema(
                engine, db_path=self.db_path, backup_dir=self.backups,
            )
            self.assertIsNone(segundo)
            self.assertEqual(len(list(self.backups.iterdir())), len(respaldos_antes))
        finally:
            engine.dispose()


class PruebaCargaTest(unittest.TestCase):
    """Prueba lenta: activar con MINIMARKET_PRUEBA_CARGA=1."""

    @unittest.skipUnless(
        os.environ.get("MINIMARKET_PRUEBA_CARGA") == "1",
        "Prueba de carga lenta; activar con MINIMARKET_PRUEBA_CARGA=1",
    )
    def test_base_con_50000_ventas_y_20000_productos(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from tools.generar_datos_sinteticos import generar
        from services.reporte_service import obtener_metricas_generales

        with tempfile.TemporaryDirectory() as tmp:
            ruta = Path(tmp) / "carga.db"
            generar(ruta, num_ventas=50_000, num_productos=20_000, semilla=7)

            con = sqlite3.connect(str(ruta))
            try:
                self.assertEqual(
                    con.execute("SELECT COUNT(*) FROM ventas").fetchone()[0], 50_000
                )
                completadas = con.execute(
                    "SELECT COUNT(*) FROM ventas WHERE estado = 'completada'"
                ).fetchone()[0]
                self.assertGreater(completadas, 0)
                self.assertLessEqual(completadas, 50_000)
                self.assertEqual(
                    con.execute("SELECT COUNT(*) FROM productos").fetchone()[0], 20_000
                )
                self.assertGreater(
                    con.execute("SELECT COUNT(*) FROM detalle_ventas").fetchone()[0],
                    50_000,
                )
            finally:
                con.close()

            engine = create_engine(
                f"sqlite:///{ruta}",
                connect_args={"check_same_thread": False},
            )
            Session = sessionmaker(bind=engine)
            session = Session()
            try:
                inicio = datetime(2000, 1, 1)
                fin = datetime.now() + timedelta(days=1)
                metricas = obtener_metricas_generales(session, inicio, fin)
                self.assertEqual(metricas["cant_transacciones"], completadas)
                self.assertGreater(metricas["total_ventas"], Decimal("0.00"))
            finally:
                session.close()
                engine.dispose()


if __name__ == "__main__":
    unittest.main(verbosity=2)
