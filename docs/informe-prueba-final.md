# Informe de la prueba final — Gateway_prepagos, fase 1

Prueba de los criterios de aceptación del brief técnico (paso 8), corrida el **2026-12-07** contra el sandbox de Prepaynation, en el servidor de producción (`recargas.skilamy.com`), con el código de la rama `paso-8-despliegue` desplegado en `/opt/gateway_prepagos`.

- **Producto de prueba:** `demo_jm` («Demo Jamaica (aceptación)»), país Jamaica (+1876), estado `test`.
- **Recompensas:** `DEMO_1400` (1400 JMD) y `DEMO_1000` (1000 JMD; sirve para probar un monto inválido para el SKU).
- **Llaves:** id 1 `sk_test_IB2T…` (activa), id 2 `sk_live_l5Au…` (activa, para probar el rechazo) e id 3 `sk_test_ZhI6…` (revocada durante la prueba).
- **Fuentes de la evidencia:** tablas `topups` y `topup_events`, `gateway topup show`, el log de acceso de `gateway-api` (journald) y comprobaciones repetidas el mismo día después del reinicio del VPS.

**Resultado: los 15 criterios se cumplen.** Hay tres observaciones al final que no bloquean el cierre.

## Resumen

| # | Criterio | Resultado |
|---|---|---|
| 1 | Recarga con `sk_test_` termina en SUCCESS con `transactionId`, `faceValue` e `invoiceAmount` | ✅ Cumple |
| 2 | `GET /v1/topups/{id}` y `?external_ref=` devuelven el mismo estado final | ✅ Cumple |
| 3 | `gateway topup show` muestra la línea de tiempo con cada llamada a Prepaynation | ✅ Cumple |
| 4 | La misma solicitud 5 veces → la misma transacción y un solo `topup` | ✅ Cumple |
| 5 | 10 solicitudes simultáneas con la misma `external_ref` → una sola fila | ✅ Cumple |
| 6 | Escenarios de error del sandbox → FAILED con el código de Prepaynation | ✅ Cumple (ver observación A) |
| 7 | Timeout → UNKNOWN y se resuelve solo por reconciliación, sin reenviar | ✅ Cumple |
| 8 | Worker detenido después de SUBMITTED → se resuelve por `/transaction/status`, sin segundo `topup` | ✅ Cumple |
| 9 | Llave inválida o revocada → 401; recompensa inexistente → 422; número de otro país → 422 `invalid_phone` | ✅ Cumple |
| 10 | Una llave `sk_live_` no ejecuta nada mientras el producto esté en test | ✅ Cumple |
| 11 | Recompensa con monto inválido para el SKU → rechazo antes de llamar a Prepaynation | ✅ Cumple |
| 12 | Ningún secreto en claro en la base, los logs ni el repositorio (grep y gitleaks) | ✅ Cumple |
| 13 | API solo por HTTPS en `recargas.skilamy.com`; el puerto de FastAPI no es accesible desde fuera | ✅ Cumple (puerto 80 abierto: ver observación C) |
| 14 | Tras reiniciar el VPS, API y worker arrancan solos | ✅ Cumple |
| 15 | Tests en verde, cobertura ≥ 80 % en `domain/`, `worker/` y `prepaynation/` | ✅ Cumple |

## Detalle

### Flujo normal

**1. Recarga que termina en SUCCESS.** `tp_01M98YXS2PEM8ZW9EX13FHESMP` (`DEMO_1400`, +18765550123):

- lookup → operador 15 (Digicel) → SKU de rango 4602;
- `estimatecost` con 8.73 USD → 1401.16 JMD (dentro de la tolerancia de +1 %);
- `topup` → HTTP 200, `000 Success`, en 268 ms;
- guardados: `transactionId` 143379100, `faceValue` 0.01, `invoiceAmount` 6.892 USD.

El sandbox devuelve `faceValue` 0.01 en todos los recibos (anotado en el paso 7). En producción hay que comprobar que llegue el valor real.

**2. Consultas.** `GET /v1/topups/tp_01M98YXS…` y `GET /v1/topups?external_ref=acept-normal-1796670940` respondieron 200 a las 19:16:27, las dos con SUCCESS.

**3. Línea de tiempo.** `gateway topup show tp_01M98YXS2PEM8ZW9EX13FHESMP` muestra, en orden, `validated`, `lookup`, `estimatecost`, `submitted`, `topup` y `success`. Cada llamada aparece con su cuerpo (sin credenciales), su código HTTP, el `responseCode` y la latencia.

### Idempotencia

**4. Cinco veces la misma solicitud.** A las 19:15:40, `acept-normal-1796670940` se envió 5 veces: la primera recibió 202 y las otras cuatro, 200 con la misma recarga. En `topup_events` hay **una sola** llamada a `/transaction/topup` para esa recarga.

**5. Diez solicitudes simultáneas.** A las 19:15:47, `acept-concurrente-1796670946` se envió 10 veces a la vez por HTTPS: un 202 y nueve 200, **una fila** y **una** llamada `topup`. El test automatizado de concurrencia (`tests/integration`) también está en verde.

### Fallos y timeouts

**6. Escenarios de error del sandbox** (SKU fijo 4057, Flow):

| Número termina en | Estado | Código guardado | Mensaje de Prepaynation |
|---|---|---|---|
| `510` | FAILED | `510` | The Sku is out of stock |
| `888` | FAILED | `590` | Internal system error occurred… |
| `500` | FAILED | `500` | The Account was not activated… |

Cada caso hizo una sola llamada `topup` y el código quedó guardado en `pn_response_code`, que la API devuelve como `error_code`.

**7. Timeout** (`acept-timeout-1796670957`, número terminado en `666666`):

| Hora (UTC) | Evento |
|---|---|
| 19:15:59 | `estimatecost` y `topup` enviado (SUBMITTED) |
| 19:18:04 | Cloudflare corta a los 125 s con HTTP 524 → **UNKNOWN**, sin reenvío |
| 19:18:35 | `/transaction/status` → `852` (en curso) → sigue UNKNOWN |
| 19:19:36 | `/transaction/status` → `000` → **SUCCESS** |

En total hubo una llamada `topup` y dos consultas de estado.

**8. Worker detenido después de SUBMITTED** (`acept-kill-1`, número terminado en `555555`, que el sandbox responde a los 90 s):

| Hora (UTC) | Evento |
|---|---|
| 19:21:14 | SUBMITTED y `topup` enviado |
| entre 19:21:14 y 19:21:34 | worker matado con SIGKILL mientras esperaba la respuesta |
| 19:21:34 | systemd vuelve a arrancar el worker |
| 19:24:16 | la reconciliación toma la recarga (SUBMITTED desde hace más de 3 minutos) → `/transaction/status` → `000` → **SUCCESS** |

No hubo un segundo `topup`. Ver la observación B.

### Validaciones

**9. Respuestas de la API** (log de acceso de las 19:14 a las 19:16):

- llave inexistente → 401 `invalid_key`;
- llave id 3: primero 200 en `GET /v1/rewards` (19:16:07); después de revocarla, 401 (19:16:08);
- `reward_code` inexistente → 422 `unknown_reward`;
- número de otro país → 422 `invalid_phone`;
- cuerpo con `amount` → 422 `invalid_request`.

**10. Llave `sk_live_` con el producto en test.** `POST /v1/topups` respondió 403 `product_suspended`. No hay ninguna recarga `live` en la base. Además, el worker nunca toma recargas live de un producto que no está en live (`test_producto_suspendido_o_live_sin_permiso_no_se_ejecuta`).

**11. Monto inválido para el SKU.** `acept-sku-1796670978` (`DEMO_1000`, operador Flow, que solo tiene un SKU fijo de 1400 JMD) terminó en FAILED con `gw_no_sku`, **sin ninguna llamada a Prepaynation**: ni lookup, ni `estimatecost`, ni `topup`.

### Seguridad y operación

**12. Secretos.**

- **Base:** el password de Prepaynation está cifrado con Fernet en los dos entornos (empieza por `gAAAA`, 140 bytes). `api_keys` guarda solo el hash y el prefijo. En un `pg_dump` completo (10.9 MB) no aparece ninguna llave `sk_test_`/`sk_live_` completa. `topup_events` no tiene passwords, cabeceras `Authorization` ni llaves.
- **Logs:** en journald de `gateway-api` y `gateway-worker` (todos los arranques) no aparecen llaves, `password`, `userId` ni `Authorization`.
- **Repositorio:** `git grep` de llaves completas en todo el historial no encuentra nada. gitleaks 8.30.1 (`gitleaks git` sobre los 32 commits y `gitleaks dir` sobre el directorio de trabajo) tampoco: *no leaks found*.

**13. HTTPS y puerto de FastAPI.**

- uvicorn escucha solo en `127.0.0.1:8000`.
- Desde la IP pública 95.179.222.249, el puerto 8000 no responde.
- `https://recargas.skilamy.com/health` → 200, con certificado de Let's Encrypt válido hasta el 2027-02-21.
- HTTP → 301 a HTTPS.
- ufw: entrada denegada por defecto; abiertos solo 22 (LIMIT), 80 y 443.
- HTTPS por IP o con otro nombre: Nginx corta la conexión.
- Solo se publican `/v1/` y `/health`; `/docs` → 404.

**14. Reinicio del VPS** (`sudo reboot`, 2026-12-07 19:29 UTC):

- `gateway-api`, `gateway-worker`, PostgreSQL y Nginx arrancaron solos y siguen sin reinicios (`NRestarts=0`);
- el worker sincronizó los catálogos al arrancar (sandbox: 488 productos y 1336 SKUs; producción: 55 productos y 331 SKUs);
- `/health` responde 200 por HTTPS y no quedó ninguna recarga en PENDING, SUBMITTED ni UNKNOWN.

**15. Tests.** `ruff` y `mypy` sin errores. `pytest tests/unit tests/integration`: **196 pasaron**. Cobertura:

| Paquete | Cobertura |
|---|---|
| `app/domain/` | 96 % |
| `app/prepaynation/` | 99 % |
| `app/worker/` | 91 % |

## Observaciones

**A. Escenario «número inválido».** La guía de escenarios del sandbox no trae un caso de número inválido en Prepaynation. Los números mal formados, de otro país o que no son móviles los rechaza el propio gateway con 422 `invalid_phone` antes de crear la recarga (criterio 9). El caso `888` («denominación inválida» según la guía) llega del sandbox como `590 Internal system error`, como ya se había visto en el paso 7.

**B. Llamada `topup` sin registrar si el worker muere a mitad.** El evento `pn_call` del `topup` se escribe al recibir la respuesta. Si el worker muere mientras espera, la llamada no queda en `topup_events`; sí quedan el evento `submitted` (con el SKU y el monto) y las consultas de estado posteriores. La seguridad no cambia, porque nunca se reenvía. Mejora posible para una fase siguiente: registrar el request antes de enviarlo.

**C. Firewall.** `sudo ufw status verbose` (2026-12-07, después del reinicio): activo, entrada denegada por defecto; solo admite 22/tcp (LIMIT), 80/tcp y 443/tcp, en IPv4 e IPv6. El brief pide solo 22 y 443: el 80 queda abierto porque certbot renueva el certificado con el autenticador nginx (desafío HTTP-01, que entra por el 80) y para redirigir HTTP a HTTPS. En el 80 solo hay un 301 a HTTPS (certbot agrega su ruta de validación únicamente mientras renueva); cualquier otro nombre o el acceso por IP se corta sin respuesta (`return 444`). Desvío anotado en `docs/decisiones.md`.

## Pendientes después de la prueba

- Decidir si se revocan las llaves de `demo_jm` (ids 1 y 2) o si se mantienen para la sesión de demostración con Skilamy.
- Merge de `paso-8-despliegue` a `main` y nuevo despliegue desde `main`.
- Copia de seguridad diaria hacia Nextcloud: fuera del paso 8 hasta que Skilamy la apruebe (ver `docs/decisiones.md`).
