"""
models/venta.py – Cabecera de venta y clase de asociación DetalleVenta.

Los totales son propiedades derivadas calculadas desde los detalles.
El precio_unitario_bs en DetalleVenta preserva el precio histórico.
"""
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime
from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, DateTime
from sqlalchemy.orm import Mapped, mapped_column, relationship
from database import Base


class DetalleVenta(Base):
    __tablename__ = "detalle_ventas"
    __table_args__ = (
        Index("ix_detalle_ventas_venta_id", "venta_id"),
        Index("ix_detalle_ventas_producto_id", "producto_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    venta_id: Mapped[int] = mapped_column(ForeignKey("ventas.id", ondelete="CASCADE"), nullable=False)
    producto_id: Mapped[int] = mapped_column(ForeignKey("productos.id"), nullable=False)

    # Cantidad en milésimas (1000 = 1 UN)
    _cantidad_m: Mapped[int] = mapped_column("cantidad_m", Integer, nullable=False)
    # Precio unitario histórico en centavos
    _precio_unitario_c: Mapped[int] = mapped_column("precio_unitario_c", Integer, nullable=False)
    # Costo promedio ponderado del producto al momento de la venta (centavos).
    # Es histórico: no cambia aunque el producto se compre después a otro precio.
    _costo_unitario_c: Mapped[int | None] = mapped_column(
        "costo_unitario_c", Integer, nullable=True
    )
    # True solo en ventas anteriores a la Fase 3 rellenadas con el costo actual.
    costo_aproximado: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )

    # Relaciones
    venta = relationship("Venta", back_populates="detalles")
    producto = relationship("Producto", back_populates="detalles_venta")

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
    def costo_unitario_bs(self) -> Decimal | None:
        """Costo por unidad al momento de la venta (None si no se registró)."""
        if self._costo_unitario_c is None:
            return None
        return Decimal(self._costo_unitario_c) / 100

    @costo_unitario_bs.setter
    def costo_unitario_bs(self, valor):
        numero = Decimal(str(valor))
        self._costo_unitario_c = int(
            (numero * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )

    @property
    def costo_total_bs(self) -> Decimal | None:
        """Costo histórico de la línea (cantidad × costo unitario)."""
        costo = self.costo_unitario_bs
        if costo is None:
            return None
        return self.cantidad * costo

    @property
    def subtotal_bs(self) -> Decimal:
        """Derivado: cantidad × precio_unitario, redondeado a 2 decimales."""
        return (self.cantidad * self.precio_unitario_bs).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )


class Venta(Base):
    __tablename__ = "ventas"
    __table_args__ = (
        Index("ix_ventas_fecha_estado", "fecha", "estado"),
        Index("ix_ventas_usuario_id", "usuario_id"),
        Index("ix_ventas_sesion_caja_id", "sesion_caja_id"),
    )

    # Estados posibles
    ESTADO_COMPLETADA = "completada"
    ESTADO_ANULADA    = "anulada"
    ESTADO_PENDIENTE  = "pendiente"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    numero_transaccion: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)
    fecha: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.now)
    estado: Mapped[str] = mapped_column(String(20), nullable=False, default=ESTADO_COMPLETADA)
    metodo_pago: Mapped[str] = mapped_column(String(30), nullable=False, default="efectivo")
    observacion: Mapped[str | None] = mapped_column(String(300), nullable=True)
    qr_confirmado: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    referencia_pago: Mapped[str | None] = mapped_column(String(100), nullable=True, default=None)
    comprobante_pago: Mapped[str | None] = mapped_column(String(500), nullable=True, default=None)

    # Pago mixto estructurado (#13): montos aplicados a QR y efectivo, en
    # centavos enteros. Solo se llenan en ventas con metodo_pago == "mixto".
    # NULL indica una venta antigua que no se pudo desglosar (se migra una vez).
    _monto_qr_c: Mapped[int | None] = mapped_column("monto_qr_c", Integer, nullable=True)
    _monto_efectivo_c: Mapped[int | None] = mapped_column("monto_efectivo_c", Integer, nullable=True)

    # Auditoría de edición del método de pago (solo administradores)
    metodo_pago_original: Mapped[str | None] = mapped_column(String(30), nullable=True)
    motivo_edicion: Mapped[str | None] = mapped_column(String(300), nullable=True)
    fecha_edicion: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    editado_por_id: Mapped[int | None] = mapped_column(ForeignKey("usuarios.id"), nullable=True)

    # Auditoría de anulación (la observación original se conserva intacta)
    motivo_anulacion: Mapped[str | None] = mapped_column(String(300), nullable=True)
    fecha_anulacion: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    anulado_por_id: Mapped[int | None] = mapped_column(ForeignKey("usuarios.id"), nullable=True)

    # FK
    usuario_id: Mapped[int] = mapped_column(ForeignKey("usuarios.id"), nullable=False)
    cliente_id: Mapped[int | None] = mapped_column(ForeignKey("clientes.id"), nullable=True)
    sesion_caja_id: Mapped[int | None] = mapped_column(ForeignKey("sesiones_caja.id"), nullable=True)

    # Relaciones
    usuario = relationship("Usuario", back_populates="ventas", foreign_keys=[usuario_id])
    editado_por = relationship("Usuario", foreign_keys=[editado_por_id])
    anulado_por = relationship("Usuario", foreign_keys=[anulado_por_id])
    cliente = relationship("Cliente", back_populates="ventas")
    sesion_caja = relationship("SesionCaja", back_populates="ventas")
    detalles = relationship("DetalleVenta", back_populates="venta", cascade="all, delete-orphan")

    @property
    def total_bs(self) -> Decimal:
        """Derivado: suma de subtotales de todos los detalles."""
        return sum((d.subtotal_bs for d in self.detalles), Decimal("0.00"))

    @property
    def monto_qr_bs(self) -> Decimal | None:
        """Monto aplicado por QR en un pago mixto (None si no se registró)."""
        if self._monto_qr_c is None:
            return None
        return Decimal(self._monto_qr_c) / 100

    @monto_qr_bs.setter
    def monto_qr_bs(self, valor):
        if valor is None:
            self._monto_qr_c = None
            return
        self._monto_qr_c = int(
            (Decimal(str(valor)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )

    @property
    def monto_efectivo_bs(self) -> Decimal | None:
        """Monto aplicado en efectivo en un pago mixto (None si no se registró)."""
        if self._monto_efectivo_c is None:
            return None
        return Decimal(self._monto_efectivo_c) / 100

    @monto_efectivo_bs.setter
    def monto_efectivo_bs(self, valor):
        if valor is None:
            self._monto_efectivo_c = None
            return
        self._monto_efectivo_c = int(
            (Decimal(str(valor)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )

    def __repr__(self):
        return f"<Venta #{self.numero_transaccion} {self.estado} {self.total_bs} Bs>"
