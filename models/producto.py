"""
models/producto.py – Núcleo del inventario.

Los precios y cantidades se almacenan como INTEGER en centavos
para evitar errores de punto flotante.  Las propiedades .precio_*
devuelven Decimal para uso en la lógica de negocio.
"""
from decimal import Decimal, ROUND_HALF_UP
from sqlalchemy import ForeignKey, Index, Integer, String, event
from sqlalchemy.orm import Mapped, mapped_column, relationship
from database import Base

# Unidades de medida que admiten cantidades fraccionarias (kilo, gramo,
# litro y mililitro). Cualquier otra unidad exige cantidades enteras.
UNIDADES_CON_FRACCION = frozenset({"KG", "GR", "LT", "ML"})


def _a_centavos(valor: Decimal | float | str | None) -> int:
    """Convierte Bs a centavos enteros con redondeo ROUND_HALF_UP."""
    if valor is None:
        return 0
    return int((Decimal(str(valor)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _de_centavos(centavos: int | None) -> Decimal:
    """Convierte centavos enteros a Decimal en Bs."""
    if centavos is None:
        return Decimal("0.00")
    return Decimal(centavos) / 100


class Producto(Base):
    __tablename__ = "productos"
    __table_args__ = (
        Index("ix_productos_codigo_barras", "codigo_barras"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    codigo_barras: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    descripcion: Mapped[str] = mapped_column(String(200), nullable=False)
    unidad_medida: Mapped[str] = mapped_column(String(10), nullable=False, default="UN")

    # Precios almacenados en centavos (INTEGER)
    _precio_compra_c: Mapped[int] = mapped_column("precio_compra_c", Integer, nullable=False, default=0)
    _precio_venta_c: Mapped[int] = mapped_column("precio_venta_c", Integer, nullable=False, default=0)
    # Costo promedio ponderado por unidad (centavos). Se recalcula en cada compra.
    _costo_promedio_c: Mapped[int | None] = mapped_column(
        "costo_promedio_c", Integer, nullable=True
    )

    # Stock almacenado en milésimas (1000 = 1 unidad) para permitir fracciones
    _stock_actual_m: Mapped[int] = mapped_column("stock_actual_m", Integer, nullable=False, default=0)
    _stock_minimo_m: Mapped[int] = mapped_column("stock_minimo_m", Integer, nullable=False, default=0)

    activo: Mapped[bool] = mapped_column(Integer, nullable=False, default=True)

    # FK
    categoria_id: Mapped[int] = mapped_column(ForeignKey("categorias.id"), nullable=False)

    # Relaciones
    categoria = relationship("Categoria", back_populates="productos")
    presentaciones = relationship(
        "Presentacion",
        back_populates="producto",
        cascade="all, delete-orphan",
        order_by="Presentacion.id",
    )
    detalles_venta = relationship("DetalleVenta", back_populates="producto")
    detalles_compra = relationship("DetalleCompra", back_populates="producto")
    ajustes = relationship("AjusteInventario", back_populates="producto")

    @property
    def permite_fraccion(self) -> bool:
        """True solo para unidades de medida que admiten decimales."""
        return (self.unidad_medida or "").strip().upper() in UNIDADES_CON_FRACCION

    # ── Propiedades de precio ─────────────────────────────────────────────────
    @property
    def precio_compra_bs(self) -> Decimal:
        return _de_centavos(self._precio_compra_c)

    @precio_compra_bs.setter
    def precio_compra_bs(self, valor):
        self._precio_compra_c = _a_centavos(valor)

    @property
    def precio_venta_bs(self) -> Decimal:
        return _de_centavos(self._precio_venta_c)

    @precio_venta_bs.setter
    def precio_venta_bs(self, valor):
        self._precio_venta_c = _a_centavos(valor)

    @property
    def costo_promedio_bs(self) -> Decimal:
        """Costo promedio ponderado por unidad (o el precio de compra si aún no se fijó)."""
        if self._costo_promedio_c is None:
            return self.precio_compra_bs
        return _de_centavos(self._costo_promedio_c)

    @costo_promedio_bs.setter
    def costo_promedio_bs(self, valor):
        self._costo_promedio_c = _a_centavos(valor)

    # ── Propiedades de stock ──────────────────────────────────────────────────
    @property
    def stock_actual(self) -> Decimal:
        return Decimal(self._stock_actual_m) / 1000

    @stock_actual.setter
    def stock_actual(self, valor):
        self._stock_actual_m = int(
            (Decimal(str(valor)) * 1000).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )

    @property
    def stock_minimo(self) -> Decimal:
        return Decimal(self._stock_minimo_m) / 1000

    @stock_minimo.setter
    def stock_minimo(self, valor):
        self._stock_minimo_m = int(
            (Decimal(str(valor)) * 1000).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )

    @property
    def stock_bajo(self) -> bool:
        return self._stock_actual_m <= self._stock_minimo_m

    def __repr__(self):
        return f"<Producto {self.codigo_barras} - {self.descripcion}>"


@event.listens_for(Producto, "before_insert")
def _inicializar_costo_promedio(_mapper, connection, target):
    """Los productos nuevos comienzan con su precio de compra como costo promedio."""
    if target._costo_promedio_c is None:
        target._costo_promedio_c = target._precio_compra_c or 0


@event.listens_for(Producto, "after_insert")
def _crear_presentacion_unidad(_mapper, connection, target):
    """Cada producto nuevo trae siempre su presentación 'Unidad' (factor 1)."""
    from sqlalchemy import text

    connection.execute(
        text(
            "INSERT OR IGNORE INTO presentaciones "
            "(producto_id, nombre, unidades_por_presentacion) "
            "VALUES (:pid, 'Unidad', 1)"
        ),
        {"pid": target.id},
    )
