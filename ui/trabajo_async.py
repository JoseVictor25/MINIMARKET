"""
ui/trabajo_async.py – Ejecución de tareas pesadas fuera del hilo de la interfaz.

Las tareas que consultan la base reciben una sesión SQLAlchemy creada dentro
del hilo de trabajo (nunca la sesión de la interfaz). Mientras la tarea corre
se muestra un diálogo "Generando..." con barra indeterminada y se desactivan
los botones de la pantalla; al terminar se restauran y se informa el
resultado o el error en el hilo de la interfaz.
"""
from __future__ import annotations

from PyQt5.QtCore import QObject, QThread, Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QDialog, QLabel, QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from services.log_service import obtener_logger

logger = obtener_logger("ui.trabajo_async")

# Mantiene vivos a los hilos aunque su widget se cierre mientras trabajan.
_TRABAJADORES_VIVOS: set["TrabajadorTarea"] = set()


def _olvidar_trabajador(trabajador: "TrabajadorTarea") -> None:
    _TRABAJADORES_VIVOS.discard(trabajador)


class TrabajadorTarea(QThread):
    """Ejecuta una tarea en segundo plano, con su propia sesión de base."""

    exito = pyqtSignal(object)
    error = pyqtSignal(object)

    def __init__(self, tarea, session_factory=None, parent=None):
        super().__init__(parent)
        self._tarea = tarea
        self._session_factory = session_factory

    def run(self):
        try:
            if self._session_factory is not None:
                # La sesión se crea y se cierra dentro de este hilo.
                with self._session_factory() as session:
                    resultado = self._tarea(session)
            else:
                resultado = self._tarea()
        except Exception as exc:
            logger.exception("La tarea en segundo plano finalizó con error.")
            self.error.emit(exc)
        else:
            self.exito.emit(resultado)


class DialogoGenerando(QDialog):
    """Diálogo modal sin porcentaje, con barra de progreso indeterminada."""

    def __init__(self, parent=None, texto: str = "Generando..."):
        super().__init__(parent)
        self.setObjectName("dialogo_generando")
        self.setWindowTitle(texto)
        self.setWindowModality(Qt.WindowModal)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setMinimumWidth(320)
        self._permitir_cierre = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 18)
        lay.setSpacing(12)

        self.lbl_texto = QLabel(texto)
        self.lbl_texto.setAlignment(Qt.AlignCenter)
        self.lbl_texto.setStyleSheet(
            "font-size: 14px; font-weight: 600; color: #e2e8f0;"
        )
        lay.addWidget(self.lbl_texto)

        self.barra = QProgressBar(self)
        self.barra.setObjectName("barra_generando")
        self.barra.setRange(0, 0)  # indeterminada: sin porcentaje
        self.barra.setTextVisible(False)
        self.barra.setFixedHeight(10)
        lay.addWidget(self.barra)

    def cerrar(self):
        self._permitir_cierre = True
        self.accept()

    def closeEvent(self, event):
        if self._permitir_cierre:
            super().closeEvent(event)
        else:
            event.ignore()

    def reject(self):
        # Evita cerrar el diálogo con Esc o con la X mientras la tarea corre.
        if self._permitir_cierre:
            super().reject()


class ControladorTrabajo(QObject):
    """Coordina trabajador, diálogo y estado de botones de un widget."""

    def __init__(self, widget: QWidget):
        super().__init__(widget)
        self.widget = widget
        self._trabajador: TrabajadorTarea | None = None
        self._dialogo: DialogoGenerando | None = None
        self._en_curso = False
        self._botones_estado: list[tuple[QPushButton, bool]] = []
        self._al_exito = None
        self._al_error = None

    @property
    def activo(self) -> bool:
        return self._en_curso

    @property
    def dialogo(self) -> DialogoGenerando | None:
        return self._dialogo

    def ejecutar(
        self,
        tarea,
        *,
        al_exito,
        al_error,
        session_factory=None,
        texto: str = "Generando...",
        botones=None,
    ) -> bool:
        if self._en_curso:
            return False

        self._en_curso = True
        self._al_exito = al_exito
        self._al_error = al_error

        if botones is None:
            botones = self.widget.findChildren(QPushButton)
        self._botones_estado = []
        for boton in botones:
            self._botones_estado.append((boton, boton.isEnabled()))
            boton.setEnabled(False)

        self._dialogo = DialogoGenerando(self.widget, texto)
        self._dialogo.show()

        # Sin padre Qt: si el widget se destruye, el hilo sigue vivo hasta
        # terminar y las señales al controlador destruido se desconectan solas.
        trabajador = TrabajadorTarea(tarea, session_factory=session_factory)
        self._trabajador = trabajador
        _TRABAJADORES_VIVOS.add(trabajador)
        trabajador.finished.connect(
            lambda t=trabajador: _olvidar_trabajador(t)
        )
        trabajador.exito.connect(self._on_exito)
        trabajador.error.connect(self._on_error)
        trabajador.finished.connect(self._on_finished)
        trabajador.start()
        return True

    def _cerrar(self):
        if self._dialogo is not None:
            self._dialogo.cerrar()
            self._dialogo = None
        for boton, estaba_habilitado in self._botones_estado:
            try:
                boton.setEnabled(estaba_habilitado)
            except RuntimeError:
                # El botón pertenece a un widget ya destruido.
                logger.debug("Se omitió un botón de un widget ya destruido.", exc_info=True)
                continue
        self._botones_estado = []

    def _on_exito(self, resultado):
        if not self._en_curso:
            return
        self._en_curso = False
        self._cerrar()
        callback = self._al_exito
        self._al_exito = None
        self._al_error = None
        if callback is not None:
            callback(resultado)

    def _on_error(self, error):
        if not self._en_curso:
            return
        self._en_curso = False
        self._cerrar()
        callback = self._al_error
        self._al_exito = None
        self._al_error = None
        if callback is not None:
            callback(error)

    def _on_finished(self):
        trabajador = self.sender()
        if trabajador is not None:
            trabajador.deleteLater()
        if self._trabajador is trabajador:
            self._trabajador = None
