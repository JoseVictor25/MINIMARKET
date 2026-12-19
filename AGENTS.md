# MINIMARKET: reglas del proyecto para agentes

Sistema de punto de venta e inventario de un minimarket. Aplicación de escritorio en Python con interfaz Qt, SQLAlchemy y SQLite (modo WAL). Carpetas principales: `models/`, `services/`, `ui/`, `tests/`. Verificar versiones y dependencias en `requirements.txt` y `README.md`.

## Qué trabajo se hace aquí

El trabajo está descrito en `docs/PLAN_CORRECCIONES.md` (4 fases, 21 puntos). Leerlo completo antes de empezar. Este archivo dice **cómo** trabajar; el plan dice **qué** hacer.

## Reglas que no se rompen

1. **Una fase a la vez.** Al terminar la fase pedida, detenerse y reportar. No empezar la siguiente sin que el usuario lo indique.
2. **Nunca trabajar en `main`.** Crear una rama por fase a partir de `ajustes-iu-pruebas` (por ejemplo `fase-1-integridad`). No hacer push forzado ni reescribir historia.
3. **Un punto del plan = un commit**, con su prueba incluida en el mismo commit. Mensaje de commit en español que empiece con el número del punto (por ejemplo `#1 Respaldo seguro de la base`).
4. **Nunca tocar la base de datos real** (`minimarket.db` del usuario). Probar siempre sobre una copia o sobre una base temporal creada en las pruebas.
5. **Migraciones:** deben poder ejecutarse dos veces sin error, hacer un respaldo previo de la base y no ignorar excepciones en silencio (nada de `except: pass`).
6. **Dinero y cantidades:** usar `Decimal` y enteros (centavos), nunca `float`. Redondear una sola vez y de forma explícita. Los totales de reportes deben coincidir exactamente con el total del ticket.
7. **El stock se guarda en unidades.** Las presentaciones (caja, six pack) existen solo al comprar. El POS vende únicamente en unidades.
8. **No agregar dependencias nuevas** sin preguntar.
9. **Ubicar el código por nombre** de función o clase. Los números de línea del plan son orientativos y cambian al editar.
10. **Si el código no coincide con lo que dice el plan**, no adivinar: avisar qué se encontró y esperar indicación.

## Pruebas

- Correr `pytest` antes de empezar la fase y después de cada commit. No continuar si hay pruebas que fallaban antes por causa del cambio.
- Cada corrección agrega su prueba. Las pruebas usan una base temporal, nunca la real.
- Para probar la interfaz sin pantalla se puede usar `QT_QPA_PLATFORM=offscreen`. Esto verifica que no haya errores, no cómo se ve: los cambios visuales los revisa el usuario.

## Cuándo preguntar antes de seguir

- Decisiones de negocio que el plan marca como pendientes (por ejemplo, si el margen se calcula sobre el costo o sobre el precio, y el redondeo del precio sugerido).
- El punto 21 (varios equipos): preguntar si aplica.
- Cualquier cambio que borre o transforme datos existentes: describir la migración y esperar confirmación antes de ejecutarla sobre datos reales.

## Qué entregar al terminar una fase

Un reporte corto con: puntos completados (con el hash de su commit), pruebas agregadas y resultado de `pytest`, cualquier punto que no se pudo hacer y por qué, y qué debe revisar el usuario a mano (pantallas, migraciones).
