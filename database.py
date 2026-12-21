"""
database.py – Motor SQLite + SQLAlchemy.

- Habilita claves foráneas (PRAGMA foreign_keys=ON) en cada conexión.
- Expone SessionLocal para uso directo y get_session() como context manager.
- init_db() crea las tablas si no existen y siembra datos iniciales.
"""
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
import hashlib
import re

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from config import DB_PATH, DEFAULT_ADMIN_PASSWORD
from services.log_service import obtener_logger

logger = obtener_logger("database")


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
    ("monto_qr_c", "ALTER TABLE ventas ADD COLUMN monto_qr_c INTEGER"),
    ("monto_efectivo_c", "ALTER TABLE ventas ADD COLUMN monto_efectivo_c INTEGER"),
)
_COLUMNAS_USUARIOS = (
    ("qr_imagen", "ALTER TABLE usuarios ADD COLUMN qr_imagen VARCHAR(500)"),
    (
        "debe_cambiar_password",
        "ALTER TABLE usuarios ADD COLUMN debe_cambiar_password BOOLEAN NOT NULL DEFAULT 0",
    ),
)
_COLUMNAS_SESIONES_CAJA = (
    ("observacion_cierre", "ALTER TABLE sesiones_caja ADD COLUMN observacion_cierre VARCHAR(300)"),
    ("resumen_cierre_json", "ALTER TABLE sesiones_caja ADD COLUMN resumen_cierre_json TEXT"),
)
_COLUMNAS_COMPRAS = (
    ("estado", "ALTER TABLE compras ADD COLUMN estado VARCHAR(20) NOT NULL DEFAULT 'completada'"),
    ("motivo_anulacion", "ALTER TABLE compras ADD COLUMN motivo_anulacion VARCHAR(300)"),
    ("fecha_anulacion", "ALTER TABLE compras ADD COLUMN fecha_anulacion DATETIME"),
    ("anulado_por_id", "ALTER TABLE compras ADD COLUMN anulado_por_id INTEGER REFERENCES usuarios(id)"),
)
_INDICE_COMPRAS_FACTURA = "uq_compras_proveedor_factura"

# Compras por presentación y costo promedio (Fase 3, corrida 3A).
_COLUMNAS_PRODUCTOS = (
    ("costo_promedio_c", "ALTER TABLE productos ADD COLUMN costo_promedio_c INTEGER"),
)
_COLUMNAS_DETALLE_COMPRAS = (
    ("presentacion_id", "ALTER TABLE detalle_compras ADD COLUMN presentacion_id INTEGER REFERENCES presentaciones(id)"),
    ("presentacion_nombre", "ALTER TABLE detalle_compras ADD COLUMN presentacion_nombre VARCHAR(60) NOT NULL DEFAULT 'Unidad'"),
    ("unidades_por_presentacion", "ALTER TABLE detalle_compras ADD COLUMN unidades_por_presentacion INTEGER NOT NULL DEFAULT 1"),
    ("total_linea_c", "ALTER TABLE detalle_compras ADD COLUMN total_linea_c INTEGER"),
)
_COLUMNAS_DETALLE_VENTAS = (
    ("costo_unitario_c", "ALTER TABLE detalle_ventas ADD COLUMN costo_unitario_c INTEGER"),
    ("costo_aproximado", "ALTER TABLE detalle_ventas ADD COLUMN costo_aproximado BOOLEAN NOT NULL DEFAULT 0"),
)
_SQL_TABLA_PRESENTACIONES = """
    CREATE TABLE IF NOT EXISTS presentaciones (
        id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
        producto_id INTEGER NOT NULL REFERENCES productos(id) ON DELETE CASCADE,
        nombre VARCHAR(60) NOT NULL,
        unidades_por_presentacion INTEGER NOT NULL DEFAULT 1,
        CONSTRAINT uq_presentaciones_producto_nombre UNIQUE (producto_id, nombre)
    )
"""
_SQL_TABLA_MOVIMIENTOS_CAJA = """
    CREATE TABLE IF NOT EXISTS movimientos_caja (
        id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
        sesion_caja_id INTEGER NOT NULL REFERENCES sesiones_caja(id),
        usuario_id INTEGER NOT NULL REFERENCES usuarios(id),
        tipo VARCHAR(30) NOT NULL,
        monto_c INTEGER NOT NULL,
        descripcion VARCHAR(300) NOT NULL,
        fecha DATETIME NOT NULL
    )
"""


def _estadisticas_migracion_vacias() -> dict[str, int]:
    """Contadores de filas afectadas por la migración (para pruebas y reporte)."""
    return {
        "productos_costo_promedio_inicializado": 0,
        "productos_con_presentacion_unidad": 0,
        "detalles_compra_migrados": 0,
        "compras_afectadas": 0,
        "detalles_venta_migrados": 0,
        "ventas_afectadas_costo": 0,
        "ventas_mixtas_migradas": 0,
    }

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
    ("ix_movimientos_caja_sesion_caja_id", "movimientos_caja", "sesion_caja_id"),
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
    if _tabla_existe(conn, "sesiones_caja"):
        if any(
            col not in _columnas_tabla(conn, "sesiones_caja")
            for col, _ in _COLUMNAS_SESIONES_CAJA
        ):
            return True
        if not _tabla_existe(conn, "movimientos_caja"):
            return True
    if _tabla_existe(conn, "compras"):
        if any(
            col not in _columnas_tabla(conn, "compras")
            for col, _ in _COLUMNAS_COMPRAS
        ):
            return True
        if not _indice_existe(conn, _INDICE_COMPRAS_FACTURA):
            return True
    if _tabla_existe(conn, "productos"):
        if not _tabla_existe(conn, "presentaciones"):
            return True
        if any(
            col not in _columnas_tabla(conn, "productos")
            for col, _ in _COLUMNAS_PRODUCTOS
        ):
            return True
        sin_unidad = conn.execute(text(
            "SELECT 1 FROM productos p WHERE NOT EXISTS ("
            "SELECT 1 FROM presentaciones pr WHERE pr.producto_id = p.id "
            "AND pr.nombre = 'Unidad' AND pr.unidades_por_presentacion = 1"
            ") LIMIT 1"
        )).first()
        if sin_unidad is not None:
            return True
    if _tabla_existe(conn, "detalle_compras") and any(
        col not in _columnas_tabla(conn, "detalle_compras")
        for col, _ in _COLUMNAS_DETALLE_COMPRAS
    ):
        return True
    if _tabla_existe(conn, "detalle_ventas"):
        if any(
            col not in _columnas_tabla(conn, "detalle_ventas")
            for col, _ in _COLUMNAS_DETALLE_VENTAS
        ):
            return True
        if conn.execute(text(
            "SELECT 1 FROM detalle_ventas WHERE costo_unitario_c IS NULL LIMIT 1"
        )).first() is not None:
            return True
    if _indices_rendimiento_faltantes(conn):
        return True
    return False


def _migrar_esquema(target_engine, db_path: Path | None = None,
                    backup_dir: Path | None = None,
                    stats: dict | None = None) -> Path | None:
    """
    Aplica las migraciones de esquema de forma idempotente.

    - Si no faltan columnas ni índices no hace nada (se puede ejecutar dos veces).
    - Si faltan, crea primero un respaldo consistente de la base.
    - No silencia errores: cualquier fallo se propaga al llamador.
    :param stats: diccionario opcional donde se informan las filas afectadas.
    :returns: ruta del respaldo creado, o None si no hubo cambios.
    """
    conteo = _estadisticas_migracion_vacias()
    if stats is not None:
        stats.clear()
        stats.update(conteo)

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
        logger.info("Migración pendiente: creando respaldo previo en %s", destino)
        respaldo = respaldar_base_de_datos(db_path, destino)
        logger.info("Respaldo previo creado en %s", respaldo)

    with target_engine.begin() as conn:
        if _tabla_existe(conn, "ventas"):
            columnas_ventas = _columnas_tabla(conn, "ventas")
            for col, sql in _COLUMNAS_VENTAS:
                if col not in columnas_ventas:
                    conn.execute(text(sql))

            # Pago mixto (#13): las ventas anteriores se desglosan una sola vez
            # desde su observación hacia columnas propias (centavos enteros).
            if _tabla_existe(conn, "detalle_ventas"):
                total_expr = (
                    "COALESCE((SELECT SUM(CAST((d.cantidad_m * d.precio_unitario_c "
                    "+ 500) / 1000 AS INTEGER)) FROM detalle_ventas d "
                    "WHERE d.venta_id = v.id), 0)"
                )
            else:
                total_expr = "0"
            filas_mixtas = conn.execute(text(
                "SELECT v.id, v.observacion, "
                + total_expr
                + " FROM ventas v "
                "WHERE LOWER(COALESCE(v.metodo_pago, '')) = 'mixto' "
                "AND v.monto_qr_c IS NULL AND v.monto_efectivo_c IS NULL"
            )).fetchall()
            for venta_id, observacion, total_c in filas_mixtas:
                qr_c = 0
                efectivo_c = int(total_c or 0)
                match = re.search(
                    r"QR Bs\s*([\d\.]+)\s*\+\s*Efectivo Bs\s*([\d\.]+)",
                    observacion or "",
                    re.IGNORECASE,
                )
                if match:
                    try:
                        qr_c = int(
                            (Decimal(match.group(1)) * 100).quantize(
                                Decimal("1"), rounding=ROUND_HALF_UP
                            )
                        )
                        efectivo_c = int(
                            (Decimal(match.group(2)) * 100).quantize(
                                Decimal("1"), rounding=ROUND_HALF_UP
                            )
                        )
                    except InvalidOperation:
                        logger.warning(
                            "No se pudo interpretar el desglose de pago mixto de la "
                            "venta #%s; se asigna todo a efectivo.",
                            venta_id,
                            exc_info=True,
                        )
                        qr_c = 0
                        efectivo_c = int(total_c or 0)
                conn.execute(
                    text(
                        "UPDATE ventas SET monto_qr_c = :qr, "
                        "monto_efectivo_c = :ef WHERE id = :id"
                    ),
                    {"qr": qr_c, "ef": efectivo_c, "id": venta_id},
                )
            conteo["ventas_mixtas_migradas"] = len(filas_mixtas)

        if _tabla_existe(conn, "usuarios"):
            columnas_usuarios = _columnas_tabla(conn, "usuarios")
            agregar_flag_password = "debe_cambiar_password" not in columnas_usuarios
            for col, sql in _COLUMNAS_USUARIOS:
                if col not in columnas_usuarios:
                    conn.execute(text(sql))
            # Al agregar la columna en una base existente, solo se marca como
            # pendiente de cambio a quien conserve el hash de la contraseña
            # inicial por defecto. El resto queda en 0.
            if agregar_flag_password and "password_hash" in columnas_usuarios:
                hash_inicial = hashlib.sha256(
                    DEFAULT_ADMIN_PASSWORD.encode("utf-8")
                ).hexdigest()
                resultado = conn.execute(
                    text(
                        "UPDATE usuarios SET debe_cambiar_password = 1 "
                        "WHERE LOWER(password_hash) = :hash_inicial"
                    ),
                    {"hash_inicial": hash_inicial},
                )
                logger.info(
                    "Usuarios marcados para cambio de contraseña inicial: %s",
                    max(int(resultado.rowcount or 0), 0),
                )

        if _tabla_existe(conn, "sesiones_caja"):
            columnas_caja = _columnas_tabla(conn, "sesiones_caja")
            for col, sql in _COLUMNAS_SESIONES_CAJA:
                if col not in columnas_caja:
                    conn.execute(text(sql))
            if not _tabla_existe(conn, "movimientos_caja"):
                conn.execute(text(_SQL_TABLA_MOVIMIENTOS_CAJA))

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

        # Productos: costo promedio inicial = precio de compra actual.
        if _tabla_existe(conn, "productos"):
            columnas_productos = _columnas_tabla(conn, "productos")
            for col, sql in _COLUMNAS_PRODUCTOS:
                if col not in columnas_productos:
                    conn.execute(text(sql))
            if "costo_promedio_c" in columnas_productos:
                pendientes = conn.execute(text(
                    "SELECT COUNT(*) FROM productos WHERE costo_promedio_c IS NULL"
                )).scalar()
            else:
                pendientes = conn.execute(text(
                    "SELECT COUNT(*) FROM productos"
                )).scalar()
            conn.execute(text(
                "UPDATE productos SET costo_promedio_c = COALESCE(precio_compra_c, 0) "
                "WHERE costo_promedio_c IS NULL"
            ))
            conteo["productos_costo_promedio_inicializado"] = int(pendientes or 0)

        # Presentaciones: cada producto existente recibe "Unidad" (factor 1).
        if _tabla_existe(conn, "productos"):
            if not _tabla_existe(conn, "presentaciones"):
                conn.execute(text(_SQL_TABLA_PRESENTACIONES))
            resultado = conn.execute(text(
                "INSERT OR IGNORE INTO presentaciones "
                "(producto_id, nombre, unidades_por_presentacion) "
                "SELECT id, 'Unidad', 1 FROM productos"
            ))
            conteo["productos_con_presentacion_unidad"] = max(
                int(resultado.rowcount or 0), 0
            )

        # Compras anteriores: se marcan como "Unidad" con factor 1 y su total
        # de línea se calcula una sola vez a partir de cantidad × precio.
        if _tabla_existe(conn, "detalle_compras"):
            columnas_detalle = _columnas_tabla(conn, "detalle_compras")
            for col, sql in _COLUMNAS_DETALLE_COMPRAS:
                if col not in columnas_detalle:
                    conn.execute(text(sql))

            unidad_por_producto: dict[int, int] = {}
            if _tabla_existe(conn, "presentaciones"):
                unidad_por_producto = {
                    int(pid): int(pres_id)
                    for pid, pres_id in conn.execute(text(
                        "SELECT producto_id, id FROM presentaciones "
                        "WHERE nombre = 'Unidad' AND unidades_por_presentacion = 1"
                    )).fetchall()
                }

            filas = conn.execute(text(
                "SELECT id, compra_id, producto_id, cantidad_m, precio_unitario_c "
                "FROM detalle_compras "
                "WHERE presentacion_id IS NULL OR total_linea_c IS NULL"
            )).fetchall()
            compras_afectadas: set[int] = set()
            for detalle_id, compra_id, producto_id, cantidad_m, precio_c in filas:
                total_c = int(
                    (
                        Decimal(int(cantidad_m or 0))
                        * Decimal(int(precio_c or 0))
                        / Decimal(1000)
                    ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                )
                pres_id = unidad_por_producto.get(int(producto_id))
                if pres_id is not None:
                    conn.execute(
                        text(
                            "UPDATE detalle_compras SET presentacion_id = :pres_id, "
                            "presentacion_nombre = 'Unidad', "
                            "unidades_por_presentacion = 1, total_linea_c = :total "
                            "WHERE id = :id"
                        ),
                        {"pres_id": pres_id, "total": total_c, "id": detalle_id},
                    )
                    compras_afectadas.add(int(compra_id))
                else:
                    conn.execute(
                        text(
                            "UPDATE detalle_compras SET total_linea_c = :total "
                            "WHERE id = :id"
                        ),
                        {"total": total_c, "id": detalle_id},
                    )
            conteo["detalles_compra_migrados"] = len(filas)
            conteo["compras_afectadas"] = len(compras_afectadas)

        # Ventas anteriores: se rellena su costo con el costo actual del
        # producto (promedio ponderado vigente) y se marcan como aproximadas.
        if _tabla_existe(conn, "detalle_ventas"):
            columnas_detalle_ventas = _columnas_tabla(conn, "detalle_ventas")
            for col, sql in _COLUMNAS_DETALLE_VENTAS:
                if col not in columnas_detalle_ventas:
                    conn.execute(text(sql))

            pendientes_venta = conn.execute(text(
                "SELECT id, venta_id FROM detalle_ventas "
                "WHERE costo_unitario_c IS NULL"
            )).fetchall()
            if pendientes_venta:
                if _tabla_existe(conn, "productos"):
                    conn.execute(text(
                        "UPDATE detalle_ventas "
                        "SET costo_unitario_c = COALESCE(("
                        "    SELECT COALESCE(p.costo_promedio_c, p.precio_compra_c, 0) "
                        "    FROM productos p WHERE p.id = detalle_ventas.producto_id"
                        "), 0), "
                        "costo_aproximado = 1 "
                        "WHERE costo_unitario_c IS NULL"
                    ))
                else:
                    conn.execute(text(
                        "UPDATE detalle_ventas SET costo_unitario_c = 0, "
                        "costo_aproximado = 1 WHERE costo_unitario_c IS NULL"
                    ))
            conteo["detalles_venta_migrados"] = len(pendientes_venta)
            conteo["ventas_afectadas_costo"] = len({
                int(venta_id) for _detalle_id, venta_id in pendientes_venta
                if venta_id is not None
            })

        for nombre, tabla, columnas in _indices_rendimiento_faltantes(conn):
            conn.execute(text(
                f"CREATE INDEX IF NOT EXISTS {nombre} ON {tabla} ({columnas})"
            ))

    if stats is not None:
        stats.clear()
        stats.update(conteo)
    return respaldo


def init_db():
    """Crea todas las tablas y siembra datos iniciales si la BD está vacía."""
    import models  # noqa: importación necesaria para registrar los modelos

    # Migrar antes de create_all: así el respaldo previo de una base vieja se
    # toma antes de que create_all agregue tablas nuevas.
    _migrar_esquema(engine)
    Base.metadata.create_all(engine)
    _seed(SessionLocal())


def _seed(session):
    """Inserta registros mínimos para arrancar el sistema."""
    from models.usuario import Usuario
    from models.categoria import Categoria

    try:
        # Usuario admin por defecto: hash PBKDF2 y cambio obligatorio al ingresar
        if not session.query(Usuario).first():
            admin = Usuario(
                username="admin",
                nombre_completo="Administrador",
                rol="admin",
                activo=True,
                debe_cambiar_password=True,
            )
            admin.set_password(DEFAULT_ADMIN_PASSWORD)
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
        logger.exception("No se pudieron insertar los datos iniciales de la base.")
        raise
    finally:
        session.close()
