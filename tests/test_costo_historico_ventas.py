"""
tests/test_costo_historico_ventas.py – Punto 12: costo histórico por venta.

Cubre la Fase 3 (corrida 3A):
  - Cada DetalleVenta guarda el costo promedio ponderado vigente al vender.
  - Las utilidades (reportes y ranking de inventario) usan ese costo histórico
    aunque el producto se compre después a otro precio.
  - La migración rellena las ventas anteriores con el costo actual del producto,
    las marca como aproximadas con una columna propia y es idempotente.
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
from models.venta import DetalleVenta, Venta
from services.reporte_service import (
    obtener_metricas_generales,
    obtener_top_productos,
)
from services.venta_service import registrar_venta


class CostoHistoricoVentasTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.engine = create_engine(
            f"sqlite:///{self.tmp_path / 'costo_historico.db'}",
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
        self.session.commit()
        self.prod_id = self.prod.id

    def tearDown(self):
        self.session.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def _vender(self, cantidad):
        venta = registrar_venta(
            self.session,
            self.admin,
            [{"producto": self.prod, "cantidad": Decimal(cantidad)}],
            metodo_pago="efectivo",
        )
        self.session.commit()
        return venta

    def _rango_hoy(self):
        hoy = datetime.now()
        inicio = hoy.replace(hour=0, minute=0, second=0, microsecond=0)
        return inicio, inicio + timedelta(days=1) - timedelta(seconds=1)

    def test_venta_guarda_costo_vigente_y_utilidades_usan_historico(self):
        self.assertEqual(self.prod.costo_promedio_bs, Decimal("10.00"))
        venta1 = self._vender("2")
        detalle1 = self.session.query(DetalleVenta).filter_by(venta_id=venta1.id).one()
        self.assertEqual(detalle1.costo_unitario_bs, Decimal("10.00"))
        self.assertEqual(detalle1.costo_total_bs, Decimal("20.00"))
        self.assertFalse(detalle1.costo_aproximado)

        # El producto sube de costo después de la primera venta.
        self.prod.costo_promedio_bs = Decimal("15.00")
        self.prod.precio_compra_bs = Decimal("15.00")
        self.session.commit()

        venta2 = self._vender("1")
        detalle2 = self.session.query(DetalleVenta).filter_by(venta_id=venta2.id).one()
        self.assertEqual(detalle2.costo_unitario_bs, Decimal("15.00"))
        self.assertFalse(detalle2.costo_aproximado)

        # El detalle de la primera venta conserva su costo original.
        self.session.refresh(detalle1)
        self.assertEqual(detalle1.costo_unitario_bs, Decimal("10.00"))

        inicio, fin = self._rango_hoy()
        metricas = obtener_metricas_generales(self.session, inicio, fin)
        self.assertEqual(metricas["total_ventas"], Decimal("60.00"))
        self.assertEqual(metricas["costo_total"], Decimal("35.00"))
        self.assertEqual(metricas["ganancia_estimada"], Decimal("25.00"))
        self.assertFalse(metricas["costos_aproximados"])

        # El total de las ventas coincide exactamente con el ticket.
        ventas = self.session.query(Venta).all()
        self.assertEqual(
            sum((v.total_bs for v in ventas), Decimal("0.00")),
            metricas["total_ventas"],
        )

        top = obtener_top_productos(self.session, inicio, fin)
        self.assertEqual(len(top), 1)
        self.assertEqual(top[0]["costo"], Decimal("35.00"))
        self.assertEqual(top[0]["ganancia"], Decimal("25.00"))
        self.assertFalse(top[0]["costo_aproximado"])

        from ui.inventario_widget import _calcular_ranking_ganancias_sql
        (
            cant_ventas, ranking,
            total_ingresos, total_costo,
            ganancia_neta, margen,
        ) = _calcular_ranking_ganancias_sql(self.session)
        self.assertEqual(cant_ventas, 2)
        self.assertEqual(total_ingresos, Decimal("60.00"))
        self.assertEqual(total_costo, Decimal("35.00"))
        self.assertEqual(ganancia_neta, Decimal("25.00"))
        self.assertEqual(margen, Decimal("25.00") / Decimal("60.00") * 100)
        self.assertEqual(ranking[0]["costo"], Decimal("35.00"))
        self.assertEqual(ranking[0]["ganancia"], Decimal("25.00"))


class MigracionCostoHistoricoVentasTest(unittest.TestCase):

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
            CREATE TABLE productos (
                id INTEGER PRIMARY KEY,
                codigo_barras VARCHAR(50),
                descripcion VARCHAR(200) NOT NULL,
                unidad_medida VARCHAR(10) NOT NULL,
                precio_compra_c INTEGER NOT NULL,
                precio_venta_c INTEGER NOT NULL,
                stock_actual_m INTEGER NOT NULL,
                stock_minimo_m INTEGER NOT NULL,
                activo INTEGER NOT NULL,
                categoria_id INTEGER NOT NULL
            );
            INSERT INTO productos VALUES
                (1, 'P001', 'Lavandina', 'UN', 500, 1000, 10000, 1000, 1, 1),
                (2, 'P002', 'Arroz', 'UN', 333, 500, 0, 0, 1, 1);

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
                (1, 1, '2026-01-10 10:00:00', 'completada', 'efectivo', 'Venta 1', 1),
                (2, 2, '2026-01-11 11:00:00', 'completada', 'efectivo', 'Venta 2', 1);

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
                (1, 1, 1, 1500, 1234),
                (2, 1, 2, 333, 99),
                (3, 2, 2, 1000, 99);
            """
        )
        con.commit()
        con.close()

    def test_migracion_rellena_costo_actual_marca_aproximado_y_es_idempotente(self):
        self._crear_esquema_legacy()
        engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            stats = {}
            respaldo = _migrar_esquema(
                engine, db_path=self.db_path, backup_dir=self.backups, stats=stats,
            )
            self.assertIsNotNone(respaldo)
            self.assertTrue(Path(respaldo).exists())

            # El respaldo conserva el esquema anterior, sin las columnas nuevas.
            copia = sqlite3.connect(str(respaldo))
            try:
                columnas_copia = [
                    r[1] for r in copia.execute("PRAGMA table_info(detalle_ventas)")
                ]
                self.assertNotIn("costo_unitario_c", columnas_copia)
                self.assertNotIn("costo_aproximado", columnas_copia)
                self.assertEqual(
                    copia.execute("SELECT COUNT(*) FROM detalle_ventas").fetchone(),
                    (3,),
                )
            finally:
                copia.close()

            self.assertEqual(stats, {
                "productos_costo_promedio_inicializado": 2,
                "productos_con_presentacion_unidad": 2,
                "detalles_compra_migrados": 0,
                "compras_afectadas": 0,
                "detalles_venta_migrados": 3,
                "ventas_afectadas_costo": 2,
                "ventas_mixtas_migradas": 0,
            })

            con = sqlite3.connect(str(self.db_path))
            try:
                self.assertEqual(
                    con.execute(
                        "SELECT costo_promedio_c FROM productos ORDER BY id"
                    ).fetchall(),
                    [(500,), (333,)],
                )
                self.assertEqual(
                    con.execute(
                        "SELECT costo_unitario_c, costo_aproximado "
                        "FROM detalle_ventas ORDER BY id"
                    ).fetchall(),
                    [(500, 1), (333, 1), (333, 1)],
                )
            finally:
                con.close()

            # Segunda ejecución: no cambia nada ni crea otro respaldo.
            respaldos_antes = list(self.backups.iterdir())
            stats2 = {}
            segundo = _migrar_esquema(
                engine, db_path=self.db_path, backup_dir=self.backups, stats=stats2,
            )
            self.assertIsNone(segundo)
            self.assertEqual(stats2, {
                "productos_costo_promedio_inicializado": 0,
                "productos_con_presentacion_unidad": 0,
                "detalles_compra_migrados": 0,
                "compras_afectadas": 0,
                "detalles_venta_migrados": 0,
                "ventas_afectadas_costo": 0,
                "ventas_mixtas_migradas": 0,
            })
            self.assertEqual(list(self.backups.iterdir()), respaldos_antes)

            # Un costo real ya guardado (no aproximado) no se sobrescribe.
            con = sqlite3.connect(str(self.db_path))
            try:
                con.execute(
                    "UPDATE detalle_ventas SET costo_unitario_c = 999, "
                    "costo_aproximado = 0 WHERE id = 3"
                )
                con.commit()
            finally:
                con.close()
            self.assertIsNone(_migrar_esquema(
                engine, db_path=self.db_path, backup_dir=self.backups,
            ))
            con = sqlite3.connect(str(self.db_path))
            try:
                self.assertEqual(
                    con.execute(
                        "SELECT costo_unitario_c, costo_aproximado "
                        "FROM detalle_ventas WHERE id = 3"
                    ).fetchone(),
                    (999, 0),
                )
            finally:
                con.close()
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main(verbosity=2)
