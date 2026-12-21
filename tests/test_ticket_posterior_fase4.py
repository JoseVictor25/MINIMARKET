"""
Punto 19: el ticket PDF se genera solo después de confirmar la venta.

Cubre:
  - El PDF se genera cuando la venta ya está confirmada (visible desde otra sesión).
  - Si falla la generación del PDF, la venta no se pierde y queda aviso con reintento.
  - Un reintento exitoso recupera el ticket; uno fallido mantiene el aviso.
  - Si falla la impresión, la venta se conserva y se puede reintentar la impresión.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
from models.categoria import Categoria
from models.producto import Producto
from models.usuario import Usuario
from models.venta import Venta
from services.caja_service import abrir_caja
from services.venta_service import registrar_venta

_app = QApplication.instance() or QApplication([])


class TempDBTestCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.engine = create_engine(
            f"sqlite:///{self.tmp_path / 'pruebas.db'}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine,
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
        )
        self.session = self.Session()

        self.cat = Categoria(nombre="Abarrotes", descripcion="Pruebas")
        self.session.add(self.cat)
        self.session.flush()
        self.user = Usuario(
            username="cajero_ticket",
            nombre_completo="Cajero Ticket",
            rol="admin,cajero",
            activo=True,
        )
        self.user.set_password("Clave123")
        self.session.add(self.user)
        self.session.flush()
        self.prod = Producto(
            codigo_barras="TICK-01",
            descripcion="Producto Ticket",
            unidad_medida="UN",
            categoria_id=self.cat.id,
            activo=True,
        )
        self.prod.stock_actual = Decimal("10")
        self.prod.stock_minimo = Decimal("1")
        self.prod.precio_compra_bs = Decimal("5.00")
        self.prod.precio_venta_bs = Decimal("10.00")
        self.session.add(self.prod)
        self.session.commit()
        self.caja_id = abrir_caja(self.session, self.user.id, turno="Mañana").id
        self.session.commit()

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

    def _nuevo_cobrar_dialog(self):
        from ui.pos_widget import CobrarDialog

        dlg = CobrarDialog(
            total=Decimal("10.00"),
            session=self.session,
            items=[{"producto": self.prod, "cantidad": Decimal("1")}],
            usuario=self.user,
            cliente=None,
            sesion_caja_id=self.caja_id,
        )
        dlg.metodo_pago = "efectivo"
        dlg.monto_recibido = Decimal("10.00")
        dlg.vuelto = Decimal("0.00")
        return dlg

    def _ventas_en_sesion_nueva(self):
        s = self.Session()
        try:
            return s.query(Venta).count()
        finally:
            s.close()


class TicketPosteriorVentaTest(TempDBTestCase):

    def test_pdf_se_genera_cuando_la_venta_ya_esta_confirmada(self):
        dlg = self._nuevo_cobrar_dialog()
        ventas_vistas_al_generar = []

        def generar(venta):
            # Otra conexión debe ver la venta ya confirmada.
            ventas_vistas_al_generar.append(self._ventas_en_sesion_nueva())
            return Path(self.tmp_path / "ticket.pdf")

        with patch("ui.pos_widget.get_session", self.fake_get_session), \
             patch("ui.pos_widget.generar_ticket_pdf", side_effect=generar) as generador:
            dlg._confirmar()

        self.assertTrue(dlg.venta_confirmada)
        self.assertEqual(ventas_vistas_al_generar, [1])
        generador.assert_called_once()
        self.assertEqual(dlg.pdf_path, Path(self.tmp_path / "ticket.pdf"))
        self.assertIsNone(dlg.ticket_error)
        self.assertEqual(self._ventas_en_sesion_nueva(), 1)
        dlg.close()

    def test_fallo_de_pdf_conserva_la_venta_y_ofrece_reintento(self):
        from ui.pos_widget import CobroExitosoDialog

        dlg = self._nuevo_cobrar_dialog()
        with patch("ui.pos_widget.get_session", self.fake_get_session), \
             patch(
                 "ui.pos_widget.generar_ticket_pdf",
                 side_effect=OSError("disco lleno"),
             ):
            dlg._confirmar()

        self.assertTrue(dlg.venta_confirmada)
        self.assertIsNotNone(dlg.venta_registrada)
        self.assertIsNone(dlg.pdf_path)
        self.assertIn("disco lleno", dlg.ticket_error)
        self.assertEqual(self._ventas_en_sesion_nueva(), 1)

        exito = CobroExitosoDialog(
            venta_info=dlg.venta_registrada,
            pdf_path=dlg.pdf_path,
            ticket_error=dlg.ticket_error,
        )
        self.assertFalse(exito.box_error_ticket.isHidden())
        self.assertTrue(exito.btn_ticket.isHidden())
        self.assertTrue(exito.btn_imprimir.isHidden())
        self.assertIn("disco lleno", exito.lbl_error_ticket.text())

        ruta = Path(self.tmp_path / "ticket_reintento.pdf")
        with patch("ui.pos_widget.generar_ticket_pdf_de_venta", return_value=ruta):
            exito._reintentar_ticket()

        self.assertEqual(exito.pdf_path, ruta)
        self.assertIsNone(exito.ticket_error)
        self.assertTrue(exito.box_error_ticket.isHidden())
        self.assertFalse(exito.btn_ticket.isHidden())
        self.assertFalse(exito.btn_imprimir.isHidden())
        self.assertEqual(self._ventas_en_sesion_nueva(), 1)
        exito.close()
        dlg.close()

    def test_reintento_fallido_mantiene_aviso_y_la_venta(self):
        from ui.pos_widget import CobroExitosoDialog

        dlg = self._nuevo_cobrar_dialog()
        with patch("ui.pos_widget.get_session", self.fake_get_session), \
             patch("ui.pos_widget.generar_ticket_pdf", side_effect=OSError("sin espacio")):
            dlg._confirmar()

        exito = CobroExitosoDialog(
            venta_info=dlg.venta_registrada,
            pdf_path=None,
            ticket_error=dlg.ticket_error,
        )
        with patch(
            "ui.pos_widget.generar_ticket_pdf_de_venta",
            side_effect=RuntimeError("permiso denegado"),
        ), patch("ui.pos_widget.QMessageBox.warning") as aviso:
            exito._reintentar_ticket()

        aviso.assert_called_once()
        self.assertIn("La venta sigue registrada", aviso.call_args[0][2])
        self.assertIsNone(exito.pdf_path)
        self.assertIn("permiso denegado", exito.ticket_error)
        self.assertFalse(exito.box_error_ticket.isHidden())
        self.assertEqual(self._ventas_en_sesion_nueva(), 1)
        exito.close()
        dlg.close()

    def test_fallo_de_impresion_avisa_y_permite_reintentar(self):
        from ui.pos_widget import CobroExitosoDialog

        with self.fake_get_session() as s:
            u = s.get(Usuario, self.user.id)
            p = s.get(Producto, self.prod.id)
            venta = registrar_venta(
                s, u, [{"producto": p, "cantidad": Decimal("1")}],
                metodo_pago="efectivo", sesion_caja_id=self.caja_id,
            )
            venta_id = venta.id
            numero = venta.numero_transaccion

        exito = CobroExitosoDialog(
            venta_info={
                "venta_id": venta_id,
                "numero": numero,
                "total": Decimal("10.00"),
                "metodo": "efectivo",
                "monto_recibido": Decimal("10.00"),
                "vuelto": Decimal("0.00"),
            },
            pdf_path=Path(self.tmp_path / "ticket.pdf"),
        )
        with patch("ui.pos_widget.get_session", self.fake_get_session), \
             patch(
                 "services.print_service.imprimir_layout",
                 side_effect=[RuntimeError("sin papel"), None],
             ) as imprimir, \
             patch(
                 "ui.pos_widget.QMessageBox.critical",
                 return_value=0x40000000,  # QMessageBox.Retry
             ) as critico:
            # Aseguramos comparar contra el valor real de Retry.
            from PyQt5.QtWidgets import QMessageBox
            critico.return_value = QMessageBox.Retry
            exito._imprimir_ticket()

        self.assertEqual(imprimir.call_count, 2)
        critico.assert_called_once()
        mensaje = critico.call_args[0][2]
        self.assertIn("La venta sigue registrada", mensaje)
        self.assertIn("reintentar", mensaje.lower())
        self.assertEqual(self._ventas_en_sesion_nueva(), 1)
        exito.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
