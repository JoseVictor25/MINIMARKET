"""
Punto 18: errores visibles.

Cubre:
  - El registro de la aplicación usa un archivo rotativo en logs/.
  - Los fallos de migración/inicialización se registran y se muestran al usuario.
  - Un fallo de _seed ya no se silencia.
  - Los refrescos/tareas secundarias dejan aviso en la barra de estado.
  - Los except que antes eran silenciosos registran el detalle en el log.
"""
from __future__ import annotations

import logging
import os
import sys
import tempfile
import unittest
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import config
from services import log_service
from services.log_service import configurar_logging, obtener_logger
from ui.avisos import mostrar_aviso_secundario


class LoggingRotativoTest(unittest.TestCase):

    def tearDown(self):
        # Dejar el logger apuntando a su ubicación normal para el resto de pruebas.
        configurar_logging(forzar=True)

    def test_archivo_rotativo_registra_y_rota(self):
        with tempfile.TemporaryDirectory() as tmp:
            try:
                ruta = Path(tmp) / "minimarket.log"
                with patch.object(log_service, "_MAX_BYTES", 300), patch.object(
                    log_service, "_BACKUPS", 2
                ):
                    configurar_logging(ruta, forzar=True)
                    logger = obtener_logger("prueba_rotacion")
                    for i in range(40):
                        logger.error("Mensaje de prueba suficientemente largo #%02d", i)

                    self.assertTrue(ruta.exists())
                    self.assertTrue(any((Path(tmp) / f"minimarket.log.{n}").exists() for n in (1, 2)))
                    contenido = ruta.read_text(encoding="utf-8")
                    self.assertIn("Mensaje de prueba", contenido)

                    raiz = logging.getLogger("minimarket")
                    self.assertTrue(
                        any(isinstance(h, RotatingFileHandler) for h in raiz.handlers)
                    )
            finally:
                # Cerrar el archivo antes de eliminar el directorio temporal (Windows).
                configurar_logging(forzar=True)

    def test_ruta_por_defecto_esta_en_logs(self):
        ruta = configurar_logging(forzar=True)
        self.assertEqual(ruta, Path(config.LOGS_DIR) / "minimarket.log")
        self.assertEqual(ruta.parent.name, "logs")


class AvisosSecundariosTest(unittest.TestCase):

    def test_mostrar_aviso_usa_barra_de_estado(self):
        class BarraFalsa:
            def __init__(self):
                self.mensajes = []

            def showMessage(self, mensaje, duracion=0):
                self.mensajes.append((mensaje, duracion))

        class VentanaFalsa:
            def __init__(self):
                self.status = BarraFalsa()

        class WidgetFalso:
            def __init__(self):
                self._ventana = VentanaFalsa()

            def window(self):
                return self._ventana

        widget = WidgetFalso()
        mostrar_aviso_secundario(widget, "Falló un refresco secundario")
        self.assertEqual(len(widget._ventana.status.mensajes), 1)
        mensaje, duracion = widget._ventana.status.mensajes[0]
        self.assertIn("Falló un refresco secundario", mensaje)
        self.assertGreater(duracion, 0)

    def test_aviso_sin_barra_de_estado_no_falla(self):
        class WidgetSinVentana:
            pass

        mostrar_aviso_secundario(WidgetSinVentana(), "sin barra")
        mostrar_aviso_secundario(None, "sin widget")


class FallosVisiblesTest(unittest.TestCase):

    def tearDown(self):
        configurar_logging(forzar=True)

    def test_fallo_de_inicializacion_muestra_mensaje_y_registra(self):
        import main

        with tempfile.TemporaryDirectory() as tmp:
            ruta_log = Path(tmp) / "error.log"
            configurar_logging(ruta_log, forzar=True)
            with patch.object(main, "init_db", side_effect=RuntimeError("migración rota")), patch.object(
                main.QMessageBox, "critical"
            ) as critico:
                ok = main.inicializar_base_o_mostrar_error()

            self.assertFalse(ok)
            critico.assert_called_once()
            mensaje = critico.call_args[0][2]
            self.assertIn("migración rota", mensaje)
            self.assertIn(str(ruta_log), mensaje)
            self.assertIn("Error al inicializar o migrar", ruta_log.read_text(encoding="utf-8"))
            # Cerrar el archivo de log antes de que se elimine el directorio temporal.
            configurar_logging(forzar=True)

    def test_seed_con_error_se_registra_y_se_propaga(self):
        from database import _seed

        class SesionRota:
            def query(self, *args, **kwargs):
                raise RuntimeError("fallo de semilla")

            def rollback(self):
                self.rollback_llamado = True

            def close(self):
                self.cerrada = True

        sesion = SesionRota()
        with self.assertLogs("minimarket.database", level="ERROR") as capturados:
            with self.assertRaises(RuntimeError):
                _seed(sesion)
        self.assertTrue(any("datos iniciales" in m for m in capturados.output))
        self.assertTrue(getattr(sesion, "rollback_llamado", False))
        self.assertTrue(getattr(sesion, "cerrada", False))

    def test_excepcion_antes_silenciosa_queda_en_el_log(self):
        from services import archivo_service

        with tempfile.TemporaryDirectory() as tmp:
            archivo = Path(tmp) / "qr.png"
            archivo.write_bytes(b"png")
            with patch.object(Path, "unlink", side_effect=PermissionError("bloqueado")):
                with self.assertLogs("minimarket.archivo_service", level="ERROR") as capturados:
                    resultado = archivo_service.eliminar_qr_usuario(str(archivo))
            self.assertFalse(resultado)
            self.assertTrue(any("No se pudo eliminar" in m for m in capturados.output))


if __name__ == "__main__":
    unittest.main(verbosity=2)
