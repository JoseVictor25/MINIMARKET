"""
tests/test_redondeo_cantidades.py – Pruebas para el punto #15 (Redondeo y cantidades).

Cubre:
  - Redondeo explícito ROUND_HALF_UP en conversiones y setters.
  - Restricción de fracciones: unidades como "UN", "CJ" rechazan decimales,
    mientras que "KG", "GR", "LT", "ML" permiten fracciones (hasta 3 decimales).
  - Precisión de subtotales y cantidades.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from decimal import Decimal
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models  # noqa: F401
from database import Base
from models.caja import _a_centavos
from models.categoria import Categoria
from models.producto import Producto, UNIDADES_CON_FRACCION
from models.proveedor import Proveedor
from models.usuario import Usuario
from models.venta import Venta
from services.compra_service import registrar_compra
from services.reporte_service import obtener_metricas_generales
from services.venta_service import anular_venta, registrar_venta
from services.inventario_service import validar_cantidad_positiva, ajustar_stock


@pytest.fixture()
def db_session(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'redondeo.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = Session()

    admin = Usuario(
        username="admin", nombre_completo="Admin", rol="admin", activo=True,
    )
    admin.set_password("Clave123")
    cat = Categoria(nombre="General", descripcion="")
    session.add_all([admin, cat])
    session.flush()

    try:
        yield session, admin, cat
    finally:
        session.close()
        engine.dispose()


def test_unidades_con_fraccion_catalogo():
    assert "KG" in UNIDADES_CON_FRACCION
    assert "LT" in UNIDADES_CON_FRACCION
    assert "GR" in UNIDADES_CON_FRACCION
    assert "ML" in UNIDADES_CON_FRACCION
    assert "UN" not in UNIDADES_CON_FRACCION
    assert "CJ" not in UNIDADES_CON_FRACCION


def test_restriccion_fracciones_por_unidad_medida(db_session):
    session, admin, cat = db_session

    prod_un = Producto(
        codigo_barras="UN01",
        descripcion="Refresco 2L",
        categoria_id=cat.id,
        unidad_medida="UN",
        precio_compra_bs=Decimal("10.00"),
        precio_venta_bs=Decimal("15.00"),
        stock_actual=Decimal("10"),
        stock_minimo=Decimal("1"),
        activo=True,
    )
    prod_kg = Producto(
        codigo_barras="KG01",
        descripcion="Queso",
        categoria_id=cat.id,
        unidad_medida="KG",
        precio_compra_bs=Decimal("40.00"),
        precio_venta_bs=Decimal("55.00"),
        stock_actual=Decimal("10.000"),
        stock_minimo=Decimal("1"),
        activo=True,
    )
    session.add_all([prod_un, prod_kg])
    session.commit()

    # Producto UN rechaza fracciones
    with pytest.raises(ValueError, match="no admite cantidades fraccionarias"):
        validar_cantidad_positiva(Decimal("1.5"), producto=prod_un)

    # Producto UN acepta enteros
    cant, cant_m = validar_cantidad_positiva(Decimal("2"), producto=prod_un)
    assert cant == Decimal("2")
    assert cant_m == 2000

    # Producto KG acepta fracciones (hasta 3 decimales)
    cant_kg, kg_m = validar_cantidad_positiva(Decimal("1.250"), producto=prod_kg)
    assert cant_kg == Decimal("1.250")
    assert kg_m == 1250


def test_redondeo_half_up_en_setters_y_conversiones(db_session):
    session, admin, cat = db_session
    prod = Producto(
        codigo_barras="RD01",
        descripcion="Producto Redondeo",
        categoria_id=cat.id,
        unidad_medida="UN",
        precio_compra_bs=Decimal("10.236"),  # Redondea a 10.24 en centavos
        precio_venta_bs=Decimal("15.124"),   # Redondea a 15.12 en centavos
        stock_actual=Decimal("5.5678"),      # Redondea milésimas
        stock_minimo=Decimal("1"),
        activo=True,
    )
    session.add(prod)
    session.commit()

    assert prod._precio_compra_c == 1024
    assert prod.precio_compra_bs == Decimal("10.24")
    assert prod._precio_venta_c == 1512
    assert prod.precio_venta_bs == Decimal("15.12")
    assert prod._stock_actual_m == 5568  # 5.5678 -> 5.568 -> 5568 milésimas


def test_registrar_venta_respeta_fracciones(db_session):
    session, admin, cat = db_session
    prod_un = Producto(
        codigo_barras="VUN01",
        descripcion="Galleta",
        categoria_id=cat.id,
        unidad_medida="UN",
        precio_compra_bs=Decimal("2.00"),
        precio_venta_bs=Decimal("3.50"),
        stock_actual=Decimal("10"),
        stock_minimo=Decimal("1"),
        activo=True,
    )
    session.add(prod_un)
    session.commit()

    # Venta con cantidad fraccionaria en producto "UN" debe fallar
    with pytest.raises(ValueError, match="no admite cantidades fraccionarias"):
        registrar_venta(
            session,
            admin,
            [{"producto": prod_un, "cantidad": Decimal("1.5")}],
        )


def test_subtotales_se_redondean_al_guardar_y_coinciden_con_reportes(db_session):
    session, admin, cat = db_session
    prod_kg = Producto(
        codigo_barras="SUB01",
        descripcion="Especia",
        categoria_id=cat.id,
        unidad_medida="KG",
        precio_compra_bs=Decimal("0.01"),
        precio_venta_bs=Decimal("0.01"),
        stock_actual=Decimal("10"),
        stock_minimo=Decimal("1"),
        activo=True,
    )
    session.add(prod_kg)
    session.commit()

    # Dos líneas de 0.5 × 0.01 = 0.005 Bs. Cada subtotal redondea a 0.01;
    # el total del ticket es 0.02, no el 0.01 de redondear la suma cruda.
    venta = registrar_venta(
        session,
        admin,
        [
            {"producto": prod_kg, "cantidad": Decimal("0.5")},
            {"producto": prod_kg, "cantidad": Decimal("0.5")},
        ],
    )
    session.commit()

    subtotales = [d.subtotal_bs for d in venta.detalles]
    assert subtotales == [Decimal("0.01"), Decimal("0.01")]
    assert venta.total_bs == Decimal("0.02")

    hoy = datetime.now()
    inicio = hoy.replace(hour=0, minute=0, second=0, microsecond=0)
    fin = inicio + timedelta(days=1) - timedelta(seconds=1)
    metricas = obtener_metricas_generales(session, inicio, fin)
    assert metricas["total_ventas"] == venta.total_bs == Decimal("0.02")


def test_caja_centavos_usa_redondeo_half_up():
    assert _a_centavos(Decimal("1.005")) == 101
    assert _a_centavos(Decimal("2.675")) == 268
    assert _a_centavos("10.235") == 1024
    assert _a_centavos(None) == 0


def test_anular_venta_fraccionaria_restaura_stock(db_session):
    session, admin, cat = db_session
    prod_kg = Producto(
        codigo_barras="ANU01",
        descripcion="Queso",
        categoria_id=cat.id,
        unidad_medida="KG",
        precio_compra_bs=Decimal("10.00"),
        precio_venta_bs=Decimal("20.00"),
        stock_actual=Decimal("10"),
        stock_minimo=Decimal("1"),
        activo=True,
    )
    session.add(prod_kg)
    session.commit()

    venta = registrar_venta(
        session,
        admin,
        [{"producto": prod_kg, "cantidad": Decimal("1.250")}],
    )
    session.commit()
    venta_id = venta.id
    assert session.get(Producto, prod_kg.id).stock_actual == Decimal("8.75")

    venta = session.get(Venta, venta_id)
    anular_venta(session, venta, admin, "Error de cobro")
    session.commit()
    session.expire_all()

    assert session.get(Venta, venta_id).estado == Venta.ESTADO_ANULADA
    assert session.get(Producto, prod_kg.id).stock_actual == Decimal("10.000")


def test_compra_rechaza_fracciones_solo_en_unidades_que_no_las_admiten(db_session):
    session, admin, cat = db_session
    prov = Proveedor(nit="900-1", razon_social="Proveedor")
    prod_un = Producto(
        codigo_barras="CUN01",
        descripcion="Galleta",
        categoria_id=cat.id,
        unidad_medida="UN",
        precio_compra_bs=Decimal("5.00"),
        precio_venta_bs=Decimal("8.00"),
        stock_actual=Decimal("10"),
        stock_minimo=Decimal("1"),
        activo=True,
    )
    prod_kg = Producto(
        codigo_barras="CKG01",
        descripcion="Arroz a granel",
        categoria_id=cat.id,
        unidad_medida="KG",
        precio_compra_bs=Decimal("5.00"),
        precio_venta_bs=Decimal("8.00"),
        stock_actual=Decimal("10"),
        stock_minimo=Decimal("1"),
        activo=True,
    )
    session.add_all([prov, prod_un, prod_kg])
    session.commit()

    with pytest.raises(ValueError, match="no admite cantidades fraccionarias"):
        registrar_compra(
            session,
            admin,
            prov,
            "F-001",
            [{
                "producto": prod_un,
                "cantidad": Decimal("1.5"),
                "precio_unitario_bs": Decimal("5.00"),
            }],
        )

    compra = registrar_compra(
        session,
        admin,
        prov,
        "F-002",
        [{
            "producto": prod_kg,
            "cantidad": Decimal("1.250"),
            "precio_unitario_bs": Decimal("4.00"),
        }],
    )
    session.commit()
    assert compra.total_bs == Decimal("5.00")
    session.expire_all()
    assert session.get(Producto, prod_kg.id).stock_actual == Decimal("11.25")
