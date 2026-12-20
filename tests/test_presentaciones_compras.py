"""
tests/test_presentaciones_compras.py – Presentaciones por producto y migración.

Cubre la Fase 3 (corrida 3A), compras por presentación:
  - Cada producto nuevo trae automáticamente su presentación "Unidad" (factor 1).
  - Se pueden agregar presentaciones propias (Caja, Six pack, ...) sin repetir nombre.
  - Las compras anteriores se migran como "Unidad" con factor 1 y total de línea
    en centavos, con respaldo previo y ejecución idempotente.
  - Sólo KG, GR, LT y ML admiten cantidades fraccionarias.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from database import Base, _migrar_esquema
import models  # noqa: F401
from models.categoria import Categoria
from models.compra import Compra, DetalleCompra
from models.presentacion import Presentacion
from models.producto import Producto
from models.proveedor import Proveedor
from models.usuario import Usuario


class PresentacionesProductoTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.engine = create_engine(
            f"sqlite:///{self.tmp_path / 'presentaciones.db'}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine, autoflush=False, autocommit=False,
            expire_on_commit=False,
        )
        self.session = self.Session()
        self.cat = Categoria(nombre="Pruebas", descripcion="")
        self.session.add(self.cat)
        self.session.flush()
        self.prod = Producto(
            codigo_barras="P001",
            descripcion="Producto",
            unidad_medida="UN",
            categoria_id=self.cat.id,
            precio_compra_bs=Decimal("5.00"),
            precio_venta_bs=Decimal("10.00"),
            stock_actual=Decimal("1"),
            stock_minimo=Decimal("1"),
            activo=True,
        )
        self.session.add(self.prod)
        self.session.commit()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def test_producto_nuevo_trae_presentacion_unidad(self):
        self.session.refresh(self.prod)
        presentaciones = self.prod.presentaciones
        self.assertEqual(len(presentaciones), 1)
        self.assertEqual(presentaciones[0].nombre, "Unidad")
        self.assertEqual(presentaciones[0].unidades_por_presentacion, 1)
        self.assertTrue(presentaciones[0].es_unidad)

    def test_agregar_presentaciones_y_no_repetir_nombre(self):
        caja = Presentacion(
            producto_id=self.prod.id,
            nombre="Caja",
            unidades_por_presentacion=12,
        )
        six = Presentacion(
            producto_id=self.prod.id,
            nombre="Six pack",
            unidades_por_presentacion=6,
        )
        self.session.add_all([caja, six])
        self.session.commit()

        self.session.refresh(self.prod)
        self.assertEqual(
            [(p.nombre, p.unidades_por_presentacion) for p in self.prod.presentaciones],
            [("Unidad", 1), ("Caja", 12), ("Six pack", 6)],
        )

        self.session.add(Presentacion(
            producto_id=self.prod.id,
            nombre="Caja",
            unidades_por_presentacion=24,
        ))
        with self.assertRaises(IntegrityError):
            self.session.commit()
        self.session.rollback()

    def test_unidades_fraccionarias_solo_para_kg_gr_lt_ml(self):
        for unidad in ("KG", "GR", "LT", "ML"):
            self.prod.unidad_medida = unidad
            self.assertTrue(self.prod.permite_fraccion, unidad)
        for unidad in ("UN", "CJ", "PQ", "MT"):
            self.prod.unidad_medida = unidad
            self.assertFalse(self.prod.permite_fraccion, unidad)

    def test_detalle_compra_guarda_total_de_linea_y_unidades(self):
        caja = Presentacion(
            producto_id=self.prod.id,
            nombre="Caja",
            unidades_por_presentacion=12,
        )
        self.session.add(caja)
        self.session.flush()

        usuario = Usuario(
            username="admin", nombre_completo="Admin", rol="admin", activo=True,
        )
        usuario.set_password("Clave123")
        proveedor = Proveedor(nit="123", razon_social="Proveedor")
        self.session.add_all([usuario, proveedor])
        self.session.flush()

        compra = Compra(
            numero_factura="F-001",
            usuario_id=usuario.id,
            proveedor_id=proveedor.id,
        )
        self.session.add(compra)
        self.session.flush()

        detalle = DetalleCompra(
            compra_id=compra.id,
            producto_id=self.prod.id,
            presentacion_id=caja.id,
            presentacion_nombre=caja.nombre,
            unidades_por_presentacion=caja.unidades_por_presentacion,
        )
        detalle.cantidad = Decimal("1")
        detalle.precio_unitario_bs = Decimal("200.00")
        detalle.total_linea_bs = Decimal("200.00")
        self.session.add(detalle)
        self.session.commit()

        self.assertEqual(detalle.subtotal_bs, Decimal("200.00"))
        self.assertEqual(detalle.unidades_por_presentacion, 12)
        self.assertEqual(detalle.unidades_stock, Decimal("12"))
        self.assertEqual(compra.total_bs, Decimal("200.00"))


class MigracionPresentacionesTest(unittest.TestCase):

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
            CREATE TABLE usuarios (id INTEGER PRIMARY KEY, username VARCHAR(50));
            CREATE TABLE proveedores (id INTEGER PRIMARY KEY, nit VARCHAR(20));
            CREATE TABLE categorias (
                id INTEGER PRIMARY KEY, nombre VARCHAR(80), descripcion VARCHAR(200)
            );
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
            INSERT INTO categorias VALUES (1, 'General', '');
            INSERT INTO productos VALUES
                (1, 'P001', 'Lavandina', 'UN', 500, 1000, 10000, 1000, 1, 1),
                (2, 'P002', 'Arroz', 'KG', 333, 500, 0, 0, 1, 1);

            CREATE TABLE compras (
                id INTEGER PRIMARY KEY,
                numero_factura VARCHAR(50) NOT NULL,
                fecha DATETIME,
                observacion VARCHAR(300),
                usuario_id INTEGER NOT NULL,
                proveedor_id INTEGER NOT NULL
            );
            INSERT INTO compras (id, numero_factura, usuario_id, proveedor_id, observacion)
            VALUES (1, 'F-001', 1, 1, 'Compra antigua');

            CREATE TABLE detalle_compras (
                id INTEGER PRIMARY KEY,
                compra_id INTEGER NOT NULL,
                producto_id INTEGER NOT NULL,
                cantidad_m INTEGER NOT NULL,
                precio_unitario_c INTEGER NOT NULL
            );
            INSERT INTO detalle_compras (id, compra_id, producto_id, cantidad_m, precio_unitario_c)
            VALUES
                (1, 1, 1, 5000, 850),
                (2, 1, 2, 1500, 333);
            """
        )
        con.commit()
        con.close()

    def test_migrar_compras_anteriores_a_unidad_y_total_linea(self):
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

            # El respaldo conserva el esquema anterior, sin columnas nuevas.
            copia = sqlite3.connect(str(respaldo))
            try:
                columnas_copia = [
                    r[1] for r in copia.execute("PRAGMA table_info(detalle_compras)")
                ]
                self.assertNotIn("total_linea_c", columnas_copia)
                self.assertNotIn("presentacion_id", columnas_copia)
            finally:
                copia.close()

            con = sqlite3.connect(str(self.db_path))
            try:
                presentaciones = con.execute(
                    "SELECT producto_id, nombre, unidades_por_presentacion "
                    "FROM presentaciones ORDER BY producto_id"
                ).fetchall()
                self.assertEqual(
                    presentaciones,
                    [(1, "Unidad", 1), (2, "Unidad", 1)],
                )

                detalles = con.execute(
                    "SELECT presentacion_id, presentacion_nombre, "
                    "unidades_por_presentacion, total_linea_c "
                    "FROM detalle_compras ORDER BY id"
                ).fetchall()
                self.assertEqual(
                    detalles,
                    [
                        (1, "Unidad", 1, 4250),  # 5 × 8.50 = 42.50
                        (2, "Unidad", 1, 500),   # 1.5 × 3.33 = 4.995 -> 5.00
                    ],
                )
            finally:
                con.close()

            self.assertEqual(stats, {
                "productos_costo_promedio_inicializado": 2,
                "productos_con_presentacion_unidad": 2,
                "detalles_compra_migrados": 2,
                "compras_afectadas": 1,
                "detalles_venta_migrados": 0,
                "ventas_afectadas_costo": 0,
                "ventas_mixtas_migradas": 0,
            })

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

            con = sqlite3.connect(str(self.db_path))
            try:
                self.assertEqual(
                    con.execute(
                        "SELECT COUNT(*) FROM presentaciones"
                    ).fetchone(),
                    (2,),
                )
                self.assertEqual(
                    con.execute(
                        "SELECT total_linea_c FROM detalle_compras ORDER BY id"
                    ).fetchall(),
                    [(4250,), (500,)],
                )
            finally:
                con.close()
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main(verbosity=2)
