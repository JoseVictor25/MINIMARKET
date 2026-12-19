"""Punto 7: período por defecto en Ventas (Hoy) y Compras (Por Mes actual)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
import models  # noqa: F401
from models.categoria import Categoria
from models.usuario import Usuario

_app = QApplication.instance() or QApplication([])


class PeriodoPorDefectoTest(unittest.TestCase):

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
        s = self.Session()
        admin = Usuario(
            username="admin", nombre_completo="Admin", rol="admin", activo=True,
        )
        admin.set_password("Clave123")
        s.add_all([admin, Categoria(nombre="Pruebas", descripcion="")])
        s.commit()
        self.admin_id = admin.id
        s.close()

    def tearDown(self):
        self.engine.dispose()
        self.tmp.cleanup()

    def _admin(self):
        s = self.Session()
        try:
            return s.get(Usuario, self.admin_id)
        finally:
            s.close()

    def test_ventas_abre_en_hoy(self):
        from ui.ventas_widget import VentasWidget

        with patch("ui.ventas_widget.SessionLocal", self.Session):
            w = VentasWidget(self._admin())
        self.assertEqual(w.combo_periodo.currentText(), "Hoy")
        self.assertFalse(w.date_picker.isHidden())
        self.assertFalse(w.date_picker.isEnabled())
        self.assertTrue(w.combo_mes.isHidden())
        self.assertTrue(w.combo_anio.isHidden())
        inicio, fin, texto = w._obtener_fechas_filtro()
        hoy = datetime.now().date()
        self.assertEqual(inicio.date(), hoy)
        self.assertEqual(fin.date(), hoy)
        self.assertIn("Hoy", texto)
        w.close()

    def test_compras_abre_en_por_mes_actual(self):
        from ui.compras_widget import ComprasWidget

        with patch("ui.compras_widget.SessionLocal", self.Session):
            w = ComprasWidget(self._admin())
        self.assertEqual(w.combo_periodo.currentText(), "Por Mes")
        ahora = datetime.now()
        self.assertEqual(w.combo_mes.currentIndex(), ahora.month - 1)
        self.assertEqual(w.combo_anio.currentText(), str(ahora.year))
        self.assertTrue(w.date_picker.isHidden())
        self.assertFalse(w.combo_mes.isHidden())
        self.assertFalse(w.combo_anio.isHidden())
        inicio, fin, _ = w._obtener_fechas_filtro()
        self.assertEqual((inicio.year, inicio.month, inicio.day), (ahora.year, ahora.month, 1))
        self.assertEqual((fin.year, fin.month), (ahora.year, ahora.month))
        w.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
