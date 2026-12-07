# Registro de decisiones — Gateway_prepagos

Desvíos del PRD y decisiones técnicas importantes, con su motivo. La más reciente arriba.

## 2026-12-07 — Despliegue (paso 8)

- **Despliegue con `deploy/desplegar.sh`** (root, ejecutado desde `/opt`): clona con `--no-local` desde la copia de desarrollo (ningún archivo de `/opt` queda del usuario `gateway`), deja el commit en `detached HEAD`, instala dependencias con `uv sync --frozen --no-dev` (hashes de `uv.lock`), migra como `gateway` y reinstala las unidades systemd. No toca Nginx ni el archivo `env`.
- **uv para root en `/usr/local/bin`**: el VPS no tiene `python3-venv` (falta `ensurepip`) y root no debe ejecutar el uv de `/home/gateway/.local/bin`, que el usuario `gateway` puede modificar. Pendiente de aprobación.
- **Unidades systemd** con `ProtectSystem=strict`, `ProtectHome=yes`, sin capacidades y `Restart=always`. El worker usa `KillMode=mixed` y `TimeoutStopSec=180` (un topup tarda hasta 130 s).
- **Nginx:** el sitio `default` deja de estar habilitado; `deploy/nginx-recargas.conf` tiene servidores por defecto que cortan cualquier otro nombre (`return 444` en el 80, `ssl_reject_handshake` en el 443). Solo se publican `/v1/` y `/health`. `X-Forwarded-For` se reemplaza con `$remote_addr`; `limit_req` de 10 solicitudes/s por IP (ráfaga de 20) antes de la API.
- **Firewall: el puerto 80 queda abierto** (desvío del brief, que pide solo 22 y 443). certbot renueva el certificado con el autenticador nginx, cuyo desafío HTTP-01 entra por el 80; además el 80 redirige a HTTPS. Sin el 80 la renovación fallaría y el certificado vence el 2027-02-21. Alternativa si Skilamy prefiere cerrarlo: desafío DNS-01, que necesita acceso a la API del DNS de skilamy.com. Verificado con `sudo ufw status verbose` el 2026-12-07: 22 (LIMIT), 80 y 443, el resto denegado.
- **Backups:** el PRD pide dump diario cifrado hacia Nextcloud (Hetzner); configurar ese envío toca un servidor de Skilamy distinto del VPS, así que queda fuera del paso 8 salvo aprobación. El README documenta qué respaldar y cómo restaurar.

## 2026-12-06 — Worker y reconciliación (paso 7)

- **`transactionCurrencyCode` no acepta la moneda local (verificado en sandbox con `estimatecost`, 2026-12-06).** Todos los SKUs RTR de Jamaica y Costa Rica tienen `faceValueCurrency = USD` y entregan en moneda local. Resultados:
  - `skuId 4057` (Flow 10 USD fijo) con `1400 JMD` → HTTP 500, `responseCode -1`, «Product does not support transaction in JMD». Con `10 USD` → OK, `localCurrencyAmount 1400.00 JMD`, `invoiceAmount 9.011`.
  - `skuId 4602` (Digicel 5–100 USD, rango) con `1000 JMD` o `500 JMD` → mismo rechazo. Con `10 USD` → OK, `localCurrencyAmount 1605.00 JMD`, `invoiceAmount 7.895`.
  - `skuId 3390` (kolbi) y `1886` (Claro CR) con `5000 CRC` → «Product does not support transaction in CRC».
  - Coincide con la especificación: la moneda debe ser una `FaceValueCurrency` del SKU. **Contradice la regla 5 de CLAUDE.md y el brief** («transactionCurrencyCode = moneda del país»).
- **Decisión de Skilamy (2026-12-06): convertir y verificar.** Las recompensas y los topes siguen en moneda local. El worker (`app/domain/pricing.py`):
  - prefiere un SKU fijo que entregue exactamente el monto; si no hay, usa uno de rango, con el monto en USD = recompensa ÷ tasa del catálogo, **redondeado hacia arriba** al centavo (a la unidad si el SKU no admite decimales);
  - confirma con `estimatecost` la moneda local que llegaría (`localCurrencyAmount`). Tolerancia: **nunca menos** que la recompensa y **como mucho +1 %**. Si la tasa de Prepaynation difiere de la del catálogo, recalcula una vez con la tasa vigente;
  - si ningún SKU entrega el monto dentro de la tolerancia, la recarga termina en FAILED **sin llamar a topup**;
  - envía `transactionCurrencyCode` = moneda del face value del SKU (USD). Se actualizó la regla 5 de CLAUDE.md.
- **Códigos propios del gateway** en `error_code` (FAILED antes de enviar, sin llamada a topup): `gw_oper` (el lookup no dio un operador con SKUs de saldo), `gw_no_sku` (ningún SKU del operador cubre el monto), `gw_amount` (ninguno queda dentro de la tolerancia), `gw_retry` (5 fallos transitorios seguidos antes de enviar). Los códigos de Prepaynation se guardan tal cual.
- **Ejecución** (`app/worker/execute.py`):
  - `SELECT … FOR NO KEY UPDATE SKIP LOCKED`, no `FOR UPDATE`: las llamadas se registran en `topup_events` desde otra conexión y su llave foránea necesita `KEY SHARE` sobre la fila; con `FOR UPDATE` el worker se trababa.
  - No toma recargas de productos suspendidos, ni recargas live de productos que no están en live: quedan PENDING.
  - Fallos transitorios antes de enviar (red o HTTP 5xx en lookup/estimatecost, falta de credenciales): sigue PENDING y se reintenta en 60 s. Para esa espera se usan `next_check_at` y `attempts` mientras la fila está en PENDING; `attempts` vuelve a 0 al pasar a SUBMITTED.
  - Resultado del topup: `000` → SUCCESS. Código con HTTP < 500 → FAILED. Timeout, error de red, `852`, HTTP 5xx, HTTP 200 sin código o recibo ilegible → UNKNOWN.
  - Si la respuesta llega cuando la reconciliación ya cambió la fila, no se toca: queda un evento `late_response`.
- **Reconciliación** (`app/worker/reconcile.py`): UNKNOWN con consulta vencida y SUBMITTED de más de 3 minutos. Espera 30 s, 1, 2 y 5 min, y luego cada 15 min.
  - `000` → SUCCESS; `852` → sigue UNKNOWN; otro código con HTTP 200 → FAILED.
  - **`043` («la transacción no existe», verificado en sandbox) → FAILED solo si pasaron 10 minutos desde el envío**; antes, sigue UNKNOWN, por si Prepaynation aún no la registró.
  - Error de red, HTTP 5xx o 4xx sin código (p. ej. 401): el problema es la consulta, no la recarga → sigue UNKNOWN.
  - `gateway topup recheck` consulta ya, pero no toca una SUBMITTED de menos de 3 minutos (el worker puede estar esperando la respuesta).
- **Catálogo:** el worker lo sincroniza al arrancar y cada 24 h, para cada entorno con credenciales; si falla, reintenta en 1 h.
- **Hora de los eventos:** los eventos de transición guardan la hora de Python, no `now()` de PostgreSQL (que es el inicio de la transacción y desordenaba la línea de tiempo).
- **Detener el worker:** SIGTERM termina la recarga en curso, que puede tardar hasta 130 s. La unidad de systemd del paso 8 necesita `TimeoutStopSec` de más de 140 s.
- **Prueba contra el sandbox (2026-12-06, `tests/sandbox/test_sandbox_worker.py`):**
  - lookup de `+18765550123` → Digicel (15) → SKU de rango 4602, 8.73 USD → `localCurrencyAmount` 1401.17 JMD → SUCCESS;
  - Flow (23), SKU fijo 4057, 10 USD → 1400 JMD → SUCCESS;
  - número terminado en `510` → FAILED `510` «The Sku is out of stock»;
  - número terminado en `888` → FAILED `590` «Internal system error» (la guía dice «denominación inválida»). `/transaction/status` responde el mismo `590`.
  - número terminado en `555555` → la respuesta llega a los 90 s (dentro de los 130 s) → SUCCESS;
  - número terminado en `666666` → **Cloudflare corta a los 125 s con HTTP 524** (su límite de lectura es 120 s), sin decir si la recarga se hizo → UNKNOWN, sin reenvío. `/transaction/status` responde `852` («in the process of Topup by the Carrier»); a los 5 minutos seguía en `852`. Producción también pasa por Cloudflare, así que un topup que tarde más de 120 s llegará siempre como 524: tratarlo como ambiguo (UNKNOWN) es obligatorio.
- **Observaciones del sandbox:**
  - el recibo trae `faceValue` 0.01 y `discount` 0.01; `invoiceAmount` sí coincide con `estimatecost`;
  - **impuesto:** en Jamaica, `localCurrencyAmount` (1401.17) incluye el impuesto de venta (`salesTaxAmount` 280.23); al usuario le llega `localCurrencyAmountExcludingTax` (1120.94). La tolerancia se compara con `localCurrencyAmount`, igual que el `deliveredAmount` del catálogo con el que se validan las recompensas.
  - **Decisión de Skilamy (2026-12-06): el monto de la recompensa incluye el impuesto.** Se compara con `localCurrencyAmount` (con impuesto), como ya hace el worker.
- **SKUs de Costa Rica sin `benefitType` en el sandbox:** `benefit_type` llega vacío, así que el filtro de saldo (Talktime) no encuentra SKUs de Costa Rica en el sandbox. No afecta las pruebas (se hacen con Jamaica), pero hay que revisarlo con el catálogo de producción.

## 2026-11-23 — API v1 (paso 6)

- **Formato de error:** `{"error": "<código>", "message": "<texto>"}`. Los códigos son los del PRD; nunca se incluyen trazas ni detalles internos.
- **Códigos nuevos** (desvío, para avisar a Skilamy):
  - `invalid_request` (422): JSON mal formado, falta un campo, o llega un campo no permitido (por ejemplo `amount`: el producto nunca envía montos).
  - `unknown_operator` (422): el campo `operator` no coincide con ningún operador del catálogo del país. El mensaje lista los válidos.
  - `not_found` (404): la recarga no existe, es de otro producto o es del otro entorno.
- **Orden de validación:** la idempotencia va primero, antes de validar recompensa y teléfono. El brief pone primero las validaciones, pero así un reintento devuelve la misma transacción aunque la recompensa se haya desactivado después.
- **Creación idempotente:** `INSERT … ON CONFLICT (product_id, external_ref) DO NOTHING RETURNING id`. Si otra solicitud ganó la carrera, se devuelve esa con 200. Probado con 10 solicitudes simultáneas por HTTP: una fila, un 202 y nueve 200.
- **Teléfono:** se acepta en formato internacional o nacional del país. Debe ser válido para la región, empezar por el `dial_prefix` del país (+1876 excluye el 658 de Jamaica) y ser móvil según phonenumbers.
- **`operator`:** es el *nombre* del operador (Kolbi, Claro, Liberty, como dicen las notas del PRD). Se resuelve al `operatorId` de Prepaynation con el catálogo del entorno de la llave, sin distinguir mayúsculas. Se guarda con `operator_source = user`.
- **Visibilidad:** un producto solo ve sus recargas y solo las del entorno de su llave (separación estricta test/live).
- **Respuesta de consulta:**
  - campos: `id`, `external_ref`, `status`, `env`, `reward_code`, `amount` (número JSON), `currency`, `phone`, `error_code`, `created_at` y `finalized_at`;
  - `error_code` es el código de Prepaynation y solo aparece si la recarga terminó en FAILED.
- **Rate limiting y lista de IPs, adelantados a la fase 1** a pedido de Skilamy (2026-11-23):
  - **Rate limiting por producto** (suma de todas sus llaves; el PRD dice «por llave»):
    - `products.rate_limit_per_minute`, 60 por defecto, se cambia con `gateway product set-rate-limit`;
    - contador por minuto en la tabla `api_rate_windows`, incrementado con un UPSERT atómico. No hace falta Redis y funciona con varios procesos de la API;
    - al superarlo responde 429 `rate_limited` con `Retry-After`. Las llaves inválidas no consumen el límite del producto.
  - **Lista de IPs** (`products.allowed_ips`, IP o red CIDR, se cambia con `gateway product set-ips`):
    - vacía = cualquier IP; con lista, otra IP recibe 403 `ip_not_allowed` (código nuevo);
    - la IP real la entrega Nginx. En el paso 8, Nginx debe **reemplazar** `X-Forwarded-For` con `$remote_addr` (no agregarle), y uvicorn solo confía en 127.0.0.1. Si no, un cliente podría falsear su IP.
  - Defensa adicional prevista para el paso 8: `limit_req` de Nginx por IP antes de llegar a la API.

**Idempotencia por entorno (aprobado por Skilamy el 2026-11-23; desvío del PRD y del CLAUDE.md original):**

- La única pasa a ser `(product_id, env, external_ref)`. Una prueba en sandbox con `user_123:curso_7` ya no bloquea la recarga real de producción con la misma referencia.
- Dentro de cada entorno, la idempotencia es igual que antes.
- La migración crea la restricción nueva antes de quitar la vieja.
- CLAUDE.md quedó actualizado.

**Topes de presupuesto y límite por teléfono (RF7), adelantados a la fase 1 (aprobado por Skilamy el 2026-11-23):**

- **Moneda de los topes:** la moneda local del país (CRC), sobre el monto de las recompensas.
  - Se cambió la recomendación anterior (USD sobre `invoiceAmount`): el costo en USD solo se conoce después de ejecutar y depende del operador; el monto local se conoce exacto antes.
  - El gasto en USD queda para los reportes.
- **Qué cuenta:** las recargas del mismo producto y entorno en PENDING, SUBMITTED, UNKNOWN o SUCCESS. Una UNKNOWN pudo haber cobrado; las FAILED liberan el presupuesto. Test y live tienen consumos separados.
- **Día y mes** según la zona horaria del país (nueva columna `countries.timezone`, p. ej. `America/Costa_Rica`). `country add` la deduce si el país tiene una sola zona; si no (Jamaica comparte +1), exige `--timezone`.
- **Límite por teléfono:** `max_per_phone` recargas en los últimos `per_phone_window_days` días (ventana móvil), por producto y entorno.
- **Atomicidad:** al crear se bloquea la fila del producto (`SELECT … FOR UPDATE`), se vuelve a buscar la `external_ref` (un reintento nunca recibe `budget_exceeded`), se evalúan los límites y se inserta.
  - Probado: con tope de 3 recompensas y 10 solicitudes simultáneas se crean exactamente 3.
  - Costo: las creaciones de un mismo producto se serializan, lo que es aceptable con el volumen esperado.
- **Errores:** 429 `budget_exceeded` y 429 `phone_limit_reached`, como en el PRD.
- **CLI:** `product set-caps`, `product set-phone-limit`; `product show` muestra topes y consumo del día y del mes.

## 2026-11-23 — Cliente de Prepaynation y catálogo (paso 5)

**Fuente:** especificación OpenAPI oficial (`/redocusaurus/api-v2.yaml`, enlazada desde el portal de desarrolladores de Valuetopup) y guías del portal (Transaction Flow, Authentication, Test Simulation).

- Portal de desarrolladores (referencia de la API v2): https://docs.valuetopup.com/api/v2/
- Especificación OpenAPI 3.0.4 («Valuetopup API Specification», versión `v2`): https://docs.valuetopup.com/redocusaurus/api-v2.yaml. El enlace de descarga del portal apunta a la misma ruta en el sandbox: https://sandbox.valuetopup.com/redocusaurus/api-v2.yaml
- No quedó anotado de cuál de los dos servidores se descargó el archivo el 2026-11-23. Las URLs se agregaron el 2026-12-04.

- **Campo `correlationId`:** la guía «Transaction Flow» lo escribe `corelationId`, pero la especificación usa `correlationId` (1 a 50 caracteres). Se usa el de la especificación.
- **Tipos:** `skuId`, `productId`, `operatorId` y `transactionId` son enteros en la API. En la base se guardan como texto, como se decidió en el paso 3.
- **`mobile`:** se envía con código de país y sin «+» (p. ej. `18765550123`), según el ejemplo del sandbox.
- **Montos:** las respuestas se leen como `Decimal`, nunca como `float`. Al enviar, se verifica que el monto se pueda representar como número JSON sin perder precisión.
- **El cliente nunca reintenta.** Un timeout o error de red lanza `PnTransportError`, con un indicador de si la petición pudo llegar. La decisión (UNKNOWN y consultar `/transaction/status`) es del worker.
- **Registro de llamadas:** cada llamada se guarda en `topup_events`, en su propia transacción, para que quede aunque la operación falle. Se guardan método, ruta, parámetros, cuerpo y respuesta, nunca cabeceras ni credenciales.
- **`pn_catalog`** se ajusta con una segunda migración, según el modelo `SkuModel` de la API:
  - el rango de cada SKU (`min`/`max`) en tres monedas: face value (`faceValueCurrency`), entregado (`deliveryCurrencyCode`) y wallet;
  - además, `exchangeRate`, `benefitType`, `validity`, `allowDecimal`, `fee` y `deliveryAmountType`;
  - se elimina `denominations`: un SKU fijo tiene mínimo = máximo.
- **Sincronización:** descarga `getproducts?categoryId=2`, `skus` y `errors`, y reemplaza la caché del entorno en una sola transacción. Si algo falla o el catálogo llega vacío, la caché anterior queda intacta. Solo se guardan SKUs de productos RTR.
- **`reward add` valida el monto (RF3)** contra el rango *entregado* de los SKUs de saldo (Talktime) de cada operador del país. Usa el catálogo del entorno del producto (test → sandbox; live/suspended → producción).
  - Si ningún operador cubre el monto, se rechaza.
  - Si falta alguno, se rechaza salvo con `--allow-partial`.
  - Si no hay catálogo, avisa.
- **Pendiente de verificar en sandbox** antes de implementar el worker (paso 7): la especificación dice que `transactionCurrencyCode` debe ser una moneda que aparezca como `FaceValueCurrency` en `/catalog/skus`. Si para Costa Rica el face value está en USD, quizás no se pueda enviar `CRC`. Se prueba con Jamaica (JMD) en el sandbox y, si hace falta, se pregunta a support@prepaynation.com.
- **Escenarios de prueba del sandbox** (guía «Test Simulation»), según cómo termina el número:
  - `666666`: timeout de 120 s;
  - `555555`: timeout de 90 s;
  - `510`: sin stock;
  - empieza por `1876` y termina en `888`: denominación inválida;
  - `500`: cuenta no activada.
- **Bloqueo (2026-11-23):** el sandbox responde HTTP 401 a todas las llamadas con las credenciales cargadas (sin espacios ni caracteres extraños). Falta la prueba manual de `balance` y `catalog sync` que pide el brief. Se pidió a Skilamy verificar las credenciales.
- **Resuelto (2026-12-06):** Skilamy recargó las credenciales y el sandbox ya responde. Prueba manual OK: `balance` (100000 disponibles), `catalog sync` (488 productos RTR, 1336 SKUs, 123 códigos de error) y `tests/sandbox` en verde.
- **`/account/balance` no sigue la especificación:** la especificación dice que `payLoad` es un número (`DecimalApiResponseViewModel`), pero el sandbox devuelve un objeto, `{"balance": -100000.000}`. Manda lo que responde la API: el cliente acepta el objeto y también el número suelto, por si producción sigue la especificación.

## 2026-11-23 — Seguridad y CLI de configuración (paso 4)

- La configuración se lee de `/etc/gateway_prepagos/env` (pydantic-settings) además del entorno, para que la CLI funcione sin exportar variables. Las variables de entorno tienen prioridad; los tests usan su propia llave maestra.
- Llaves de producto: `sk_test_` / `sk_live_` + 32 caracteres alfanuméricos de `secrets`. En base solo quedan el SHA-256 y los primeros 12 caracteres. La comparación usa `hmac.compare_digest`.
- `credentials set --env sandbox|production` pide el password sin mostrarlo y con confirmación, y lo cifra con Fernet antes de tocar la base. Con `production` exige una confirmación adicional; en esta fase no se usa.
- Paso a `live` con `product set-status` pide confirmación.
- Toda acción de la CLI que cambia datos se registra en `audit_log` (actor `cli:<usuario>`), sin llaves ni passwords.
- Pendiente para el paso 5: `reward add` todavía no valida el monto contra los rangos del catálogo de cada operador (RF3), porque el catálogo llega en ese paso. Hoy solo valida formato, monto positivo y moneda del país.

## 2026-11-23 — Modelo de datos (paso 3)

Cambios y agregados respecto a la tabla «Modelo de datos inicial» del PRD:

- **Tabla nueva `pn_error_codes`** (env, code, message): el brief pide sincronizar `/catalog/errors`, que no cabe en `pn_catalog`. Son 11 tablas en lugar de 10.
- **`topups.next_check_at`** (nuevo): próxima consulta a `/transaction/status`, para la espera creciente de la reconciliación (30 s, 1 min, 2 min, 5 min, cada 15 min). `attempts` cuenta esas consultas.
- **`topup_events`**: `topup_id` admite NULL para registrar también las llamadas que no son de una recarga (balance, catálogo), como pide el brief («cada llamada se registra en topup_events»). Se agregan `env` y `http_status`.
- **`products.webhook_secret` → `webhook_secret_enc`**: el secreto HMAC se guarda cifrado con Fernet, igual que las credenciales.
- **`pn_catalog.product_id` → `pn_product_id`**, para no confundirlo con nuestros productos. Se agregan `product_name`, `operator_name` y `raw` (respuesta original, por si el formato del catálogo trae algo que no se modeló).
- **Un solo vocabulario de entorno: `test` / `live`** en llaves, recargas, catálogo y settings (test = sandbox, live = producción). La CLI acepta `--env sandbox|production` y lo traduce.
- **`settings`** es una fila por entorno: `pn_user_id`, `pn_password_enc` (Fernet), `wallet_currency`, `low_balance_threshold` (valor absoluto).
- **`operator_source`** con valores `lookup` / `user` (el PRD dice «lookup/usuario»).
- **Identificadores de Prepaynation** (`sku_id`, `operator_id`, `transactionId`…) como texto, para no depender de su tipo.
- **`external_ref`** de hasta 200 caracteres; el PRD no fija un largo.
- **ID de recarga** `tp_` + ULID (29 caracteres) y `correlation_id` = ULID (26 caracteres). El ULID se implementa en `app/ids.py` para no sumar una dependencia.
- **Enumeraciones** como VARCHAR + CHECK, no ENUM nativo de PostgreSQL, porque son más fáciles de migrar.

Reglas que garantiza la base, además de las únicas (product_id, external_ref) y correlation_id:

- **Trigger `topups_guard`**:
  - toda recarga nueva entra en PENDING;
  - solo se permiten PENDING → SUBMITTED | FAILED, SUBMITTED → SUCCESS | FAILED | UNKNOWN y UNKNOWN → SUCCESS | FAILED (PENDING → FAILED es el rechazo antes del envío);
  - una fila en estado final no se modifica;
  - identidad, monto, moneda, teléfono, external_ref y correlation_id no cambian nunca, y SKU, operador y submitted_at no cambian después del envío.
- **CHECK**:
  - SUCCESS exige `pn_response_code = '000'`;
  - los estados finales exigen `finalized_at`, y lo que pasó por SUBMITTED exige `submitted_at`;
  - teléfono en E.164, montos positivos y prefijo de llave coherente con su entorno.

Pregunta abierta para Skilamy (afecta la fase 2, no bloquea): ¿en qué moneda van los topes `daily_cap` y `monthly_cap`? RF7 dice «moneda local» y la tabla de decisiones dice USD sobre `invoiceAmount`. Las columnas no fijan moneda; se decide al implementar los topes. Recomendación: USD sobre `invoice_amount`, porque es el dinero que sale del wallet.

**Catálogo de Prepaynation (`docs/Product_Catalog.xlsx`, revisado el 2026-11-23).** Es el único catálogo disponible; falta confirmar si el del sandbox es el mismo.

- 8 843 SKUs y wallet siempre en USD. Columnas: Product Id, Sku Id, Country, Operator, Denomination Name, Wallet currency, Face Value (Wallet currency), Target Currency, Type, Benefit Type, Exchange Rate, validity, Delivery Amount, Product Description.
- **Corrección:** las recargas de saldo de Costa Rica (Type RTR, Benefit Type Talktime) **no son de monto fijo: son de rango**, un SKU por operador. El rango se define en USD, y el monto en CRC es USD × tipo de cambio:

  | Operador | SKU | USD | CRC | Tipo de cambio |
  |---|---|---|---|---|
  | Kolbi | 3390 | 3–50 | 1 512–25 200 | 504,00 |
  | Claro | 1886 | 7–35 | 3 474,73–17 373,65 | 496,39 |
  | Liberty | 5752 | 5–80 | 2 690,25–43 044 | 538,05 |
  | Movistar | 2374 | 4–85 | 2 104–44 710 | 526,00 |

- Los SKUs de monto fijo de Costa Rica son paquetes de Claro (Bundle «Superpack» y Data «Internet Super pack», con vigencia de 7 a 30 días). No son recargas de saldo.
- Consecuencias para el diseño:
  - Una recompensa en CRC es válida para un operador si cae dentro de su rango en CRC. Hoy el mínimo común a los cuatro operadores es el de Claro: unos 3 475 CRC. Una recompensa de 1 000 CRC no sirve para ningún operador.
  - El tipo de cambio cambia, y con él los límites en CRC. Hay que validar contra el catálogo vigente al crear la recompensa (RF3) y otra vez antes de cada recarga.
  - El costo en USD de una misma recompensa depende del operador (cada uno tiene su tipo de cambio). Afecta los topes y los reportes.
  - Movistar ya no opera en Costa Rica (lo absorbió Liberty), pero sigue en el catálogo. Hay que preguntar a Prepaynation si el SKU 2374 sigue activo.
- Jamaica (pruebas en sandbox): Digicel tiene SKUs de rango (193, 2639, 14197) y Flow tiene SKUs de monto fijo (4056 a 4075, de 5 a 100 USD). Sirve para probar ambos tipos, si el sandbox usa el mismo catálogo.
- En el paso 5 se ajusta `pn_catalog` con una migración, después de ver la respuesta real de `/catalog/skus` en el sandbox: rango en USD y en moneda local, tipo de cambio, tipo de beneficio y vigencia. Los nombres de las columnas de la hoja pueden no coincidir con los campos JSON de la API.

Tests de integración: usan un esquema temporal `test_<aleatorio>` dentro de `gateway_prepagos`, que se crea y se borra en cada ejecución. No hace falta otra base ni superusuario.

## 2026-11-23 — Esqueleto del proyecto (paso 0)

- Configuración con `pydantic-settings` (variables `GATEWAY_*`), dependencia oficial de Pydantic v2; no está en el stack listado pero no agrega servicios.
- Driver de PostgreSQL: `psycopg` 3. Conexión por socket local con autenticación peer (`postgresql+psycopg:///gateway_prepagos`), sin contraseña en la URL.
- La API arranca con `gateway serve` (uvicorn en 127.0.0.1) y sin `/docs` ni `/openapi.json` públicos.
- Repositorio git inicializado en local, sin remoto todavía.
- Migraciones en `migrations/` (como propone el brief), configuradas desde `app.config`.

## 2026-11-23 — Diferencias entre el servidor real y el brief

- Ubicación del código (no es desvío): `/home/gateway/gateway_prepagos` es la copia de desarrollo (pasos 2 a 7). En el paso 8 se despliega en `/opt/gateway_prepagos`, como dice el brief, clonando desde el repositorio: dueño root y solo lectura para el usuario `gateway`, para que el servicio no pueda modificar su propio código, no ejecute código a medio editar y las unidades systemd puedan usar `ProtectHome=yes`. Crear `/opt/gateway_prepagos` requiere sudo (lo hace quien administre el VPS).
- Base de datos: se usa la existente, `gateway_prepagos` (dueño `gateway`, sin contraseña, por socket local); el brief dice base `gateway`, que no existe en el servidor. Confirmado con Skilamy el 2026-11-23.
- Desvío: `/etc/gateway_prepagos/env` con dueño `root:gateway` y permisos `0640` (carpeta `0750`) en lugar de dueño `gateway` y `0600`, para que el servicio pueda leer su configuración pero no modificarla. Aprobado por Skilamy el 2026-11-23. La crea quien tenga sudo; la llave maestra se genera en el servidor y va directo al archivo.
- Paso 1 del brief, verificado el 2026-11-23 sin sudo:
  - Nginx activo y habilitado al arrancar; `recargas.skilamy.com` resuelve en DNS público a la IP del VPS (95.179.222.249).
  - Certificado de Let's Encrypt válido hasta 2027-02-21, renovación automática con `certbot.timer`, TLS 1.2 y 1.3. El puerto 80 solo redirige a HTTPS.
  - ufw (`sudo ufw status verbose`, 2026-11-23): entrada denegada por defecto; 22/tcp en LIMIT (frena fuerza bruta) y 80/tcp y 443/tcp permitidos, en IPv4 e IPv6. PostgreSQL escucha solo en localhost.
  - Desvío: el brief pide solo 22 y 443; el 80 queda abierto porque certbot lo usa para renovar con el desafío HTTP-01, y Nginx solo redirige a HTTPS desde ahí.
  - El sitio de Nginx todavía sirve `/var/www/html`; en el paso 8 se cambia por el proxy hacia la API (`deploy/nginx-recargas.conf`).

## 2026-11-23 — Versiones de la plataforma

- Debian 13 en lugar de Debian 12: el servidor de Vultr se instaló con trixie.
- PostgreSQL 17 en lugar de 15: es la versión de Debian 13 y recibe parches de seguridad por apt.
- Python 3.13 del sistema en lugar de 3.12: los parches de seguridad llegan por unattended-upgrades; uv configurado con UV_PYTHON_PREFERENCE=only-system.
