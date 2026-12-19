"""
tests/test_respaldo_seguro.py – Punto 1: respaldo seguro de la base SQLite.

Verifica que el respaldo use la API de SQLite (incluye datos aún en el WAL),
no sobrescriba respaldos existentes y que el respaldo automático use la
carpeta indicada. Todas las pruebas trabajan sobre bases temporales.
"""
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

from services.ticket_service import respaldar_automatico, respaldar_base_de_datos


class RespaldoSeguroTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db_path = self.tmp_path / "minimarket.db"
        self.destino = self.tmp_path / "respaldos"

    def tearDown(self):
        self.tmp.cleanup()

    def _crear_base_wal_con_datos_sin_checkpoint(self):
        con = sqlite3.connect(str(self.db_path))
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE ventas (id INTEGER PRIMARY KEY, total INTEGER)")
        con.commit()
        # Forzar checkpoint para que los datos nuevos queden solo en el WAL.
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.executemany(
            "INSERT INTO ventas (total) VALUES (?)",
            [(100,), (250,), (375,)],
        )
        con.commit()
        wal = Path(str(self.db_path) + "-wal")
        self.assertTrue(wal.exists() and wal.stat().st_size > 0,
                        "La prueba requiere datos pendientes en el WAL")
        return con

    def test_respaldo_incluye_datos_pendientes_en_wal(self):
        con = self._crear_base_wal_con_datos_sin_checkpoint()
        try:
            destino = respaldar_base_de_datos(self.db_path, self.destino)
        finally:
            con.close()

        self.assertTrue(destino.exists())
        self.assertEqual(destino.parent, self.destino)

        copia = sqlite3.connect(str(destino))
        try:
            filas = copia.execute("SELECT total FROM ventas ORDER BY id").fetchall()
        finally:
            copia.close()
        self.assertEqual(filas, [(100,), (250,), (375,)])

    def test_respaldo_no_sobrescribe_otro_del_mismo_segundo(self):
        con = sqlite3.connect(str(self.db_path))
        con.execute("CREATE TABLE t (x INTEGER)")
        con.execute("INSERT INTO t VALUES (1)")
        con.commit()
        con.close()

        primero = respaldar_base_de_datos(self.db_path, self.destino)
        segundo = respaldar_base_de_datos(self.db_path, self.destino)

        self.assertNotEqual(primero, segundo)
        self.assertTrue(primero.exists())
        self.assertTrue(segundo.exists())

    def test_base_inexistente_falla_sin_dejar_archivo(self):
        with self.assertRaises(FileNotFoundError):
            respaldar_base_de_datos(self.tmp_path / "no_existe.db", self.destino)
        self.assertFalse(self.destino.exists() and any(self.destino.iterdir()))

    def test_respaldo_automatico_crea_archivo_en_destino(self):
        con = sqlite3.connect(str(self.db_path))
        con.execute("CREATE TABLE t (x INTEGER)")
        con.execute("INSERT INTO t VALUES (7)")
        con.commit()
        con.close()

        destino = respaldar_automatico(db_path=self.db_path, destino_dir=self.destino)

        self.assertTrue(destino.exists())
        self.assertTrue(destino.name.startswith("minimarket_backup_"))
        copia = sqlite3.connect(str(destino))
        try:
            self.assertEqual(copia.execute("SELECT x FROM t").fetchone(), (7,))
        finally:
            copia.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
