"""
ui/cambiar_password_dialog.py – Cambio obligatorio de la contraseña inicial.

Se muestra cuando el usuario autenticado tiene ``debe_cambiar_password`` en
True (por ejemplo, el admin creado en una base nueva con la contraseña inicial
o una base existente migrada). No deja continuar sin establecer una contraseña
nueva que cumpla las reglas de seguridad.
"""
from __future__ import annotations

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QHBoxLayout,
    QPushButton,
    QVBoxLayout,
)

from database import SessionLocal
from models.usuario import Usuario
from services.log_service import obtener_logger
from services.usuario_service import cambiar_password_usuario
from ui.styles import PALETTE, configurar_boton, normalizar_botones

logger = obtener_logger("ui.cambio_password")


class CambiarPasswordDialog(QDialog):
    """Diálogo modal obligatorio para cambiar la contraseña inicial."""

    def __init__(self, usuario: Usuario, parent=None, session_factory=None):
        super().__init__(parent)
        self.usuario = usuario
        self._session_factory = session_factory or SessionLocal
        self.usuario_actualizado: Usuario | None = None
        self.setWindowTitle("Cambio obligatorio de contraseña")
        self.setModal(True)
        self.setMinimumWidth(430)
        self._build_ui()
        normalizar_botones(self)
        configurar_boton(self.btn_guardar, "primary", "primary")

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(10)

        titulo = QLabel("Cambio obligatorio de contraseña")
        titulo.setStyleSheet(
            f"font-size: 17px; font-weight: bold; color: {PALETTE['text_primary']};"
        )
        lay.addWidget(titulo)

        usuario_txt = getattr(self.usuario, "username", "") or ""
        info = QLabel(
            f"El usuario «{usuario_txt}» debe establecer una contraseña nueva antes de "
            "continuar.\nDebe tener al menos 8 caracteres, ser distinta de la actual "
            "y no puede ser la contraseña inicial."
        )
        info.setWordWrap(True)
        info.setStyleSheet(
            f"color: {PALETTE['text_secondary']}; font-size: 12px;"
        )
        lay.addWidget(info)

        lay.addSpacing(4)

        lbl_nueva = QLabel("Nueva contraseña")
        lbl_nueva.setStyleSheet(
            f"color: {PALETTE['text_primary']}; font-size: 12px; font-weight: bold;"
        )
        lay.addWidget(lbl_nueva)
        self.input_nueva = QLineEdit()
        self.input_nueva.setEchoMode(QLineEdit.Password)
        self.input_nueva.setPlaceholderText("Mínimo 8 caracteres")
        self.input_nueva.setMinimumHeight(38)
        lay.addWidget(self.input_nueva)

        lbl_conf = QLabel("Confirmar nueva contraseña")
        lbl_conf.setStyleSheet(
            f"color: {PALETTE['text_primary']}; font-size: 12px; font-weight: bold;"
        )
        lay.addWidget(lbl_conf)
        self.input_confirmar = QLineEdit()
        self.input_confirmar.setEchoMode(QLineEdit.Password)
        self.input_confirmar.setPlaceholderText("Repita la nueva contraseña")
        self.input_confirmar.setMinimumHeight(38)
        lay.addWidget(self.input_confirmar)

        botones = QHBoxLayout()
        botones.setSpacing(10)
        botones.addStretch()
        self.btn_cancelar = QPushButton("Cancelar")
        self.btn_cancelar.setCursor(Qt.PointingHandCursor)
        self.btn_cancelar.clicked.connect(self.reject)
        botones.addWidget(self.btn_cancelar)

        self.btn_guardar = QPushButton("Cambiar contraseña")
        self.btn_guardar.setCursor(Qt.PointingHandCursor)
        self.btn_guardar.setDefault(True)
        self.btn_guardar.clicked.connect(self._guardar)
        botones.addWidget(self.btn_guardar)
        lay.addLayout(botones)

        self.input_nueva.returnPressed.connect(self.input_confirmar.setFocus)
        self.input_confirmar.returnPressed.connect(self._guardar)
        self.input_nueva.setFocus()

    def _guardar(self):
        nueva = self.input_nueva.text()
        confirmacion = self.input_confirmar.text()

        session = self._session_factory()
        try:
            usuario_db = session.get(Usuario, getattr(self.usuario, "id", None))
            if usuario_db is None:
                QMessageBox.warning(
                    self,
                    "Usuario no encontrado",
                    "No se encontró la cuenta para actualizar la contraseña.",
                )
                return
            try:
                cambiar_password_usuario(session, usuario_db, nueva, confirmacion)
                session.commit()
            except ValueError as exc:
                session.rollback()
                QMessageBox.warning(self, "Contraseña no válida", str(exc))
                self.input_nueva.setFocus()
                self.input_nueva.selectAll()
                return
            except Exception as exc:
                session.rollback()
                logger.exception(
                    "No se pudo guardar la nueva contraseña del usuario '%s'.",
                    getattr(self.usuario, "username", "?"),
                )
                QMessageBox.critical(
                    self,
                    "Error",
                    f"No se pudo guardar la nueva contraseña:\n{exc}",
                )
                return

            self.usuario.password_hash = usuario_db.password_hash
            self.usuario.debe_cambiar_password = False
            self.usuario_actualizado = usuario_db
        finally:
            session.close()
        self.accept()


def solicitar_cambio_password_inicial(
    usuario: Usuario,
    parent=None,
    session_factory=None,
) -> bool:
    """Muestra el diálogo obligatorio; devuelve True solo si se cambió."""
    dialog = CambiarPasswordDialog(usuario, parent=parent, session_factory=session_factory)
    return dialog.exec() == QDialog.Accepted
