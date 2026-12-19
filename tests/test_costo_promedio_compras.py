"""
tests/test_costo_promedio_compras.py – Compra por presentación y costo promedio.

Cubre la Fase 3 (corrida 3A):
  - registrar_compra acepta presentaciones (Caja, Six pack, ...) y suma al stock
    cantidad × unidades por presentación.
  - DetalleCompra guarda el total de línea en centavos como fuente de verdad.
  - El costo promedio ponderado se recalcula con la fórmula del plan; si el
    stock previo es 0 o negativo usa el costo de la compra.
  - Anular una compra revierte las unidades reales, no las presentaciones.
  - La migración inicializa costo_promedio_c con el precio de compra actual.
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
from sqlalchemy.orm import sessionmaker

from database import Base, _migrar_esquema
import models  # noqa: F401
from models.categoria import Categoria
from models.compra import Compra, DetalleCompra
from models.presentacion import Presentacion
from models.producto import Producto
from models.proveedor import Proveedor
from models.usuario import Usuario
from services.compra_service import anular_compra, registrar_compra


class CompraPresentacionPromedioTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.engine = create_engine(
            f"sqlite:///{self.tmp_path / 'costo_promedio.db'}",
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
        self.prov = Proveedor(nit="123", razon_social="Proveedor Uno")
        self.session.add_all([self.admin, self.cat, self.prov])
        self.session.flush()

        self.prod = Producto(
            codigo_barras="P001",
            descripcion="Lavandina",
            categoria_id=self.cat.id,
            unidad_medida="UN",
            precio_compra_bs=Decimal("15.50"),
            precio_venta_bs=Decimal("30.00"),
            stock_actual=Decimal("6"),
            stock_minimo=Decimal("1"),
            activo=True,
        )
        self.session.add(self.prod)
        self.session.flush()
        self.caja = Presentacion(
            producto_id=self.prod.id,
            nombre="Caja",
            unidades_por_presentacion=12,
        )
        self.session.add(self.caja)
        self.session.commit()
        self.prod_id = self.prod.id
        self.caja_id = self.caja.id

    def tearDown(self):
        self.session.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def _registrar(self, items, factura="F-001"):
        compra = registrar_compra(
            self.session, self.admin, self.prov, factura, items,
        )
        self.session.commit()
        return compra

    def _producto(self):
        self.session.expire_all()
        return self.session.get(Producto, self.prod_id)

    def test_compra_por_caja_recalcula_promedio_y_suma_unidades(self):
        compra = self._registrar([{
            "producto": self.prod,
            "presentacion": self.caja,
            "cantidad": Decimal("1"),
            "precio_unitario_bs": Decimal("190.00"),
        }])

        prod = self._producto()
        self.assertEqual(prod.stock_actual, Decimal("18"))
        # (6 × 15.50 + 190.00) / 18 = 15.722... -> 15.72
        self.assertEqual(prod.costo_promedio_bs, Decimal("15.72"))
        self.assertEqual(prod.precio_compra_bs, Decimal("15.83"))
        self.assertEqual(compra.total_bs, Decimal("190.00"))

        detalle = self.session.query(DetalleCompra).one()
        self.assertEqual(detalle.presentacion_id, self.caja_id)
        self.assertEqual(detalle.presentacion_nombre, "Caja")
        self.assertEqual(detalle.unidades_por_presentacion, 12)
        self.assertEqual(detalle.cantidad, Decimal("1"))
        self.assertEqual(detalle.precio_unitario_bs, Decimal("190.00"))
        self.assertEqual(detalle.total_linea_bs, Decimal("190.00"))
        self.assertEqual(detalle.subtotal_bs, Decimal("200.00") - Decimal("10.00"))
        self.assertEqual(detalle.unidades_stock, Decimal("12"))

    def test_total_de_linea_es_fuente_de_verdad_sin_perder_centavos(self):
        prod = self._producto()
        prod.stock_actual = Decimal("0")
        self.session.commit()

        compra = self._registrar([{
            "producto": self.prod,
            "presentacion": self.caja,
            "cantidad": Decimal("1"),
            "precio_unitario_bs": Decimal("16.67"),
            "total_linea_bs": Decimal("200.00"),
        }])

        prod = self._producto()
        self.assertEqual(prod.stock_actual, Decimal("12"))
        self.assertEqual(prod.costo_promedio_bs, Decimal("16.67"))
        self.assertEqual(compra.total_bs, Decimal("200.00"))
        detalle = self.session.query(DetalleCompra).one()
        self.assertEqual(detalle.total_linea_bs, Decimal("200.00"))
        self.assertEqual(detalle.subtotal_bs, Decimal("200.00"))
        self.assertEqual(detalle._total_linea_c, 20000)

    def test_stock_cero_o_negativo_usa_costo_de_la_compra(self):
        for stock_previo in (Decimal("0"), Decimal("-5")):
            with self.subTest(stock_previo=stock_previo):
                prod = Producto(
                    codigo_barras=f"P-{stock_previo}",
                    descripcion="Gaseosa",
                    categoria_id=self.cat.id,
                    unidad_medida="UN",
                    precio_compra_bs=Decimal("50.00"),
                    precio_venta_bs=Decimal("80.00"),
                    stock_actual=stock_previo,
                    stock_minimo=Decimal("1"),
                    activo=True,
                )
                self.session.add(prod)
                self.session.flush()
                six = Presentacion(
                    producto_id=prod.id,
                    nombre="Six pack",
                    unidades_por_presentacion=6,
                )
                self.session.add(six)
                self.session.commit()

                compra = self._registrar([{
                    "producto": prod,
                    "presentacion": six,
                    "cantidad": Decimal("2"),
                    "precio_unitario_bs": Decimal("60.00"),
                }], factura=f"F-{stock_previo}")

                self.session.refresh(prod)
                self.assertEqual(
                    prod.stock_actual, stock_previo + Decimal("12")
                )
                # 120.00 / 12 unidades = 10.00 por unidad.
                self.assertEqual(prod.costo_promedio_bs, Decimal("10.00"))
                self.assertEqual(compra.total_bs, Decimal("120.00"))

    def test_presentacion_ajena_al_producto_se_rechaza(self):
        otro = Producto(
            codigo_barras="P002",
            descripcion="Otro",
            categoria_id=self.cat.id,
            unidad_medida="UN",
            precio_compra_bs=Decimal("1.00"),
            precio_venta_bs=Decimal("2.00"),
            stock_actual=Decimal("0"),
            stock_minimo=Decimal("0"),
            activo=True,
        )
        self.session.add(otro)
        self.session.commit()
        caja_ajena = Presentacion(
            producto_id=otro.id,
            nombre="Caja",
            unidades_por_presentacion=12,
        )
        self.session.add(caja_ajena)
        self.session.commit()

        with self.assertRaises(ValueError):
            registrar_compra(
                self.session, self.admin, self.prov, "F-ERROR",
                [{
                    "producto": self.prod,
                    "presentacion": caja_ajena,
                    "cantidad": Decimal("1"),
                    "precio_unitario_bs": Decimal("10.00"),
                }],
            )
        self.session.rollback()
        self.assertEqual(self.session.query(Compra).count(), 0)
        self.assertEqual(self._producto().stock_actual, Decimal("6"))

    def test_anular_compra_revierte_unidades_de_la_presentacion(self):
        compra = self._registrar([{
            "producto": self.prod,
            "presentacion": self.caja,
            "cantidad": Decimal("2"),
            "precio_unitario_bs": Decimal("190.00"),
        }])
        self.assertEqual(self._producto().stock_actual, Decimal("30"))

        anular_compra(self.session, compra, self.admin, "Compra duplicada")
        self.session.commit()
        self.assertEqual(self._producto().stock_actual, Decimal("6"))
        self.assertEqual(compra.estado, Compra.ESTADO_ANULADA)


class MigracionCostoPromedioTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db_path = self.tmp_path / "legacy.db"
        self.backups = self.tmp_path / "respaldos"

    def tearDown(self):
        self.tmp.cleanup()

    def test_migracion_inicializa_costo_promedio_con_precio_compra(self):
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
                (1, 'P001', 'Uno', 'UN', 1550, 3000, 6000, 1000, 1, 1),
                (2, 'P002', 'Dos', 'UN', 0, 100, 0, 0, 1, 1);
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

            con = sqlite3.connect(str(self.db_path))
            try:
                columnas = [
                    r[1] for r in con.execute("PRAGMA table_info(productos)")
                ]
                self.assertIn("costo_promedio_c", columnas)
                self.assertEqual(
                    con.execute(
                        "SELECT costo_promedio_c FROM productos ORDER BY id"
                    ).fetchall(),
                    [(1550,), (0,)],
                )
                self.assertEqual(
                    con.execute(
                        "SELECT COUNT(*) FROM presentaciones"
                    ).fetchone(),
                    (2,),
                )
            finally:
                con.close()

            self.assertIsNone(_migrar_esquema(
                engine, db_path=self.db_path, backup_dir=self.backups,
            ))
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main(verbosity=2)
