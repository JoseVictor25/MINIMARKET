"""
models/compra.py – Cabecera de compra y clase de asociación DetalleCompra.
"""
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime
from sqlalchemy import ForeignKey, Index, Integer, String, DateTime
from sqlalchemy.orm import Mapped, mapped_column, relationship
from database import Base


class DetalleCompra(Base):
    __tablename__ = "detalle_compras"
    __table_args__ = (
        Index("ix_detalle_compras_compra_id", "compra_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    compra_id: Mapped[int] = mapped_column(ForeignKey("compras.id", ondelete="CASCADE"), nullable=False)
    producto_id: Mapped[int] = mapped_column(ForeignKey("productos.id"), nullable=False)

    _cantidad_m: Mapped[int] = mapped_column("cantidad_m", Integer, nullable=False)
    _precio_unitario_c: Mapped[int] = mapped_column("precio_unitario_c", Integer, nullable=False)

    # Presentación comprada (snapshot histórico) y total de línea en centavos.
    # El total de línea es la fuente de verdad: una caja de 12 unidades a
    # 200 Bs no se puede representar exactamente como costo unitario.
    presentacion_id: Mapped[int | None] = mapped_column(
        ForeignKey("presentaciones.id"), nullable=True
    )
    presentacion_nombre: Mapped[str] = mapped_column(
        String(60), nullable=False, default="Unidad"
    )
    _unidades_por_presentacion: Mapped[int] = mapped_column(
        "unidades_por_presentacion", Integer, nullable=False, default=1
    )
    _total_linea_c: Mapped[int | None] = mapped_column(
        "total_linea_c", Integer, nullable=True
    )

    # Relaciones
    compra = relationship("Compra", back_populates="detalles")
    producto = relationship("Producto", back_populates="detalles_compra")
    presentacion = relationship("Presentacion", back_populates="detalles_compra")

    @property
    def cantidad(self) -> Decimal:
        return Decimal(self._cantidad_m) / 1000

    @cantidad.setter
    def cantidad(self, valor):
        self._cantidad_m = int(
            (Decimal(str(valor)) * 1000).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )

    @property
    def precio_unitario_bs(self) -> Decimal:
        return Decimal(self._precio_unitario_c) / 100

    @precio_unitario_bs.setter
    def precio_unitario_bs(self, valor):
        self._precio_unitario_c = int(
            (Decimal(str(valor)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )

    @property
    def unidades_por_presentacion(self) -> int:
        return int(self._unidades_por_presentacion or 1)

    @unidades_por_presentacion.setter
    def unidades_por_presentacion(self, valor):
        self._unidades_por_presentacion = int(valor)

    @property
    def unidades_stock(self) -> Decimal:
        """Unidades que entran al stock: cantidad × unidades por presentación."""
        return Decimal(self._cantidad_m * self.unidades_por_presentacion) / 1000

    @property
    def unidades_stock_m(self) -> int:
        return self._cantidad_m * self.unidades_por_presentacion

    @property
    def total_linea_bs(self) -> Decimal:
        """Total de la línea en Bs; si no se guardó, se deriva de cantidad × precio."""
        if self._total_linea_c is not None:
            return Decimal(self._total_linea_c) / 100
        return (self.cantidad * self.precio_unitario_bs).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    @total_linea_bs.setter
    def total_linea_bs(self, valor):
        numero = Decimal(str(valor))
        self._total_linea_c = int(
            (numero * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )

    @property
    def subtotal_bs(self) -> Decimal:
        return self.total_linea_bs


class Compra(Base):
    __tablename__ = "compras"
    __table_args__ = (
        Index("uq_compras_proveedor_factura", "proveedor_id", "numero_factura", unique=True),
        Index("ix_compras_fecha", "fecha"),
    )

    ESTADO_COMPLETADA = "completada"
    ESTADO_ANULADA = "anulada"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    numero_factura: Mapped[str] = mapped_column(String(50), nullable=False)
    fecha: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.now)
    observacion: Mapped[str | None] = mapped_column(String(300), nullable=True)
    estado: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ESTADO_COMPLETADA,
    )

    # Auditoría de anulación
    motivo_anulacion: Mapped[str | None] = mapped_column(String(300), nullable=True)
    fecha_anulacion: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    anulado_por_id: Mapped[int | None] = mapped_column(ForeignKey("usuarios.id"), nullable=True)

    # FK
    usuario_id: Mapped[int] = mapped_column(ForeignKey("usuarios.id"), nullable=False)
    proveedor_id: Mapped[int] = mapped_column(ForeignKey("proveedores.id"), nullable=False)

    # Relaciones
    usuario = relationship("Usuario", back_populates="compras", foreign_keys=[usuario_id])
    anulado_por = relationship("Usuario", foreign_keys=[anulado_por_id])
    proveedor = relationship("Proveedor", back_populates="compras")
    detalles = relationship("DetalleCompra", back_populates="compra", cascade="all, delete-orphan")

    @property
    def total_bs(self) -> Decimal:
        return sum((d.subtotal_bs for d in self.detalles), Decimal("0.00"))

    def __repr__(self):
        return f"<Compra #{self.numero_factura} {self.total_bs} Bs>"
