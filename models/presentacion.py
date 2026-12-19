"""
models/presentacion.py – Presentaciones de compra por producto.

El stock y las ventas siguen siempre en unidades. Las presentaciones
(Unidad, Caja, Six pack, ...) existen solo al comprar y solo indican
cuántas unidades contiene cada empaque.
"""
from sqlalchemy import ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship
from database import Base

UNIDAD = "Unidad"


class Presentacion(Base):
    __tablename__ = "presentaciones"
    __table_args__ = (
        UniqueConstraint("producto_id", "nombre", name="uq_presentaciones_producto_nombre"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    producto_id: Mapped[int] = mapped_column(
        ForeignKey("productos.id", ondelete="CASCADE"), nullable=False
    )
    nombre: Mapped[str] = mapped_column(String(60), nullable=False)
    unidades_por_presentacion: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1
    )

    producto = relationship("Producto", back_populates="presentaciones")
    detalles_compra = relationship("DetalleCompra", back_populates="presentacion")

    @property
    def es_unidad(self) -> bool:
        return self.nombre.strip().lower() == UNIDAD.lower() and self.unidades_por_presentacion == 1

    def __repr__(self):
        return f"<Presentacion {self.nombre} x{self.unidades_por_presentacion}>"
