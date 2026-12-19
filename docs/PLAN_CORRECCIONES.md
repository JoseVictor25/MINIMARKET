# Plan de correcciones MINIMARKET

Fecha: 2026-12-18. Rama base: `ajustes-iu-pruebas`.

Este plan sale de una inspección de solo lectura del código. Nada de lo que aquí se describe está aplicado todavía.

## Cómo usar este plan (para el agente)

- Se ejecuta **una fase a la vez** y, al terminar cada una, el agente se detiene y reporta. La siguiente fase solo empieza cuando el usuario lo indica.
- Los números de línea (`archivo.py:123`) son de la rama `ajustes-iu-pruebas` al 2026-12-18 y **cambian a medida que se edita**. Ubicar siempre el código por el nombre de la función o la clase y usar la línea solo como pista.
- Cada punto tiene su número (1 a 21). Un punto equivale a un commit, con su prueba incluida.
- Esfuerzo estimado: S es menos de medio día, M es de uno a dos días y L es más de dos días.
- Estos cálculos y afirmaciones salen de leer el código, no de ejecutar la aplicación. Antes de cambiar algo, confirmar que el problema existe tal como se describe y avisar si no coincide.

## Resumen y orden de ejecución

Se corrige primero lo que puede perder datos o descuadrar dinero, luego el rendimiento con volúmenes grandes, y al final el modelo de negocio y la calidad. Todo se hace en una rama nueva a partir de `ajustes-iu-pruebas`, un cambio por commit, sin tocar `main`.

1. **Fase 1, integridad de datos y dinero:** respaldo seguro, stock sin pérdidas silenciosas, anulación con auditoría y compras sin duplicados.
2. **Fase 2, rendimiento:** índices, búsquedas y listados en SQL con paginación, y reportes con agregaciones en lugar de recorrer objetos.
3. **Fase 3, modelo de negocio:** costo histórico por venta, compras por presentación (caja, six pack), pago mixto estructurado y movimientos de caja. Se ejecuta en dos corridas (ver la sección de la Fase 3).
4. **Fase 4, calidad y seguridad:** pruebas de lo que hoy no se prueba, contraseñas con sal y manejo de errores.

Las pruebas (punto 17) no esperan a la Fase 4: se escriben en cada fase, en el mismo commit que la corrección que prueban.

## Fase 1: integridad de datos y dinero

Estas cinco correcciones evitan pérdida de datos y descuadres de caja, y se hacen antes que cualquier mejora de velocidad.

| # | Corrección | Qué cambia | Dónde | Esfuerzo |
| --- | --- | --- | --- | --- |
| 1 | Respaldo seguro | Usar la API de respaldo de SQLite o un checkpoint del WAL antes de copiar, y ofrecer respaldo automático al cerrar caja o al cerrar la app | `ticket_service.py:321-338`, `main_window.py:612` | S a M |
| 2 | Stock al editar producto | El stock deja de editarse directo: pasa por un ajuste con motivo, y un número mal escrito da error en lugar de guardarse como 0 | `productos_widget.py:708-731` | S a M |
| 3 | Anulación auditada | Pedir motivo, guardar quién y cuándo anuló, conservar la observación original, exigir permiso de administrador en el servicio y bloquear ventas de cajas cerradas | `venta_service.py:224-244`, `ventas_widget.py:863-890` | M |
| 4 | Compras seguras | Validar cantidad y precio también en el servicio (la pantalla ya lo hace al agregar el ítem), impedir factura repetida por proveedor, quitar el usuario de respaldo y agregar anulación de compra que revierta el stock | `compra_service.py`, `compras_widget.py:540-576` | M a L |
| 5 | Validación en servicios | Rechazar cantidades menores o iguales a 0, más de 3 decimales, productos inactivos y listas vacías; descontar stock con un UPDATE atómico condicionado | `venta_service.py:112-145`, `inventario_service.py:33-46` | S a M |

Los puntos 3 y 4 agregan columnas y un índice único, así que necesitan una migración en `init_db()` que no ignore errores en silencio.

## Fase 2: rendimiento con datos grandes

El objetivo es que ventas, compras, productos y el POS respondan igual con 50.000 ventas y 20.000 productos que con unos cientos, empezando por lo más barato.

Antes de tocar nada en esta fase, generar una base sintética de 50.000 ventas y 20.000 productos (en un script fuera del código de la aplicación) y medir los tiempos de partida.

| # | Corrección | Qué cambia | Dónde | Esfuerzo |
| --- | --- | --- | --- | --- |
| 6 | Índices | Crear índices en `ventas(fecha, estado)`, `ventas(usuario_id)`, `ventas(sesion_caja_id)`, `detalle_ventas(venta_id)`, `detalle_ventas(producto_id)`, `compras(fecha)`, `detalle_compras(compra_id)` y `ajustes_inventario(producto_id)`, con `CREATE INDEX IF NOT EXISTS` para que también apliquen a bases ya creadas | `database.py:54-97`, `models/` | S |
| 7 | Periodo por defecto | Abrir Ventas y Compras en "Hoy" o "Por Mes" en lugar de "Todos los registros" | `ventas_widget.py:379-388`, `compras_widget.py:876` | S |
| 8 | Listados y búsquedas en SQL | Filtrar con `ilike` en la consulta, paginar con `LIMIT/OFFSET` (por ejemplo 200 filas por página) y esperar unos 300 ms tras la última tecla antes de buscar | `ventas_widget.py:429,657-683`, `compras_widget.py:934,1077`, `productos_widget.py:795,856-887`, `pos_widget.py:129-143` | M |
| 9 | Autocompletado del POS | No recargar el catálogo completo tras cada venta: buscar en SQL con `LIMIT 20` al escribir, o conservar el catálogo y refrescar solo el stock del producto vendido | `pos_widget.py:2913-2926,3647` | M |
| 10 | Reportes con agregación SQL | Calcular totales y ranking con `SUM` y `GROUP BY` en lugar de recorrer ventas y `detalles`, compartir una consulta entre las 4 funciones del PDF y usar carga anticipada donde se necesiten objetos | `reporte_service.py:41-284`, `caja_service.py:141-175` | M a L |
| 11 | Trabajo pesado fuera de la interfaz | Ejecutar reportes, exportaciones y cargas grandes en un `QThread` con indicador de progreso | `reportes_widget.py`, `export_service.py` | L |

Los totales en SQL deben usar enteros (milésimas por centavos) y dividirse una sola vez en `Decimal`, para que coincidan exactamente con el total del ticket.

Objetivo propuesto de rendimiento: menos de 1 segundo en las operaciones del POS y menos de 5 segundos en reportes, medidos antes y después sobre la base sintética (abrir Ventas, buscar en el POS, generar el reporte PDF).

## Fase 3: modelo de negocio

Estos cambios modifican el esquema y los reportes, por eso van después de estabilizar datos y velocidad.

**Se ejecuta en dos corridas:**

- **Corrida 3A:** puntos 12 y 15, más todo lo de compras por presentación y costo promedio ponderado (secciones siguientes). Dependen unos de otros.
- **Corrida 3B:** puntos 13, 14 y 16. Son independientes de las compras.

| # | Corrección | Qué cambia | Dónde | Esfuerzo |
| --- | --- | --- | --- | --- |
| 12 | Costo histórico por venta | Guardar en cada `DetalleVenta` el costo del producto al momento de vender, y calcular utilidades con ese valor. Las ventas anteriores se rellenan con el costo actual, marcadas como aproximadas | `models/venta.py`, `reporte_service.py:67,151`, `compra_service.py:72` | M |
| 13 | Pago mixto estructurado | Guardar montos de QR y efectivo en columnas propias, dejar de leerlos del texto de `observacion`, migrar las ventas antiguas una sola vez y bloquear un QR mayor al total | `pos_widget.py:1653-1670`, `reporte_service.py:28-38`, `caja_service.py:163-173` | M |
| 14 | Movimientos de caja | Registrar retiros, gastos y pagos a proveedores en efectivo, incluirlos en el efectivo esperado y guardar una copia del resumen al cerrar, para que reimprimir un arqueo no cambie sus cifras | `models/caja.py`, `caja_service.py:133-239` | L |
| 15 | Redondeo y cantidades | Redondear cada subtotal a 2 decimales al guardar, usar redondeo en lugar de `int()` en las conversiones, limitar a 3 decimales y permitir fracciones solo en unidades que lo admiten, como kilo o litro | `models/producto.py:18,79`, `models/venta.py:49,91`, `pos_widget.py:3015-3024` | M |
| 16 | Escaneo ambiguo | Si el código no existe, mostrar una lista para elegir o rechazar, en lugar de agregar el primer producto cuya descripción lo contenga | `pos_widget.py:3033-3036` | S |

**Decisión tomada:** las utilidades usan costo promedio ponderado, que estabiliza los márgenes cuando el proveedor cambia de precio. Se guarda un costo promedio por producto y se recalcula en cada compra; el detalle está en la sección de compras por presentación.

### Compras por presentación (caja, six pack, unidad)

Hoy la compra solo admite unidades y multiplica cantidad por precio, por eso una caja de 12 lavandinas que costó 200 Bs aparece como 2400 Bs (12 × 200) en lugar de 200 Bs.

Con presentaciones, el usuario elige cómo compró, escribe cuántas presentaciones y a cuánto cada una, y el sistema calcula el subtotal y las unidades que entran al stock:

| Presentación | Unidades por presentación | Cantidad | Precio por presentación | Subtotal | Unidades al stock | Costo por unidad |
| --- | --- | --- | --- | --- | --- | --- |
| Caja de lavandina (caso real) | 12 | 1 | 200.00 | 200.00 | 12 | 16.67 |
| Six pack (ejemplo) | 6 | 2 | 60.00 | 120.00 | 12 | 10.00 |

Las ventas, el stock y los reportes de inventario siguen en unidades; la presentación solo existe al comprar.

| Cambio | Qué hace | Dónde | Esfuerzo |
| --- | --- | --- | --- |
| Presentaciones por producto | Tabla nueva con nombre y unidades por presentación; cada producto trae "Unidad" (1) y se le agregan Caja, Six pack u otras con su propio factor, porque una caja de lavandina trae 12 y una de gaseosa puede traer 6 | `models/`, diálogo de producto en `productos_widget.py` | M |
| Pantalla de compra | Agregar el selector "Presentación" junto al producto; "Cant" pasa a ser cantidad de presentaciones y "P. Compra" el precio de cada una; la tabla muestra presentación, unidades al stock y costo por unidad | `compras_widget.py:96-165,393-444` | M |
| Servicio de compra | `registrar_compra` recibe presentación, cantidad y precio por presentación, suma al stock cantidad × unidades y recalcula el costo promedio ponderado del producto | `compra_service.py:26-74` | M |
| Guardado exacto | `DetalleCompra` guarda presentación, unidades, cantidad, precio y total de línea en centavos; el total es la fuente de verdad, porque 200 ÷ 12 no cabe exacto en centavos y guardar solo el costo por unidad haría perder centavos | `models/compra.py:11-43`, `models/producto.py:37` | M |
| Compras anteriores | Migración que las marca como "Unidad" con factor 1 y total igual a cantidad × precio, para que el historial no cambie | `database.py:54-97` | S |
| Líneas repetidas | Hoy, si el mismo producto se agrega dos veces, se suman las cantidades y se aplica el último precio a todas, lo que distorsiona el subtotal; solo se fusionarán líneas con la misma presentación y el mismo precio | `compras_widget.py:428-436` | S |
| Reportes de compras | Mostrar presentación y unidades, y calcular el total de la compra con el total de línea | `compras_widget.py:677-711`, `export_service.py` | S a M |

Esto se hace junto con los puntos 12 y 15, porque los tres dependen del costo por unidad y del redondeo. La venta por presentación queda fuera del alcance: el POS seguirá vendiendo solo en unidades y este plan cubre únicamente la compra.

### Costo promedio ponderado

Cada producto guarda un costo promedio por unidad, que se recalcula al registrar una compra con el total de la línea:

```text
costo nuevo = (stock actual × costo actual + total de la línea) / (stock actual + unidades que entran)
```

Ejemplo de la maqueta: (6 × 15.50 + 190.00) ÷ 18 = 15.72 Bs por unidad. Si el stock actual es 0 o negativo, el costo nuevo es el de la compra (total de la línea ÷ unidades). Los productos existentes empiezan con su precio de compra actual como costo promedio, y cada venta guarda el costo promedio vigente en ese momento (punto 12).

### Diseño de la pantalla de compra

Se parte de la maqueta del simulador y se conservan la vista previa de conversión, la franja con stock y costo actual, los totales de unidades y de pago, y la casilla de actualizar precio desmarcada por defecto. Estos son los ajustes sobre la maqueta:

| Ajuste | Qué hacer |
| --- | --- |
| Cabecera de la compra | Mantener Proveedor, N° de factura y Observación, que la maqueta omite |
| Campos por línea | Si el producto solo tiene "Unidad", ocultar presentación y empaque; margen y precio sugerido van en una sección plegable; recordar la última presentación usada en cada producto |
| Unidades por empaque | Solo lectura, tomado de la presentación del producto, para que un error de tecleo no meta stock falso |
| Cómo se ingresa el costo | Tres opciones: por presentación, por unidad o total de la línea |
| Margen | Definir si es sobre el costo o sobre el precio de venta y nombrarlo así en pantalla; redondear el precio sugerido (por ejemplo a 0.50 Bs) |
| Base de costo | Mostrar una sola: el costo promedio ponderado nuevo, tanto en la ganancia bruta como en la tabla de inventario |
| Panel de inventario y Kardex | Quedan fuera: duplican el módulo de Inventario y no caben en el diálogo |
| Formato | Un solo separador decimal, texto secundario con buen contraste, la misma tipografía del sistema y un diálogo más ancho que el actual |

**Decisión pendiente del usuario (preguntar antes de la corrida 3A):** si el margen se calcula sobre el costo o sobre el precio de venta, y a cuánto se redondea el precio sugerido. No asumir.

## Fase 4: calidad y seguridad

Las pruebas de esta fase se escriben junto a cada corrección de las fases anteriores, no al final; aquí quedan agrupadas porque son lo que hoy más falta.

| # | Corrección | Qué cambia | Dónde | Esfuerzo |
| --- | --- | --- | --- | --- |
| 17 | Pruebas faltantes | Cubrir compras (duplicados y validaciones), anulación, ajustes de inventario, totales de reportes contra el ticket y restauración de un respaldo con las últimas ventas, más una prueba de carga con 50.000 ventas y 20.000 productos | `tests/` | M |
| 18 | Contraseñas | Guardar con sal (PBKDF2 de `hashlib`), migrar cada hash antiguo al iniciar sesión, obligar a cambiar `admin123` en el primer ingreso y quitarla del README | `database.py:111-117`, `config.py:91`, `README.md` | M |
| 19 | Errores visibles | Reemplazar los `except: pass` por registro en un archivo de log y aviso al usuario cuando falle una migración | `database.py:96`, `pos_widget.py:2925` | S |
| 20 | Ticket tras el commit | Generar el PDF del ticket después de confirmar la venta, no dentro de la transacción | `pos_widget.py:1709-1720` | S |
| 21 | Varios equipos (solo si aplica) | Reintentar ante número de transacción repetido, abrir la escritura con `BEGIN IMMEDIATE` y definir `busy_timeout` | `venta_service.py:64-67`, `database.py:17-26` | S |

El punto 21 solo importa si dos equipos van a compartir el mismo archivo de base de datos. Preguntar al usuario antes de hacerlo.

## Estrategia de rama y verificación

Cada fase se trabaja en su propia rama creada desde `ajustes-iu-pruebas`, con un commit por corrección, y se revisa antes de unirla; `main` no se toca hasta que la fase esté probada.

1. **Antes de empezar:** corregir primero el respaldo (#1), sacar una copia de la base real con él y probar todas las migraciones sobre esa copia, nunca sobre la base en uso.
2. **Orden dentro de cada fase:** primero lo marcado S, que da el mayor beneficio por esfuerzo, y al final lo marcado L.
3. **Pruebas:** ejecutar `pytest` antes y después de cada fase, y agregar la prueba de cada corrección en el mismo commit.
4. **Rendimiento (Fase 2):** generar una base sintética de 50.000 ventas y 20.000 productos y medir antes y después abrir Ventas, buscar en el POS y generar el reporte PDF. Objetivo propuesto: menos de 1 segundo en las operaciones del POS y menos de 5 segundos en reportes.
5. **Cambios de esquema (Fases 1 y 3):** cada migración debe poder ejecutarse dos veces sin error y dejar un respaldo previo de la base.
