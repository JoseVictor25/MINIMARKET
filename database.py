"""
database.py – Motor SQLite + SQLAlchemy.

- Habilita claves foráneas (PRAGMA foreign_keys=ON) en cada conexión.
- Expone SessionLocal para uso directo y get_session() como context manager.
- init_db() crea las tablas si no existen y siembra datos iniciales.
"""
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from config import DB_PATH


# ── Motor ─────────────────────────────────────────────────────────────────────
engine = create_engine(
    f"sqlite:///{DB_PATH}",
    connect_args={"check_same_thread": False},
)


@event.listens_for(engine, "connect")
def _activar_fk(dbapi_conn, _):
    """Habilita integridad referencial en SQLite."""
    dbapi_conn.execute("PRAGMA foreign_keys=ON")
    dbapi_conn.execute("PRAGMA journal_mode=WAL")


# ── Sesión ────────────────────────────────────────────────────────────────────
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


@contextmanager
def get_session():
    """Context manager que garantiza commit/rollback automático."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# ── Base declarativa ──────────────────────────────────────────────────────────
class Base(DeclarativeBase):
    pass


# ── Inicialización ────────────────────────────────────────────────────────────
# Columnas que deben existir en bases creadas con versiones anteriores.
_COLUMNAS_VENTAS = (
    ("sesion_caja_id", "ALTER TABLE ventas ADD COLUMN sesion_caja_id INTEGER REFERENCES sesiones_caja(id)"),
    ("qr_confirmado", "ALTER TABLE ventas ADD COLUMN qr_confirmado BOOLEAN DEFAULT 0"),
    ("referencia_pago", "ALTER TABLE ventas ADD COLUMN referencia_pago VARCHAR(100)"),
    ("comprobante_pago", "ALTER TABLE ventas ADD COLUMN comprobante_pago VARCHAR(500)"),
    ("metodo_pago_original", "ALTER TABLE ventas ADD COLUMN metodo_pago_original VARCHAR(30)"),
    ("motivo_edicion", "ALTER TABLE ventas ADD COLUMN motivo_edicion VARCHAR(300)"),
    ("fecha_edicion", "ALTER TABLE ventas ADD COLUMN fecha_edicion DATETIME"),
    ("editado_por_id", "ALTER TABLE ventas ADD COLUMN editado_por_id INTEGER REFERENCES usuarios(id)"),
    ("motivo_anulacion", "ALTER TABLE ventas ADD COLUMN motivo_anulacion VARCHAR(300)"),
    ("fecha_anulacion", "ALTER TABLE ventas ADD COLUMN fecha_anulacion DATETIME"),
    ("anulado_por_id", "ALTER TABLE ventas ADD COLUMN anulado_por_id INTEGER REFERENCES usuarios(id)"),
)
_COLUMNAS_USUARIOS = (
    ("qr_imagen", "ALTER TABLE usuarios ADD COLUMN qr_imagen VARCHAR(500)"),
)
_COLUMNAS_SESIONES_CAJA = (
    ("observacion_cierre", "ALTER TABLE sesiones_caja ADD COLUMN observacion_cierre VARCHAR(300)"),
)
_COLUMNAS_COMPRAS = (
    ("estado", "ALTER TABLE compras ADD COLUMN estado VARCHAR(20) NOT NULL DEFAULT 'completada'"),
    ("motivo_anulacion", "ALTER TABLE compras ADD COLUMN motivo_anulacion VARCHAR(300)"),
    ("fecha_anulacion", "ALTER TABLE compras ADD COLUMN fecha_anulacion DATETIME"),
    ("anulado_por_id", "ALTER TABLE compras ADD COLUMN anulado_por_id INTEGER REFERENCES usuarios(id)"),
)
_INDICE_COMPRAS_FACTURA = "uq_compras_proveedor_factura"

# Índices de rendimiento (punto 6). Se crean con IF NOT EXISTS para que
# también apliquen a bases ya creadas.
_INDICES_RENDIMIENTO: tuple[tuple[str, str, str], ...] = (
    ("ix_ventas_fecha_estado", "ventas", "fecha, estado"),
    ("ix_ventas_usuario_id", "ventas", "usuario_id"),
    ("ix_ventas_sesion_caja_id", "ventas", "sesion_caja_id"),
    ("ix_detalle_ventas_venta_id", "detalle_ventas", "venta_id"),
    ("ix_detalle_ventas_producto_id", "detalle_ventas", "producto_id"),
    ("ix_compras_fecha", "compras", "fecha"),
    ("ix_detalle_compras_compra_id", "detalle_compras", "compra_id"),
    ("ix_ajustes_inventario_producto_id", "ajustes_inventario", "producto_id"),
    ("ix_productos_codigo_barras", "productos", "codigo_barras"),
)


def _tabla_existe(conn, tabla: str) -> bool:
    res = conn.execute(
        text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = :nombre"),
        {"nombre": tabla},
    ).first()
    return res is not None


def _indice_existe(conn, nombre: str) -> bool:
    res = conn.execute(
        text("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = :nombre"),
        {"nombre": nombre},
    ).first()
    return res is not None


def _columnas_tabla(conn, tabla: str) -> set[str]:
    res = conn.execute(text(f"PRAGMA table_info({tabla})")).fetchall()
    return {row[1] for row in res}


def _indices_rendimiento_faltantes(conn) -> list[tuple[str, str, str]]:
    faltantes = []
    for nombre, tabla, columnas in _INDICES_RENDIMIENTO:
        if _tabla_existe(conn, tabla) and not _indice_existe(conn, nombre):
            faltantes.append((nombre, tabla, columnas))
    return faltantes


def _hay_migraciones_pendientes(conn) -> bool:
    if _tabla_existe(conn, "ventas") and any(
        col not in _columnas_tabla(conn, "ventas") for col, _ in _COLUMNAS_VENTAS
    ):
        return True
    if _tabla_existe(conn, "usuarios") and any(
        col not in _columnas_tabla(conn, "usuarios") for col, _ in _COLUMNAS_USUARIOS
    ):
        return True
    if _tabla_existe(conn, "sesiones_caja") and any(
        col not in _columnas_tabla(conn, "sesiones_caja")
        for col, _ in _COLUMNAS_SESIONES_CAJA
    ):
        return True
    if _tabla_existe(conn, "compras"):
        if any(
            col not in _columnas_tabla(conn, "compras")
            for col, _ in _COLUMNAS_COMPRAS
        ):
            return True
        if not _indice_existe(conn, _INDICE_COMPRAS_FACTURA):
            return True
    if _indices_rendimiento_faltantes(conn):
        return True
    return False


def _migrar_esquema(target_engine, db_path: Path | None = None,
                    backup_dir: Path | None = None) -> Path | None:
    """
    Aplica las migraciones de esquema de forma idempotente.

    - Si no faltan columnas ni índices no hace nada (se puede ejecutar dos veces).
    - Si faltan, crea primero un respaldo consistente de la base.
    - No silencia errores: cualquier fallo se propaga al llamador.
    :returns: ruta del respaldo creado, o None si no hubo cambios.
    """
    with target_engine.connect() as conn:
        pendiente = _hay_migraciones_pendientes(conn)
        if not pendiente:
            return None

        # Antes de intentar crear el índice único, comprobar que no haya
        # facturas repetidas por proveedor. No se modifican datos en silencio.
        if (
            _tabla_existe(conn, "compras")
            and not _indice_existe(conn, _INDICE_COMPRAS_FACTURA)
        ):
            duplicados = conn.execute(text(
                "SELECT proveedor_id, numero_factura, COUNT(*) FROM compras "
                "GROUP BY proveedor_id, numero_factura HAVING COUNT(*) > 1 LIMIT 5"
            )).fetchall()
            if duplicados:
                detalle = ", ".join(
                    f"proveedor {row[0]} factura '{row[1]}' ({row[2]} veces)"
                    for row in duplicados
                )
                raise RuntimeError(
                    "No se puede crear el índice único de facturas por proveedor: "
                    f"existen facturas duplicadas ({detalle}). Resuelva los "
                    "duplicados antes de iniciar el sistema."
                )

    if db_path is None:
        db_file = target_engine.url.database
        db_path = (
            Path(db_file)
            if db_file and db_file != ":memory:"
            else None
        )

    respaldo = None
    if db_path is not None and db_path.exists():
        from config import BACKUPS_DIR
        from services.ticket_service import respaldar_base_de_datos

        destino = Path(backup_dir) if backup_dir is not None else Path(BACKUPS_DIR)
        respaldo = respaldar_base_de_datos(db_path, destino)

    with target_engine.begin() as conn:
        if _tabla_existe(conn, "ventas"):
            columnas_ventas = _columnas_tabla(conn, "ventas")
            for col, sql in _COLUMNAS_VENTAS:
                if col not in columnas_ventas:
                    conn.execute(text(sql))

        if _tabla_existe(conn, "usuarios"):
            columnas_usuarios = _columnas_tabla(conn, "usuarios")
            for col, sql in _COLUMNAS_USUARIOS:
                if col not in columnas_usuarios:
                    conn.execute(text(sql))

        if _tabla_existe(conn, "sesiones_caja"):
            columnas_caja = _columnas_tabla(conn, "sesiones_caja")
            for col, sql in _COLUMNAS_SESIONES_CAJA:
                if col not in columnas_caja:
                    conn.execute(text(sql))

        if _tabla_existe(conn, "compras"):
            columnas_compras = _columnas_tabla(conn, "compras")
            for col, sql in _COLUMNAS_COMPRAS:
                if col not in columnas_compras:
                    conn.execute(text(sql))
            if not _indice_existe(conn, _INDICE_COMPRAS_FACTURA):
                conn.execute(text(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS {_INDICE_COMPRAS_FACTURA} "
                    "ON compras (proveedor_id, numero_factura)"
                ))

        for nombre, tabla, columnas in _indices_rendimiento_faltantes(conn):
            conn.execute(text(
                f"CREATE INDEX IF NOT EXISTS {nombre} ON {tabla} ({columnas})"
            ))

    return respaldo


def init_db():
    """Crea todas las tablas y siembra datos iniciales si la BD está vacía."""
    import models  # noqa: importación necesaria para registrar los modelos

    Base.metadata.create_all(engine)
    _migrar_esquema(engine)
    _seed(SessionLocal())


def _seed(session):
    """Inserta registros mínimos para arrancar el sistema."""
    from models.usuario import Usuario
    from models.categoria import Categoria
    import hashlib

    try:
        # Usuario admin por defecto
        if not session.query(Usuario).first():
            admin = Usuario(
                username="admin",
                password_hash=hashlib.sha256(b"admin123").hexdigest(),
                nombre_completo="Administrador",
                rol="admin",
                activo=True,
            )
            session.add(admin)

        # Categorías predeterminadas para Mini Market
        categorias_default = [
            ("General", "Productos generales y varios"),
            ("Bebidas y Refrescos", "Gaseosas, jugos, aguas y energizantes"),
            ("Snacks y Golosinas", "Galletas, papas, chocolates y dulces"),
            ("Abarrotes y Despensa", "Arroz, azúcar, fideos, aceites y conservas"),
            ("Lácteos y Huevos", "Leches, yogures, quesos y mantequillas"),
            ("Panadería y Galletas", "Panes, tostadas y bollería"),
            ("Embutidos y Fiambres", "Jamones, salchichas y embutidos"),
            ("Limpieza del Hogar", "Detergentes, lavavajillas y desinfectantes"),
            ("Cuidado Personal", "Jabones, champús, pastas dentales y aseo"),
            ("Licores y Cervezas", "Cervezas, vinos y bebidas alcohólicas"),
            ("Frutas y Verduras", "Productos frescos del día"),
            ("Bazar y Varios", "Pilas, encendedores, bolsas y artículos de bazar"),
        ]

        nombres_existentes = {c[0].strip().lower() for c in session.query(Categoria.nombre).all()}
        for nombre, desc in categorias_default:
            if nombre.strip().lower() not in nombres_existentes:
                session.add(Categoria(nombre=nombre, descripcion=desc))

        session.commit()
    except Exception:
        session.rollback()
    finally:
        session.close()
