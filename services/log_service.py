"""
services/log_service.py – Registro de errores en archivo rotativo.

Todos los módulos usan el logger "minimarket" (o un hijo con su nombre) para
dejar constancia de los fallos en ``logs/minimarket.log`` junto al proyecto o
ejecutable. Sin dependencias externas: usa ``logging`` de la biblioteca estándar.
"""
from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

import config

_LOGGER_RAIZ = "minimarket"
_FORMATO = "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
_MAX_BYTES = 1_000_000
_BACKUPS = 5

_configurado = False
_ruta_actual: Path | None = None


def configurar_logging(ruta_log: Path | str | None = None, *, forzar: bool = False) -> Path:
    """Configura el logger raíz de la aplicación en un archivo rotativo.

    :param ruta_log: Archivo destino. Si es None usa ``config.LOGS_DIR``.
    :param forzar:   Reconfigura aunque ya se haya inicializado (pruebas).
    :returns:        Ruta del archivo de log configurado.
    """
    global _configurado, _ruta_actual
    ruta = (
        Path(ruta_log)
        if ruta_log is not None
        else Path(config.LOGS_DIR) / "minimarket.log"
    )
    logger = logging.getLogger(_LOGGER_RAIZ)
    if _configurado and not forzar and _ruta_actual == ruta:
        return ruta

    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    try:
        ruta.parent.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = RotatingFileHandler(
            ruta,
            maxBytes=_MAX_BYTES,
            backupCount=_BACKUPS,
            encoding="utf-8",
        )
    except OSError as exc:
        # Si no se puede escribir el archivo, al menos el error queda visible
        # en la consola en lugar de perderse.
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter(_FORMATO))
        handler.setLevel(logging.INFO)
        logger.addHandler(handler)
        _ruta_actual = ruta
        _configurado = True
        logger.error("No se pudo abrir el archivo de log %s: %s", ruta, exc)
        return ruta

    handler.setFormatter(logging.Formatter(_FORMATO))
    logger.addHandler(handler)
    _ruta_actual = ruta
    _configurado = True
    return ruta


def obtener_logger(nombre: str = "") -> logging.Logger:
    """Devuelve un logger hijo de 'minimarket', configurando el archivo si hace falta."""
    if not _configurado:
        configurar_logging()
    return logging.getLogger(_LOGGER_RAIZ if not nombre else f"{_LOGGER_RAIZ}.{nombre}")


def ruta_log() -> Path:
    """Ruta actual del archivo de log."""
    if _ruta_actual is not None:
        return _ruta_actual
    return Path(config.LOGS_DIR) / "minimarket.log"
