# Rendimiento de «no informar compatibilidades»

Implementación local del 5 de noviembre de 2026 (America/Santiago). Sin
despliegue ni escrituras sobre publicaciones reales. Se conserva la política
compartida existente; no se aumentaron cuotas, concurrencia ni recursos de
Supabase.

## Contrato oficial revisado

La [documentación oficial de Mercado Libre](https://developers.mercadolibre.com.ar/compatibilidades-entre-items-y-productos)
describe `POST /items/{item_id}/compatibilities/exception`, con comentario
obligatorio de hasta 255 caracteres y respuesta 200. No documenta una operación
masiva para excepciones. Una excepción existente puede producir HTTP 400.
`GET` al mismo recurso permite verificar `has_exception`: solamente `true`
confirma el estado requerido; es `false` si hay vehículos compatibles cargados.

La página publica 100 solicitudes/minuto por aplicación en las secciones de
creación de compatibilidades y conteo de familias; no explicita otra cuota para
excepciones. Se mantiene **conservadoramente el presupuesto de 100/minuto
compartido con compatibilidades**, incluyendo ahora las lecturas de verificación.
Estas lecturas respetan además el presupuesto general de lectura de 0,8/s.
Los POST también consumen el presupuesto global de escritura existente.

## Comportamiento implementado

- Se prepara un plan para todo el archivo: una operación por publicación,
  aunque aparezca en varios bloques. Se conserva un resultado por fila y su
  orden original, incluido el índice de los resultados anidados. Los errores
  de una publicación también se reflejan en sus filas repetidas.
- Se usa un número fijo de workers por bloque, limitado por la concurrencia
  configurada. Ya no se crea una tarea en espera por cada fila del bloque.
- IDs inválidos y comentarios vacíos o de más de 255 caracteres se rechazan
  antes de enviar solicitudes. Un archivo compuesto solo por IDs inválidos no
  consulta siquiera el token. Se reconocen IDs en enlaces y con guion.
- Para una publicación nueva se mantiene **un POST y cero GET**. No se agrega
  una consulta previa indiscriminada a cada fila.
- Ante HTTP 400 se comprueba el estado actual. Solo `has_exception: true`
  permite tratar la publicación como ya informada. Un error de negocio con
  estado `false` conserva el error original.
- Después de un timeout, error de transporte o HTTP 5xx se consulta el estado
  antes de repetir el POST. Si ya existe la excepción, la fila termina bien
  sin otra escritura. Si es `false`, se permite el reintento acotado habitual.
  Si no se puede verificar o la respuesta es inválida, se informa el error y
  no se repite la escritura a ciegas.
- HTTP 429 conserva la pausa compartida y `Retry-After`; no inicia verificaciones
  adicionales. Los 401/403 siguen el tratamiento de autenticación existente.
  Un `Retry-After` de un 5xx se respeta también antes de verificar.
- El resumen distingue publicaciones informadas por POST, estados existentes
  confirmados, recuperaciones y filas repetidas. Los contadores de progreso y
  las métricas permanecen en Redis; el resultado se guarda en el archivo local.

El GET de excepciones no permite confirmar el texto de un comentario anterior.
Una fila ya informada se describe como estado existente verificado, sin afirmar
que se haya reemplazado ese comentario. No se eliminan compatibilidades para
forzar una excepción. La deduplicación pertenece al trabajo actual: dos
trabajos simultáneos pueden informar el mismo destino; el segundo verifica
la excepción existente y conserva su resultado correcto.

## Pruebas de velocidad y carga

Baseline: commit `0407a8bdb91e3b7af5e2d3c9ad47075cf530449b`. Se ejecutó el servicio
real con el cliente HTTP real y `MockTransport`, una API simulada con estado,
archivos Excel temporales y bloqueo de cualquier HTTP ajeno al simulador.

### Cuota activa: 600 filas, 120 publicaciones distintas

El simulador utiliza los limitadores de producción, un Redis transaccional en
memoria y reloj acelerado diez veces. Rechaza solicitudes al superar 100 en
cualquier ventana de 60 segundos. Los tiempos simulados no son mediciones de
Mercado Libre ni una estimación del tiempo de un archivo real.

| Medición | Antes | Después |
| --- | ---: | ---: |
| POST | 600 | 120 |
| GET | 0 | 0 |
| Filas correctas | 120 | 600 |
| Filas con error | 480 | 0 |
| HTTP 400 por duplicados | 480 | 0 |
| HTTP 429 | 0 | 0 |
| Reintentos | 0 | 0 |
| Tiempo simulado | 387,240 s | 80,516 s |
| Tiempo real de la simulación local | 38,724 s | 8,052 s |
| Máximo de solicitudes en 60 s | 96 | 90 |

Son **80 % menos solicitudes y 79,2 % menos tiempo simulado** en este caso.
Antes, las filas repetidas intentaban informar una excepción que el primer
POST ya había creado. Después, las 600 filas reciben su resultado a partir
de 120 operaciones confirmadas.

[Baseline con cuota](../artifacts/compatibility-exceptions-performance-2026-11-05/rate-baseline.json)
y [optimizado con cuota](../artifacts/compatibility-exceptions-performance-2026-11-05/rate-optimized.json).

### Dos trabajos simultáneos

Cada trabajo recibió 240 filas sobre las mismas 120 publicaciones: **480 filas
correctas**, 240 POST y 120 GET. Los 120 POST que encontraron una excepción
existente devolvieron 400 y fueron confirmados mediante GET. Hubo **cero 429,
cero reintentos y cero errores finales**. El máximo fue 90 solicitudes por
ventana de 60 segundos, contando POST y GET juntos.
[Evidencia](../artifacts/compatibility-exceptions-performance-2026-11-05/shared-workers.json).

### Otros escenarios

Tres repeticiones por escenario, con latencia artificial de 2 ms y admisión
simulada sin esperas de cuota. Se verificaron destinos, estados finales, número
de resultados e índices originales. Estos tiempos locales sirven para
comparar el código; no predicen rendimiento de la API.

| Escenario | Solicitudes antes → después | Filas correctas antes → después | Observación |
| --- | ---: | ---: | --- |
| 120 publicaciones nuevas y distintas | 120 → 120 | 120 → 120 | Un POST por publicación sigue siendo necesario. |
| 600 filas repetidas | 600 → 120 | 120 → 600 | Se evitan 480 solicitudes y errores por duplicados. |
| 40 filas válidas y 60 inválidas | 100 → 40 | 40 → 40 | Las 60 inválidas mantienen errores locales. |
| 120 excepciones ya existentes | 120 → 240 | 0 → 120 | Se añaden 120 verificaciones para confirmar el estado. |
| 12 respuestas perdidas entre 120 escrituras | 132 → 132 | 108 → 120 | Se sustituyen 12 POST repetidos por 12 GET; reintentos 12 → 0. |

La mejora no es uniforme para todos los archivos. Si no hay duplicados ni
filas inválidas, no se reducen los POST requeridos. Los casos existentes
requieren lecturas adicionales para terminar correctamente. No se intenta
ocultar una respuesta fallida ni eludir la cuota para acortar tiempos.

El lector XLSX ahora recorre las filas secuencialmente y cierra el libro. En
la muestra de 10.000 filas no hubo una aceleración medible: 1,646 → 1,676 s;
el pico de memoria Python medido fue 3.526.921 → 4.286.366 bytes. No se atribuye
la mejora del proceso a ese cambio. Esta memoria local no es almacenamiento
ni transferencia de Supabase.

[Resultados antes](../artifacts/compatibility-exceptions-performance-2026-11-05/baseline.json)
y [después](../artifacts/compatibility-exceptions-performance-2026-11-05/optimized.json).

## Supabase y validación

No se añadieron tablas, llamadas REST, polling ni escrituras a Supabase. Los
escenarios registraron **cero HTTP a Supabase dentro del trabajo**. La medición
excluye la adquisición inicial del token, carga del archivo y estado final de
la cola, que conservan el flujo existente. No se modificaron el plan ni los
parámetros del proyecto; no se infiere un consumo mensual a partir de la
simulación o de las capturas.

La suite completa pasó **305 pruebas**, con Redis 6.4.0 y también sin `.env`
con Redis 8.1.0 para cubrir la diferencia de dependencias que afectó a Actions.
Incluye límites, respuestas parciales/incorrectas, autenticación, timeouts,
Retry-After, errores de negocio, orden de resultados y fallos de verificación.

Los 429 y fallos transitorios externos no pueden excluirse por completo. Se
mantienen reintentos acotados y pausas compartidas; el resultado de cero 429
se refiere a las cargas simuladas descritas arriba.

## Reproducción

Desde `src/backend/compatibilties`:

```powershell
C:/RepnetPlatform1.0/.venv/Scripts/python.exe -m unittest discover -s tests -q
C:/RepnetPlatform1.0/.venv/Scripts/python.exe scripts/benchmark_compatibility_exceptions.py --baseline-ref 0407a8bdb91e3b7af5e2d3c9ad47075cf530449b --reader --output ../../../artifacts/compatibility-exceptions-performance-2026-11-05/baseline.json
C:/RepnetPlatform1.0/.venv/Scripts/python.exe scripts/benchmark_compatibility_exceptions.py --reader --output ../../../artifacts/compatibility-exceptions-performance-2026-11-05/optimized.json
C:/RepnetPlatform1.0/.venv/Scripts/python.exe scripts/benchmark_compatibility_exceptions.py --baseline-ref 0407a8bdb91e3b7af5e2d3c9ad47075cf530449b --scenario duplicates --repeat 1 --rate-scale 10 --output ../../../artifacts/compatibility-exceptions-performance-2026-11-05/rate-baseline.json
C:/RepnetPlatform1.0/.venv/Scripts/python.exe scripts/benchmark_compatibility_exceptions.py --scenario duplicates --repeat 1 --rate-scale 10 --output ../../../artifacts/compatibility-exceptions-performance-2026-11-05/rate-optimized.json
C:/RepnetPlatform1.0/.venv/Scripts/python.exe scripts/benchmark_compatibility_exceptions.py --scenario shared_workers --repeat 1 --rate-scale 10 --output ../../../artifacts/compatibility-exceptions-performance-2026-11-05/shared-workers.json
```

Para activar las mejoras falta desplegar el backend con los workers que
procesan excepciones. La cuota compartida requiere que todos usen el mismo
Redis. No se ha ejecutado un despliegue ni una carga real sobre Mercado Libre.
