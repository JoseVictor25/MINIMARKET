"""
ui/avisos.py – Avisos breves en la barra de estado para tareas secundarias.

Los errores de refrescos automáticos y tareas en segundo plano no deben abrir
un diálogo modal, pero sí dejar constancia visible sin interrumpir al usuario.
"""
from __future__ import annotations


def mostrar_aviso_secundario(widget, mensaje: str, duracion_ms: int = 8000) -> None:
    """Muestra el mensaje en la barra de estado de la ventana principal, si existe."""
    if widget is None:
        return
    ventana = widget.window() if hasattr(widget, "window") else None
    barra = getattr(ventana, "status", None)
    if barra is not None and hasattr(barra, "showMessage"):
        barra.showMessage(f"⚠ {mensaje}", duracion_ms)
