"""Punto 10: reportes y resumen de caja con agregación SQL exacta."""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from database import Base
import models  # noqa: F401
from models.categoria import Categoria
from models.producto import Producto
from models.usuario import Usuario
from models.venta import DetalleVenta, Venta
from services.caja_service import abrir_caja, obtener_resumen_caja
from services.reporte_service import (
    exportar_ventas_csv,
    generar_reporte_pdf,
    obtener_desglose_metodos_pago,
    obtener_metricas_generales,
    obtener_rendimiento_cajeros,
    obtener_top_productos,
    obtener_ventas_cronologicas,
)


class ReportesAgregacionSQLTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.engine = create_engine(
            f"sqlite:///{self.tmp_path / 'reportes.db'}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine, autoflush=False, autocommit=False,
            expire_on_commit=False,
        )
        self.inicio = datetime(2026, 3, 10, 0, 0, 0)
        self.fin = datetime(2026, 3, 11, 23, 59, 59)
        self.dia1 = datetime(2026, 3, 10, 10, 15, 0)
        self.dia2 = datetime(2026, 3, 11, 15, 30, 0)

        s = self.Session()
        try:
            u1 = Usuario(username="ana", nombre_completo="Ana Cajera", rol="cajero", activo=True)
            u1.set_password("Clave123")
            u2 = Usuario(username="beto", nombre_completo="Beto Cajero", rol="cajero", activo=True)
            u2.set_password("Clave123")
            cat = Categoria(nombre="Abarrotes", descripcion="")
            s.add_all([u1, u2, cat])
            s.flush()
            self.u1_id, self.u2_id, self.cat_id = u1.id, u2.id, cat.id

            p1 = Producto(
                codigo_barras="P001", descripcion="Arroz", unidad_medida="UN",
                _precio_compra_c=700, _precio_venta_c=1234,
                _stock_actual_m=100_000, _stock_minimo_m=1_000,
                activo=True, categoria_id=cat.id,
            )
            p2 = Producto(
                codigo_barras="P002", descripcion="Fideo", unidad_medida="UN",
                _precio_compra_c=30, _precio_venta_c=99,
                _stock_actual_m=100_000, _stock_minimo_m=1_000,
                activo=True, categoria_id=cat.id,
            )
            s.add_all([p1, p2])
            s.flush()
            self.p1_id, self.p2_id = p1.id, p2.id
            caja = abrir_caja(
                s, u1.id, turno="Mañana", monto_inicial_bs=Decimal("100.00")
            )
            s.flush()
            self.caja_id = caja.id
            s.commit()
        finally:
            s.close()

        s = self.Session()
        try:
            # V1: efectivo, dos detalles con fracciones de centavo.
            self._crear_venta(
                s, 1001, self.dia1, self.u1_id, "efectivo",
                [(self.p1_id, 1500, 1234), (self.p2_id, 333, 99)],
                sesion_caja_id=self.caja_id,
            )
            # V2: QR.
            self._crear_venta(
                s, 1002, datetime(2026, 3, 10, 11, 5), self.u2_id, "qr",
                [(self.p1_id, 2000, 1000)],
                sesion_caja_id=self.caja_id,
            )
            # V3: mixto con montos estructurados (QR 5.50 + Efectivo 4.50).
            self._crear_venta(
                s, 1003, self.dia2, self.u1_id, "mixto",
                [(self.p2_id, 1000, 1000)],
                observacion="Pago Mixto: QR Bs 5.50 + Efectivo Bs 4.50",
                monto_qr_bs=Decimal("5.50"), monto_efectivo_bs=Decimal("4.50"),
                sesion_caja_id=self.caja_id,
            )
            # V4: mixto sin montos estructurados -> todo a efectivo.
            self._crear_venta(
                s, 1004, datetime(2026, 3, 11, 16, 0), self.u2_id, "mixto",
                [(self.p1_id, 500, 1000)],
                observacion="Pago mixto sin desglose",
                sesion_caja_id=self.caja_id,
            )
            # V7: venta completada sin detalles (cuenta como transacción).
            self._crear_venta(
                s, 1007, datetime(2026, 3, 11, 17, 0), self.u2_id, "tarjeta",
                [], sesion_caja_id=self.caja_id,
            )
            # V5: anulada dentro del período, no debe contar.
            self._crear_venta(
                s, 1005, datetime(2026, 3, 10, 10, 30), self.u1_id, "efectivo",
                [(self.p1_id, 9000, 9999)],
                estado=Venta.ESTADO_ANULADA, sesion_caja_id=self.caja_id,
            )
            # V6: antes del período.
            self._crear_venta(
                s, 1006, datetime(2026, 3, 9, 23, 59), self.u2_id, "efectivo",
                [(self.p1_id, 1000, 1000)],
            )
            # V8: después del período.
            self._crear_venta(
                s, 1008, datetime(2026, 3, 12, 0, 0), self.u1_id, "efectivo",
                [(self.p2_id, 2000, 500)],
            )
            s.commit()
        finally:
            s.close()

    def tearDown(self):
        self.engine.dispose()
        self.tmp.cleanup()

    @staticmethod
    def _crear_venta(session, numero, fecha, usuario_id, metodo, detalles,
                     observacion=None, estado=Venta.ESTADO_COMPLETADA,
                     sesion_caja_id=None, monto_qr_bs=None,
                     monto_efectivo_bs=None):
        venta = Venta(
            numero_transaccion=numero,
            fecha=fecha,
            estado=estado,
            metodo_pago=metodo,
            observacion=observacion,
            qr_confirmado=False,
            usuario_id=usuario_id,
            sesion_caja_id=sesion_caja_id,
        )
        if monto_qr_bs is not None:
            venta.monto_qr_bs = monto_qr_bs
        if monto_efectivo_bs is not None:
            venta.monto_efectivo_bs = monto_efectivo_bs
        session.add(venta)
        session.flush()
        for producto_id, cantidad_m, precio_c in detalles:
            session.add(DetalleVenta(
                venta_id=venta.id,
                producto_id=producto_id,
                _cantidad_m=cantidad_m,
                _precio_unitario_c=precio_c,
            ))
        session.flush()
        return venta

    def _capturar_selects(self, funcion):
        consultas = []

        def capturar(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().lower().startswith("select"):
                consultas.append(statement)

        event.listen(self.engine, "before_cursor_execute", capturar)
        try:
            resultado = funcion()
        finally:
            event.remove(self.engine, "before_cursor_execute", capturar)
        return resultado, consultas

    def test_metricas_generales_sql_coinciden_con_ticket(self):
        with self.Session() as s:
            ventas = (
                s.query(Venta)
                .filter(
                    Venta.fecha >= self.inicio,
                    Venta.fecha <= self.fin,
                    Venta.estado == Venta.ESTADO_COMPLETADA,
                )
                .all()
            )
            total_ticket = sum((v.total_bs for v in ventas), Decimal("0.00"))
            self.assertEqual(total_ticket, Decimal("53.84"))

            metricas, consultas = self._capturar_selects(
                lambda: obtener_metricas_generales(s, self.inicio, self.fin)
            )
            self.assertEqual(len(consultas), 1)
            self.assertEqual(metricas["total_ventas"], total_ticket)
            self.assertEqual(metricas["costo_total"], Decimal("28.3999"))
            self.assertEqual(metricas["ganancia_estimada"], Decimal("25.4401"))
            self.assertEqual(metricas["cant_transacciones"], 5)
            self.assertEqual(metricas["unidades_vendidas"], Decimal("5.333"))
            self.assertEqual(
                metricas["ticket_promedio"], Decimal("53.84") / Decimal(5)
            )
            self.assertEqual(
                metricas["margen_porcentaje"],
                Decimal("25.4401") / Decimal("53.84") * Decimal("100.00"),
            )

            propias = obtener_metricas_generales(s, self.inicio, self.fin, self.u1_id)
            self.assertEqual(propias["cant_transacciones"], 2)
            self.assertEqual(propias["total_ventas"], Decimal("28.84"))
            self.assertEqual(propias["unidades_vendidas"], Decimal("2.833"))
            self.assertEqual(propias["costo_total"], Decimal("10.8999"))

    def test_ventas_cronologicas_agrupadas_en_sql(self):
        with self.Session() as s:
            mismo_dia, consultas = self._capturar_selects(
                lambda: obtener_ventas_cronologicas(
                    s,
                    datetime(2026, 3, 10, 0, 0, 0),
                    datetime(2026, 3, 10, 23, 59, 59),
                )
            )
            self.assertEqual(len(consultas), 1)
            self.assertEqual(mismo_dia, [
                {"label": "10:00", "total": Decimal("18.84"), "cantidad": 1},
                {"label": "11:00", "total": Decimal("20.00"), "cantidad": 1},
            ])

            varios_dias = obtener_ventas_cronologicas(s, self.inicio, self.fin)
            self.assertEqual(varios_dias, [
                {"label": "10/03", "total": Decimal("38.84"), "cantidad": 2},
                {"label": "11/03", "total": Decimal("15.00"), "cantidad": 3},
            ])

    def test_top_productos_ranking_sql(self):
        with self.Session() as s:
            top, consultas = self._capturar_selects(
                lambda: obtener_top_productos(s, self.inicio, self.fin, limite=10)
            )
            self.assertEqual(len(consultas), 1)
            self.assertEqual([p["producto_id"] for p in top], [self.p1_id, self.p2_id])

            arroz, fideo = top
            self.assertEqual(arroz["codigo"], "P001")
            self.assertEqual(arroz["descripcion"], "Arroz")
            self.assertEqual(arroz["categoria"], "Abarrotes")
            self.assertEqual(arroz["cantidad"], Decimal("4.0"))
            self.assertEqual(arroz["total"], Decimal("43.51"))
            self.assertEqual(arroz["costo"], Decimal("28.00"))
            self.assertEqual(arroz["ganancia"], Decimal("15.51"))

            self.assertEqual(fideo["cantidad"], Decimal("1.333"))
            self.assertEqual(fideo["total"], Decimal("10.33"))
            self.assertEqual(fideo["costo"], Decimal("0.3999"))
            self.assertEqual(fideo["ganancia"], Decimal("9.9301"))

            self.assertEqual(
                sum((p["total"] for p in top), Decimal("0.00")),
                Decimal("53.84"),
            )
            solo_uno = obtener_top_productos(
                s, self.inicio, self.fin, limite=1, usuario_id=self.u1_id
            )
            self.assertEqual(len(solo_uno), 1)
            self.assertEqual(solo_uno[0]["producto_id"], self.p1_id)
            self.assertEqual(solo_uno[0]["total"], Decimal("18.51"))

    def test_desglose_metodos_pago_sql_con_mixtos(self):
        with self.Session() as s:
            pagos, consultas = self._capturar_selects(
                lambda: obtener_desglose_metodos_pago(s, self.inicio, self.fin)
            )
            # Una consulta agrupada + una consulta para el detalle de mixtos.
            self.assertEqual(len(consultas), 2)
            por_metodo = {p["metodo"]: p for p in pagos}
            self.assertEqual(
                por_metodo["efectivo"]["monto"], Decimal("28.34")
            )
            self.assertEqual(por_metodo["efectivo"]["transacciones"], 3)
            self.assertEqual(por_metodo["qr"]["monto"], Decimal("25.50"))
            self.assertEqual(por_metodo["qr"]["transacciones"], 3)
            self.assertEqual(por_metodo["tarjeta"]["monto"], Decimal("0.00"))
            self.assertEqual(por_metodo["tarjeta"]["transacciones"], 1)
            self.assertEqual(por_metodo["otros"]["monto"], Decimal("0.00"))
            self.assertEqual(por_metodo["otros"]["transacciones"], 0)
            self.assertEqual(
                por_metodo["efectivo"]["porcentaje"],
                Decimal("28.34") / Decimal("53.84") * Decimal("100"),
            )
            self.assertEqual(
                por_metodo["qr"]["porcentaje"],
                Decimal("25.50") / Decimal("53.84") * Decimal("100"),
            )

    def test_rendimiento_cajeros_sql(self):
        with self.Session() as s:
            cajeros, consultas = self._capturar_selects(
                lambda: obtener_rendimiento_cajeros(s, self.inicio, self.fin)
            )
            self.assertEqual(len(consultas), 1)
            self.assertEqual([c["usuario_id"] for c in cajeros], [self.u1_id, self.u2_id])

            ana, beto = cajeros
            self.assertEqual(ana["nombre"], "Ana Cajera")
            self.assertEqual(ana["username"], "ana")
            self.assertEqual(ana["total"], Decimal("28.84"))
            self.assertEqual(ana["transacciones"], 2)
            self.assertEqual(
                ana["ticket_promedio"], Decimal("28.84") / Decimal(2)
            )
            self.assertEqual(
                ana["porcentaje"],
                Decimal("28.84") / Decimal("53.84") * Decimal("100"),
            )
            self.assertEqual(beto["total"], Decimal("25.00"))
            self.assertEqual(beto["transacciones"], 3)
            self.assertEqual(beto["ticket_promedio"], Decimal("25.00") / Decimal(3))
            self.assertEqual(
                beto["porcentaje"],
                Decimal("25.00") / Decimal("53.84") * Decimal("100"),
            )

    def test_resumen_caja_sql_con_mixtos_y_misma_clasificacion(self):
        with self.Session() as s:
            resumen, consultas = self._capturar_selects(
                lambda: obtener_resumen_caja(s, self.caja_id)
            )
            # 1 agrupada de ventas + 1 de mixtos + 1 de movimientos de caja
            # (#14, siempre consulta aunque no haya movimientos) + 1 de sesión.
            self.assertEqual(len(consultas), 4)
            self.assertEqual(resumen["base_inicial"], Decimal("100.00"))
            self.assertEqual(resumen["ventas_efectivo"], Decimal("28.34"))
            self.assertEqual(resumen["ventas_qr"], Decimal("25.50"))
            self.assertEqual(resumen["ventas_tarjeta"], Decimal("0.00"))
            self.assertEqual(resumen["ventas_otros"], Decimal("0.00"))
            self.assertEqual(resumen["total_ventas"], Decimal("53.84"))
            self.assertEqual(
                resumen["total_efectivo_esperado"], Decimal("128.34")
            )
            self.assertEqual(resumen["cantidad_ventas"], 5)
            self.assertEqual(resumen["usuario_nombre"], "Ana Cajera")

    def test_pdf_y_csv_usan_consultas_agregadas_y_carga_anticipada(self):
        with self.Session() as s:
            pdf_path = self.tmp_path / "reporte.pdf"
            _, consultas_pdf = self._capturar_selects(
                lambda: generar_reporte_pdf(
                    s, self.inicio, self.fin, destino=pdf_path
                )
            )
            self.assertTrue(pdf_path.exists())
            self.assertGreater(pdf_path.stat().st_size, 1000)
            # 4 funciones del PDF: métricas(1) + pagos(2) + top(1) + cajeros(1).
            self.assertEqual(len(consultas_pdf), 5)

            csv_path = self.tmp_path / "ventas.csv"
            _, consultas_csv = self._capturar_selects(
                lambda: exportar_ventas_csv(
                    s, self.inicio, self.fin, destino=csv_path
                )
            )
            self.assertTrue(csv_path.exists())
            self.assertLessEqual(len(consultas_csv), 2)
            lineas = csv_path.read_text(encoding="utf-8-sig").strip().splitlines()
            self.assertEqual(len(lineas), 6)  # encabezado + 5 líneas de detalle


if __name__ == "__main__":
    unittest.main(verbosity=2)
