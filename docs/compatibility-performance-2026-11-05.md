# Agregar compatibilidades: rendimiento y límites

Revisión e implementación local: 5 de noviembre de 2026, America/Santiago.
No se desplegó el backend ni se modificaron publicaciones reales o el plan de
Supabase. Las mediciones de este informe son simulaciones reproducibles.

## Reglas oficiales verificadas

- [Compatibilidades de autopartes](https://developers.mercadolibre.cl/es_ar/compatibilidades-entre-items-y-productos):
  agregar compatibilidades tiene un límite de **100 solicitudes/minuto por APP_ID**.
  Cada solicitud admite hasta **200 productos**, incluidos los encontrados por
  familias; se mantienen lotes de hasta 10 familias.
- [Ítems y búsquedas](https://developers.mercadolibre.com.ar/es_ar/api-docs-es/items-y-busquedas)
  y [consultas múltiples](https://developers.mercadolibre.cl/es_ar/api-docs-es/items-y-busquedas):
  hasta **20 publicaciones por llamada**. El contrato vigente es
  `/items/bulk?ids=...`, con `status_code`, `id` en la raíz de cada elemento y
  selección de campos con prefijo `body.`. La documentación indica migrar del
  endpoint anterior antes del 25/10/2026.
- [Recomendaciones para HTTP 429](https://developers.mercadolibre.com.mx/en_us/manage-questions-answers/rate-limit-429-error):
  espaciar solicitudes, moderar concurrencia, agrupar cuando el recurso lo
  permita y usar pausas progresivas con variación aleatoria ante saturación.
  No existe una garantía de ausencia de 429: la aplicación puede compartir
  presupuesto con otros procesos y Mercado Libre puede responder con fallos.

## Cambios implementados

1. **Lectura de destinos por lotes.** Se consultan hasta 20 publicaciones a la
   vez, seleccionando solo ID, categoría y user product. Se verifica que cada
   resultado pertenezca al ID solicitado. Respuestas incompletas usan la
   consulta individual para los faltantes. Fallos de autenticación, saturación
   o servidor no se multiplican en 20 cadenas de reintentos; se conservan como
   errores de las filas afectadas. Un 429 dentro de un resultado bulk también
   aplica una pausa compartida.
2. **Caché de resultados negativos confirmados.** Familias sin coincidencias,
   con datos de catálogo faltantes o con más de 200 productos se reutilizan
   durante un máximo de cinco minutos. La búsqueda simultánea de la misma
   familia se ejecuta una vez. HTTP 429/5xx, errores de autenticación, timeouts
   y respuestas de conteo inválidas nunca se guardan como ausencia de vehículos.
   SQLite incorpora un índice por caducidad; la caché permanece local.
3. **Copia cuando ahorra presupuesto.** La decisión cuenta los lotes que se
   evitan y las lecturas necesarias para verificar origen y destino, usando
   las tasas configuradas. Los conjuntos pequeños usan lotes normales y pueden
   procesarse concurrentemente entre publicaciones. Se mantienen las
   verificaciones de posiciones, notas, catálogo, reclamos y copias parciales.
4. **Cuotas reservadas juntas.** El presupuesto de compatibilidades y el global
   se adquieren en una transacción Redis. Antes podían acumularse permisos del
   recurso mientras se esperaba la cuota global y luego salir en ráfaga. Una
   ventana local llena espera al siguiente permiso; no añade una penalización
   de 120 segundos por alcanzar normalmente la cuota.
5. **Recuperación y observabilidad.** Una penalización corta no reduce otra más
   larga. `Retry-After` se respeta incluso cuando supera el máximo local de
   backoff y llega con 503. Se conservan los reintentos limitados para fallos
   transitorios. Las métricas de espera del limitador, tiempo HTTP, caché y
   multiget se incluyen en las actualizaciones de progreso existentes en Redis.
   Los tiempos acumulados de solicitudes concurrentes pueden superar la
   duración total del trabajo.
6. **Validación de configuración.** Se rechazan valores de compatibilidades
   superiores a 100/minuto o ventanas menores a 60 segundos. No se aumentó la
   tasa de lecturas de 0,8/s ni la concurrencia configurada.

## Comparación reproducible

Baseline: commit `707db3963247740e31224fa5dce987607a298eb7`. Cada escenario se
ejecutó tres veces, usando el orquestador real, SQLite temporal y una API
simulada con estado y 2 ms de latencia artificial. Los tiempos son medianas
locales; **no son tiempos de importación en Mercado Libre**. Los contadores
fueron iguales en las tres repeticiones.

| Escenario | Filas | Solicitudes antes → después | Reducción | Tiempo local antes → después |
| --- | ---: | ---: | ---: | ---: |
| Conjuntos pequeños repetidos | 120 | 202 → 85 | 57,9 % | 1,678 → 0,347 s |
| Conjuntos grandes, copia verificada | 2.000 | 208 → 195 | 6,2 % | 2,144 → 2,158 s |
| Familia inexistente repetida | 300 | 607 → 23 | 96,2 % | 3,011 → 0,240 s |
| Archivo mixto | 1.000 | 415 → 124 | 70,1 % | 1,003 → 0,516 s |
| Familias que encuentran 30 vehículos | 220 | 111 → 72 | 35,1 % | 1,194 → 0,704 s |
| Reanudación verificada | 120 | 80 → 42 | 47,5 % | 0,299 → 0,114 s |

La copia de conjuntos grandes ya estaba optimizada: la mejora de llamadas es
pequeña y no mostró una aceleración local medible. El beneficio principal está
en consultas individuales, copias pequeñas y familias negativas repetidas.

Se verificaron destinos, orden original del Excel, productos exactos, notas,
posiciones y límites de cada lote. El escenario mixto incluye 200 rechazos
funcionales esperados (100 sin coincidencias y 100 con más de 200 vehículos);
no se presentan como compatibilidades creadas. La reanudación realizó **cero
escrituras**. Los escenarios normales no introducen 429 ni reintentos; el
control real de admisión y los fallos inyectados se prueban por separado.

Los JSON también muestran el presupuesto mínimo calculado a las tasas
existentes: por ejemplo, el caso mixto pasa de 392,5 a 59,4 segundos. Es una
cota matemática que excluye latencia, dependencias, otros trabajos y fallos;
**no es una predicción de duración en producción**.

Evidencia: [baseline](../artifacts/compatibility-performance-2026-11-05/baseline.json),
[optimizado](../artifacts/compatibility-performance-2026-11-05/optimized.json) y
[simulación de cuota compartida](../artifacts/compatibility-performance-2026-11-05/shared-rate-limiter-simulation.json).

### Carga concurrente y HTTP 429

Una prueba separada utiliza el cliente HTTP de producción con `MockTransport`,
los limitadores reales y Redis transaccional simulado. La API simulada rechaza
al superar 100 solicitudes en cualquier ventana de 60 segundos. Se enviaron
140 solicitudes desde ocho workers, con el presupuesto global ocupado al
inicio y el reloj acelerado cinco veces.

| Medición | Anterior | Optimizado |
| --- | ---: | ---: |
| Solicitudes correctas | 139 | 140 |
| HTTP 429 | 1 | 0 |
| Máximo observado en 60 segundos | 101 | 95 |
| Reintentos | 0 | 0 |
| Tiempo simulado | 152,351 s | 97,985 s |

En esta prueba se deshabilitan reintentos para medir admisión y no esconder
429 mediante recuperación. Los reintentos permanecen habilitados en producción
y se prueban con fallos inyectados. El resultado reproduce la ráfaga anterior
y confirma que la nueva coordinación respeta la cuota en este escenario;
no garantiza la ausencia de errores de un servicio externo.
La reducción de tiempo del 35,7 % pertenece a este escenario congestionado,
no a todas las importaciones.
[Evidencia de ocho workers](../artifacts/compatibility-performance-2026-11-05/shared-rate-limiter-eight-workers.json).

## Supabase

No se añadieron tablas, consultas, escrituras, polling o almacenamiento en
Supabase. El bucle por compatibilidad usa Redis y SQLite local. Los escenarios
del orquestador registraron **cero llamadas HTTP a Supabase**, con el transporte
externo bloqueado para detectar accesos accidentales. Ese conteo excluye carga
del archivo, adquisición inicial del token, cola y actualización final del
proceso, que siguen el flujo existente. No mide los GB del ciclo de facturación.

Esto evita introducir consumo por cada compatibilidad y no requiere aumentar
compute ni cuotas de Supabase. El uso total del proyecto también depende de
los demás procesos; las capturas del plan no equivalen a una medición de esta
importación.

## Pruebas y ejecución

La suite completa del backend pasó **283 pruebas**, incluidas concurrencia,
ventana deslizante, Redis indisponible, cancelación mientras se espera cuota,
Retry-After, respuestas bulk parciales, caché negativa y conservación de datos.
Los errores escritos en el log de pruebas corresponden a fallos inyectados.

Desde `src/backend/compatibilties`:

```powershell
C:/RepnetPlatform1.0/.venv/Scripts/python.exe -m unittest discover -s tests -q
C:/RepnetPlatform1.0/.venv/Scripts/python.exe scripts/benchmark_compatibilities.py --baseline-ref 707db3963247740e31224fa5dce987607a298eb7 --output ../../../artifacts/compatibility-performance-2026-11-05/baseline.json
C:/RepnetPlatform1.0/.venv/Scripts/python.exe scripts/benchmark_compatibilities.py --output ../../../artifacts/compatibility-performance-2026-11-05/optimized.json
C:/RepnetPlatform1.0/.venv/Scripts/python.exe scripts/benchmark_compatibility_rate_limits.py --baseline-ref 707db3963247740e31224fa5dce987607a298eb7 --workers 8 --scale 5 --output ../../../artifacts/compatibility-performance-2026-11-05/shared-rate-limiter-eight-workers.json
```

Para activar los cambios debe desplegarse este backend en los workers de
compatibilidades. El Redis compartido y el volumen de uploads existente deben
seguir disponibles. Si hay overrides de compatibilidades superiores al límite
oficial, la nueva validación impedirá iniciar hasta corregirlos. No se debe
interrumpir una importación activa para instalar el cambio sin coordinar su
finalización. Queda pendiente medir un archivo real después del despliegue;
no se realizaron escrituras de prueba sobre publicaciones reales.
