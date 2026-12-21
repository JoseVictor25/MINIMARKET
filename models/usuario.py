"""models/usuario.py – Cajeros y administradores del sistema."""
import hashlib
import hmac
import re
import secrets
from typing import List

from sqlalchemy import Boolean, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

import config
from database import Base

# Roles disponibles en el sistema
ROLES_DISPONIBLES = ["cajero", "admin"]

_PBKDF2_PREFIJO = "pbkdf2_sha256"
_SAL_BYTES = 16
_LEGACY_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def hash_password(password: str, iteraciones: int | None = None) -> str:
    """Devuelve un hash PBKDF2-SHA256 con sal aleatoria en formato texto."""
    n_iter = int(config.PBKDF2_ITERACIONES if iteraciones is None else iteraciones)
    sal = secrets.token_bytes(_SAL_BYTES)
    digest = hashlib.pbkdf2_hmac(
        "sha256", (password or "").encode("utf-8"), sal, n_iter
    )
    return f"{_PBKDF2_PREFIJO}${n_iter}${sal.hex()}${digest.hex()}"


def es_hash_legacy(password_hash: str | None) -> bool:
    """Indica si el hash almacenado corresponde al SHA-256 sin sal antiguo."""
    return bool(password_hash and _LEGACY_SHA256_RE.fullmatch(password_hash))


def verificar_password_hash(password: str, password_hash: str | None) -> bool:
    """Verifica una contraseña contra un hash PBKDF2 o SHA-256 legacy."""
    if not password_hash:
        return False

    if password_hash.startswith(_PBKDF2_PREFIJO + "$"):
        try:
            prefijo, iteraciones_txt, sal_hex, digest_hex = password_hash.split("$")
            if prefijo != _PBKDF2_PREFIJO:
                return False
            iteraciones = int(iteraciones_txt)
            if iteraciones <= 0:
                return False
            sal = bytes.fromhex(sal_hex)
            esperado = bytes.fromhex(digest_hex)
        except (ValueError, TypeError):
            return False
        if not sal or not esperado:
            return False
        calculado = hashlib.pbkdf2_hmac(
            "sha256", (password or "").encode("utf-8"), sal, iteraciones
        )
        return hmac.compare_digest(calculado, esperado)

    if es_hash_legacy(password_hash):
        calculado = hashlib.sha256((password or "").encode("utf-8")).hexdigest()
        return hmac.compare_digest(calculado, password_hash.lower())

    return False


class Usuario(Base):
    __tablename__ = "usuarios"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    nombre_completo: Mapped[str] = mapped_column(String(100), nullable=False)
    # rol almacena roles separados por coma, ej: "cajero" o "cajero,admin" o "admin"
    rol: Mapped[str] = mapped_column(String(100), nullable=False, default="cajero")
    activo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    qr_imagen: Mapped[str | None] = mapped_column(String(500), nullable=True, default=None)
    debe_cambiar_password: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )

    # Relaciones
    ventas = relationship("Venta", back_populates="usuario", foreign_keys="Venta.usuario_id")
    compras = relationship("Compra", back_populates="usuario", foreign_keys="Compra.usuario_id")
    ajustes = relationship("AjusteInventario", back_populates="usuario")

    # ── Helpers de Rol ────────────────────────────────────────────────────────

    def get_roles(self) -> List[str]:
        """Retorna la lista de roles normalizados asignados al usuario."""
        if not self.rol:
            return []
        roles_norm = []
        for r in self.rol.split(","):
            val = r.strip().lower()
            if not val:
                continue
            if val in ("admin", "administrador"):
                roles_norm.append("admin")
            elif val in ("cajero", "caja"):
                roles_norm.append("cajero")
            else:
                roles_norm.append(val)
        return list(dict.fromkeys(roles_norm))

    def set_roles(self, roles: List[str]):
        """Establece los roles del usuario a partir de una lista."""
        self.rol = ",".join(sorted(set(r.strip().lower() for r in roles if r.strip())))

    def tiene_rol(self, rol_buscado: str) -> bool:
        """Retorna True si el usuario tiene el rol indicado."""
        rb = rol_buscado.strip().lower()
        if rb in ("admin", "administrador"):
            rb = "admin"
        elif rb in ("cajero", "caja"):
            rb = "cajero"
        return rb in self.get_roles()

    def es_admin(self) -> bool:
        """Retorna True si el usuario tiene el rol de administrador."""
        return self.tiene_rol("admin")

    def tiene_doble_rol(self) -> bool:
        """Retorna True si el usuario tiene 2 o más roles asignados."""
        return len(self.get_roles()) >= 2

    @property
    def rol_display(self) -> str:
        """Representación legible de los roles del usuario."""
        roles = self.get_roles()
        nombres = {"cajero": "Cajero", "admin": "Administrador"}
        return " + ".join(nombres.get(r, r.capitalize()) for r in roles) if roles else "Sin rol"

    def verificar_password(self, password: str) -> bool:
        return verificar_password_hash(password, self.password_hash)

    def set_password(self, password: str):
        self.password_hash = hash_password(password)

    def requiere_migracion_password(self) -> bool:
        """True si el hash almacenado es el SHA-256 sin sal antiguo."""
        return es_hash_legacy(self.password_hash)

    def __repr__(self):
        return f"<Usuario {self.username} ({self.rol})>"
