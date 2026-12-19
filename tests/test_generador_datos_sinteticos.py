"""Script de datos sintéticos: salida segura y volúmenes solicitados."""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

import config  # noqa: E402
from tools.generar_datos_sinteticos import generar  # noqa: E402


class GeneradorSinteticoTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_rechaza_ruta_de_la_base_real(self):
        real = self.tmp_path / "real.db"
        with patch.object(config, "DB_PATH", real):
            with self.assertRaises(ValueError):
                generar(real)
            self.assertFalse(real.exists())

    def test_no_sobrescribe_archivo_existente(self):
        salida = self.tmp_path / "existente.db"
        salida.write_bytes(b"no tocar")
        with self.assertRaises(FileExistsError):
            generar(salida)
        self.assertEqual(salida.read_bytes(), b"no tocar")

    def test_genera_base_con_los_volumenes_pedidos(self):
        salida = self.tmp_path / "sintetica.db"
        resultado = generar(salida, num_ventas=60, num_productos=25, semilla=7)
        self.assertEqual(Path(resultado), salida.resolve())

        con = sqlite3.connect(str(salida))
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM productos").fetchone()[0], 25)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM ventas").fetchone()[0], 60)
            self.assertGreater(
                con.execute("SELECT COUNT(*) FROM detalle_ventas").fetchone()[0], 60
            )
            # Toda venta tiene al menos una línea y todas las claves foráneas son válidas.
            huerfanas = con.execute(
                "SELECT COUNT(*) FROM detalle_ventas d "
                "LEFT JOIN ventas v ON v.id = d.venta_id "
                "LEFT JOIN productos p ON p.id = d.producto_id "
                "WHERE v.id IS NULL OR p.id IS NULL"
            ).fetchone()[0]
            self.assertEqual(huerfanas, 0)
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
