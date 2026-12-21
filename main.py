"""
main.py – Punto de entrada del sistema Mini Market POS.

Flujo:
  1. Inicializa la base de datos (crea tablas + datos semilla si es nueva).
  2. Muestra el diálogo de login.
  3. Si el login es exitoso, abre la ventana principal.
"""
import sys

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QMessageBox
from PyQt5.QtGui import QFont

from database import init_db
from services.log_service import obtener_logger, ruta_log
from ui.styles import STYLESHEET
from ui.login_dialog import LoginDialog
from ui.main_window import MainWindow

logger = obtener_logger("main")


def inicializar_base_o_mostrar_error(parent=None) -> bool:
    """Inicializa la base; si falla la migración, registra y avisa al usuario."""
    try:
        init_db()
        return True
    except Exception as exc:
        logger.exception("Error al inicializar o migrar la base de datos.")
        detalle = (
            "No se pudo preparar la base de datos. El sistema no se iniciará "
            "para evitar trabajar con datos incompletos.\n\n"
            f"Detalle: {exc}\n\n"
            f"El detalle completo quedó registrado en:\n{ruta_log()}"
        )
        QMessageBox.critical(parent, "Error al iniciar el sistema", detalle)
        return False


def asegurar_cambio_password_inicial(usuario) -> bool:
    """Exige cambiar la contraseña inicial, también en el auto-login."""
    if not getattr(usuario, "debe_cambiar_password", False):
        return True
    from ui.cambiar_password_dialog import solicitar_cambio_password_inicial

    return solicitar_cambio_password_inicial(usuario)


def main():
    # ── Soporte de pantallas de alta densidad ────────────────────────────────
    # Debe configurarse ANTES de crear QApplication. Permite que la interfaz se
    # adapte a escalados de Windows (100 %, 125 %, 150 %, etc.) sin recortes.
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    if hasattr(QApplication, "setHighDpiScaleFactorRoundingPolicy"):
        QApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
        )

    # ── Crear aplicación Qt ───────────────────────────────────────────────────
    app = QApplication(sys.argv)
    app.setApplicationName("Mini Market POS")
    app.setApplicationVersion("1.0.0")
    app.setQuitOnLastWindowClosed(False)

    # ── Inicializar base de datos ─────────────────────────────────────────────
    # Se hace después de crear QApplication para poder mostrar un mensaje claro
    # al usuario si una migración falla.
    if not inicializar_base_o_mostrar_error():
        sys.exit(1)

    # Tipografía global
    font = QFont("Segoe UI", 10)
    app.setFont(font)

    # Hoja de estilos global (tema oscuro)
    app.setStyleSheet(STYLESHEET)

    import argparse
    parser = argparse.ArgumentParser(description="Mini Market POS")
    parser.add_argument("--user", help="Iniciar sesión automáticamente con el usuario indicado")
    parser.add_argument("--rol", choices=["admin", "cajero"], help="Iniciar sesión automáticamente con el rol indicado")
    args, _ = parser.parse_known_args()

    auto_usuario = None
    if args.user or args.rol:
        from database import SessionLocal
        from models.usuario import Usuario
        from services.usuario_service import usuario_unico_por_username
        s = SessionLocal()
        try:
            if args.user:
                # Mismo criterio que el login: no distingue mayúsculas/minúsculas.
                # Si el username es ambiguo, no se auto-inicia sesión.
                auto_usuario = usuario_unico_por_username(s, args.user)
            elif args.rol:
                auto_usuario = s.query(Usuario).filter_by(rol=args.rol, activo=True).first()
            if auto_usuario:
                s.expunge(auto_usuario)
        finally:
            s.close()

    # ── Bucle de Sesiones (Permite cerrar sesión y volver a iniciar) ───────────
    while True:
        if auto_usuario:
            usuario = auto_usuario
            auto_usuario = None  # Si cierra sesión manualmente, mostrará el LoginDialog normal
        else:
            login = LoginDialog()
            if login.exec() != LoginDialog.Accepted:
                # Si el usuario cancela o cierra la ventana de login, se sale de la app
                break

            usuario = login.usuario_autenticado
            if not usuario:
                break

        # Si la cuenta aún usa la contraseña inicial (incluido el auto-login
        # con --user/--rol), no se permite entrar sin cambiarla.
        if not asegurar_cambio_password_inicial(usuario):
            logger.info(
                "No se inició la sesión de '%s': no se cambió la contraseña inicial.",
                getattr(usuario, "username", "?"),
            )
            break

        # Abrir ventana principal con el usuario autenticado, siempre maximizada
        ventana = MainWindow(usuario)
        ventana.showMaximized()

        # Esperar a que la ventana principal termine su ciclo
        app.exec_()

        # Si no se solicitó cerrar sesión (ej. se cerró por la 'X'), salir del sistema
        if not getattr(ventana, "solicito_cerrar_sesion", False):
            break

    sys.exit(0)


if __name__ == "__main__":
    main()
