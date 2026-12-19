"""Punto 6: índices de rendimiento en bases nuevas y existentes."""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from sqlalchemy import create_engine

from database import Base, _INDICES_RENDIMIENTO, _migrar_esquema
import models  # noqa: F401


class IndicesRendimientoTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db_path = self.tmp_path / "pruebas.db"
        self.backups = self.tmp_path / "respaldos"
        self.engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False},
        )

    def tearDown(self):
        self.engine.dispose()
        self.tmp.cleanup()

    def _indices(self, con) -> set[str]:
        return {
            fila[0]
            for fila in con.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }

    def test_base_nueva_crea_todos_los_indices(self):
        Base.metadata.create_all(self.engine)
        con = sqlite3.connect(str(self.db_path))
        try:
            indices = self._indices(con)
            for nombre, _tabla, _cols in _INDICES_RENDIMIENTO:
                self.assertIn(nombre, indices, nombre)
        finally:
            con.close()

    def test_migracion_crea_indices_faltantes_con_respaldo_e_idempotencia(self):
        Base.metadata.create_all(self.engine)
        con = sqlite3.connect(str(self.db_path))
        try:
            for nombre, _tabla, _cols in _INDICES_RENDIMIENTO:
                con.execute(f"DROP INDEX IF EXISTS {nombre}")
            con.commit()
            self.assertFalse(self._indices(con) & {
                nombre for nombre, _tabla, _cols in _INDICES_RENDIMIENTO
            })
        finally:
            con.close()

        respaldo = _migrar_esquema(
            self.engine, db_path=self.db_path, backup_dir=self.backups,
        )
        self.assertIsNotNone(respaldo)
        self.assertTrue(Path(respaldo).exists())

        con = sqlite3.connect(str(self.db_path))
        try:
            indices = self._indices(con)
            for nombre, _tabla, _cols in _INDICES_RENDIMIENTO:
                self.assertIn(nombre, indices, nombre)
        finally:
            con.close()

        antes = list(self.backups.iterdir())
        self.assertIsNone(_migrar_esquema(
            self.engine, db_path=self.db_path, backup_dir=self.backups,
        ))
        self.assertEqual(list(self.backups.iterdir()), antes)

    def test_indice_productos_codigo_barras_existe_en_base_vieja(self):
        sqlite3.connect(str(self.db_path)).close()
        con = sqlite3.connect(str(self.db_path))
        try:
            # Esquema mínimo anterior a la Fase 2, sin índices de rendimiento.
            con.executescript("""
                CREATE TABLE categorias (
                    id INTEGER PRIMARY KEY, nombre VARCHAR(80) UNIQUE NOT NULL,
                    descripcion VARCHAR(200)
                );
                CREATE TABLE productos (
                    id INTEGER PRIMARY KEY, codigo_barras VARCHAR(50),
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
                    (1, 'COD-1', 'Producto', 'UN', 100, 200, 1000, 500, 1, 1);
            """)
            con.commit()
        finally:
            con.close()

        respaldo = _migrar_esquema(
            self.engine, db_path=self.db_path, backup_dir=self.backups,
        )
        self.assertIsNotNone(respaldo)
        con = sqlite3.connect(str(self.db_path))
        try:
            self.assertIn("ix_productos_codigo_barras", self._indices(con))
            columnas = [
                fila[2] for fila in con.execute(
                    "PRAGMA index_info(ix_productos_codigo_barras)"
                )
            ]
            self.assertEqual(columnas, ["codigo_barras"])
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
