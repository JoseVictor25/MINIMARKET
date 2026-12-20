"""
tools/generar_datos_sinteticos.py – Genera una base SQLite de prueba con
volumen realista para medir rendimiento (Fase 2 y prueba de carga #17).

Uso:
    python tools/generar_datos_sinteticos.py RUTA_SALIDA [--ventas N] [--productos N]

La base se crea con el metadato de los modelos actuales de la aplicación.
Nunca escribe la base real del usuario (config.DB_PATH) y se niega a
sobrescribir un archivo existente.
"""
from __future__ import annotations

import argparse
import random
import sys
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config  # noqa: E402


def _validar_destino(destino: Path) -> Path:
    destino = Path(destino).expanduser().resolve()
    real = Path(config.DB_PATH).expanduser().resolve()
    if destino == real or (destino.exists() and real.exists() and destino.samefile(real)):
        raise ValueError(
            "La ruta de salida es la base de datos real del usuario; "
            "elija otra ruta para los datos sintéticos."
        )
    if destino.exists():
        raise FileExistsError(f"El archivo ya existe y no se sobrescribe: {destino}")
    if not destino.parent.exists():
        destino.parent.mkdir(parents=True, exist_ok=True)
    return destino


def _insertar_muchos(conn, tabla, filas: list[dict], tamano_lote: int = 5000) -> None:
    for inicio in range(0, len(filas), tamano_lote):
        lote = filas[inicio:inicio + tamano_lote]
        if lote:
            conn.execute(tabla.insert(), lote)


def generar(ruta_salida: str | Path, num_ventas: int = 50_000,
            num_productos: int = 20_000, semilla: int = 20261218) -> Path:
    from sqlalchemy import create_engine, event

    import models  # noqa: F401  (registra los modelos y sus tablas)
    from database import Base

    destino = _validar_destino(Path(ruta_salida))
    rng = random.Random(semilla)
    ahora = datetime.now()

    engine = create_engine(
        f"sqlite:///{destino}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _fk(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)

    categorias = [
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

    usuarios = [
        {"id": 1, "username": "admin", "password_hash": "0" * 64,
         "nombre_completo": "Administrador", "rol": "admin", "activo": True},
        {"id": 2, "username": "cajero1", "password_hash": "0" * 64,
         "nombre_completo": "Cajero Uno", "rol": "cajero", "activo": True},
        {"id": 3, "username": "cajero2", "password_hash": "0" * 64,
         "nombre_completo": "Cajero Dos", "rol": "cajero", "activo": True},
    ]

    clientes = [
        {"id": i + 1, "nit": f"900{i:06d}", "razon_social": f"Cliente Sintético {i + 1}",
         "telefono": None, "direccion": None}
        for i in range(20)
    ]

    proveedores = [
        {"id": i + 1, "nit": f"800{i:06d}", "razon_social": f"Proveedor Sintético {i + 1}",
         "telefono": None, "direccion": None}
        for i in range(10)
    ]

    palabras = [
        "Arroz", "Azúcar", "Fideo", "Aceite", "Leche", "Café", "Té", "Galleta",
        "Gaseosa", "Agua", "Jabón", "Detergente", "Cerveza", "Pan", "Queso",
        "Jamón", "Salchicha", "Atún", "Lenteja", "Harina", "Salsa", "Yogur",
    ]
    unidades = ["UN", "KG", "LT"]

    productos_tabla = models.Producto.__table__
    productos_filas: list[dict] = []
    productos_info: list[tuple[int, int]] = []  # (precio_venta_c, categoria_id)
    for i in range(1, num_productos + 1):
        compra_c = rng.randint(100, 200_000)
        venta_c = max(compra_c + 50, int(round(compra_c * rng.uniform(1.15, 1.60))))
        cat_id = (i % len(categorias)) + 1
        productos_filas.append({
            "id": i,
            "codigo_barras": f"P{i:07d}",
            "descripcion": f"{rng.choice(palabras)} sintético {i}",
            "unidad_medida": rng.choice(unidades),
            "precio_compra_c": compra_c,
            "precio_venta_c": venta_c,
            "stock_actual_m": rng.randint(0, 500_000),
            "stock_minimo_m": rng.randint(1_000, 20_000),
            "activo": rng.random() < 0.95,
            "categoria_id": cat_id,
        })
        productos_info.append((venta_c, cat_id))

    sesiones_filas = []
    for i in range(1, 61):
        apertura = ahora - timedelta(days=rng.randint(0, 365),
                                     hours=rng.randint(0, 8))
        cerrada = i % 5 != 0
        sesiones_filas.append({
            "id": i,
            "usuario_id": rng.randint(1, 3),
            "fecha_apertura": apertura,
            "fecha_cierre": (apertura + timedelta(hours=9)) if cerrada else None,
            "turno": rng.choice(["Mañana", "Tarde", "Noche"]),
            "estado": "cerrada" if cerrada else "abierta",
            "monto_inicial_c": rng.randint(10_000, 100_000),
            "monto_final_efectivo_c": None,
            "diferencia_c": None,
            "observacion": None,
            "observacion_cierre": None,
        })

    ventas_tabla = models.Venta.__table__
    detalles_venta_tabla = models.DetalleVenta.__table__
    ventas_filas: list[dict] = []
    detalles_venta_filas: list[dict] = []
    detalle_id = 1
    venta_id = 1
    for n in range(num_ventas):
        dias_atras = rng.randint(0, 364)
        if n % 100 == 0:
            dias_atras = 0
        fecha = ahora - timedelta(days=dias_atras)
        fecha = fecha.replace(
            hour=rng.randint(7, 22),
            minute=rng.randint(0, 59),
            second=rng.randint(0, 59),
            microsecond=0,
        )
        anulada = rng.random() < 0.04
        n_detalles = rng.randint(1, 5)
        elegidos = rng.sample(range(1, num_productos + 1), min(n_detalles, num_productos))
        total_c = 0
        detalles_locales = []
        for pid in elegidos:
            cantidad = rng.randint(1, 5)
            precio_c = productos_info[pid - 1][0]
            total_c += cantidad * precio_c
            detalles_locales.append({
                "id": detalle_id,
                "venta_id": venta_id,
                "producto_id": pid,
                "cantidad_m": cantidad * 1000,
                "precio_unitario_c": precio_c,
            })
            detalle_id += 1

        sorteo = rng.random()
        if sorteo < 0.55:
            metodo = "efectivo"
        elif sorteo < 0.75:
            metodo = "qr"
        elif sorteo < 0.85:
            metodo = "tarjeta"
        else:
            metodo = "mixto"

        observacion = None
        qr_confirmado = metodo == "qr"
        monto_qr_c = None
        monto_efectivo_c = None
        if metodo == "mixto":
            qr_c = rng.randint(int(total_c * 0.2), max(int(total_c * 0.2), int(total_c * 0.8)))
            ef_c = total_c - qr_c
            observacion = (
                f"Pago Mixto: QR Bs {qr_c / 100:.2f} + Efectivo Bs {ef_c / 100:.2f}"
            )
            monto_qr_c = qr_c
            monto_efectivo_c = ef_c
            qr_confirmado = True

        venta = {
            "id": venta_id,
            "numero_transaccion": venta_id,
            "fecha": fecha,
            "estado": "anulada" if anulada else "completada",
            "metodo_pago": metodo,
            "observacion": observacion,
            "qr_confirmado": qr_confirmado,
            "referencia_pago": None,
            "comprobante_pago": None,
            "metodo_pago_original": None,
            "motivo_edicion": None,
            "fecha_edicion": None,
            "editado_por_id": None,
            "motivo_anulacion": "Venta anulada sintética" if anulada else None,
            "fecha_anulacion": (fecha + timedelta(minutes=5)) if anulada else None,
            "anulado_por_id": 1 if anulada else None,
            "monto_qr_c": monto_qr_c,
            "monto_efectivo_c": monto_efectivo_c,
            "usuario_id": rng.randint(1, 3),
            "cliente_id": rng.choice([None, None, None] + list(range(1, 21))),
            "sesion_caja_id": rng.randint(1, 60),
        }
        ventas_filas.append(venta)
        detalles_venta_filas.extend(detalles_locales)
        venta_id += 1

    compras_tabla = models.Compra.__table__
    detalles_compra_tabla = models.DetalleCompra.__table__
    compras_filas: list[dict] = []
    detalles_compra_filas: list[dict] = []
    num_compras = max(100, num_ventas // 100)
    detalle_compra_id = 1
    for i in range(1, num_compras + 1):
        compra_id = i
        fecha_compra = ahora - timedelta(days=rng.randint(0, 364))
        fecha_compra = fecha_compra.replace(
            hour=rng.randint(8, 18), minute=rng.randint(0, 59),
            second=0, microsecond=0,
        )
        proveedor_id = rng.randint(1, len(proveedores))
        compras_filas.append({
            "id": compra_id,
            "numero_factura": f"F-{i:06d}",
            "fecha": fecha_compra,
            "observacion": "Compra sintética",
            "estado": "completada",
            "motivo_anulacion": None,
            "fecha_anulacion": None,
            "anulado_por_id": None,
            "usuario_id": 1,
            "proveedor_id": proveedor_id,
        })
        for pid in rng.sample(range(1, num_productos + 1), min(rng.randint(1, 3), num_productos)):
            cantidad = rng.randint(1, 50)
            precio_c = productos_info[pid - 1][0]  # usar valor de venta como referencia
            detalles_compra_filas.append({
                "id": detalle_compra_id,
                "compra_id": compra_id,
                "producto_id": pid,
                "cantidad_m": cantidad * 1000,
                "precio_unitario_c": max(50, int(precio_c * 0.8)),
            })
            detalle_compra_id += 1

    ajustes_tabla = models.AjusteInventario.__table__
    ajustes_filas = []
    num_ajustes = max(200, num_ventas // 50)
    for i in range(1, num_ajustes + 1):
        fecha_ajuste = ahora - timedelta(days=rng.randint(0, 364))
        ajustes_filas.append({
            "id": i,
            "fecha": fecha_ajuste.replace(hour=rng.randint(8, 20), minute=0, second=0, microsecond=0),
            "tipo": rng.choice(["entrada", "salida"]),
            "motivo": "Ajuste sintético",
            "cantidad_m": rng.randint(1000, 10_000),
            "producto_id": rng.randint(1, num_productos),
            "usuario_id": 1,
        })

    with engine.begin() as conn:
        conn.execute(models.Categoria.__table__.insert(), [
            {"id": i + 1, "nombre": nombre, "descripcion": desc}
            for i, (nombre, desc) in enumerate(categorias)
        ])
        conn.execute(models.Usuario.__table__.insert(), usuarios)
        conn.execute(models.Cliente.__table__.insert(), clientes)
        conn.execute(models.Proveedor.__table__.insert(), proveedores)
        _insertar_muchos(conn, productos_tabla, productos_filas)
        conn.execute(models.SesionCaja.__table__.insert(), sesiones_filas)
        _insertar_muchos(conn, ventas_tabla, ventas_filas)
        _insertar_muchos(conn, detalles_venta_tabla, detalles_venta_filas)
        _insertar_muchos(conn, compras_tabla, compras_filas)
        _insertar_muchos(conn, detalles_compra_tabla, detalles_compra_filas)
        _insertar_muchos(conn, ajustes_tabla, ajustes_filas)

    engine.dispose()
    print(
        f"Base sintética creada en {destino}: "
        f"{num_productos} productos, {num_ventas} ventas "
        f"({len(detalles_venta_filas)} líneas de venta), "
        f"{num_compras} compras, {num_ajustes} ajustes."
    )
    return destino


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Genera una base sintética para pruebas de rendimiento.")
    parser.add_argument("salida", help="Ruta del archivo .db a crear")
    parser.add_argument("--ventas", type=int, default=50_000)
    parser.add_argument("--productos", type=int, default=20_000)
    parser.add_argument("--semilla", type=int, default=20261218)
    args = parser.parse_args(argv)
    try:
        generar(args.salida, num_ventas=args.ventas, num_productos=args.productos, semilla=args.semilla)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
