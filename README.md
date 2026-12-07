# Gateway_prepagos

Servidor de Skilamy que centraliza las recargas móviles de sus productos (bot de WhatsApp,
LMS LearnDash…) hacia la API Valuetopup v2 de Prepaynation.

## Especificación

- PRD: [`docs/Gateway_prepagos — PRD.docx`](docs/Gateway_prepagos%20—%20PRD.docx)
- Brief técnico fase 1: [`docs/Gateway_prepagos — Brief técnico fase 1.docx`](docs/Gateway_prepagos%20—%20Brief%20técnico%20fase%201.docx)

Reglas de trabajo y del dominio: ver [`CLAUDE.md`](CLAUDE.md).
Desvíos y decisiones: ver [`docs/decisiones.md`](docs/decisiones.md).

Prueba final de la fase 1 (criterios de aceptación): [`docs/informe-prueba-final.md`](docs/informe-prueba-final.md).

Integración de servicios cliente: [`docs/client/`](docs/client/) — `integracion-agentes.md`
(contrato técnico, para agentes) y `Guía de conexión al gateway.docx` (para personas).

## Desarrollo

La copia de desarrollo vive en `/home/gateway/gateway_prepagos` (usuario `gateway`).

```bash
uv sync
uv run ruff check . && uv run mypy app
uv run pytest tests/unit tests/integration
uv run pytest tests/sandbox -m sandbox   # contra el sandbox real, solo a mano
uv run alembic upgrade head
uv run gateway --help
```

---

# Operación

## Cómo está montado

| Pieza | Dónde |
|---|---|
| Servidor | VPS Debian 13 (Vultr), `recargas.skilamy.com` → 95.179.222.249 |
| Código en ejecución | `/opt/gateway_prepagos` (dueño root, solo lectura para `gateway`), con su `.venv` |
| Configuración y secretos | `/etc/gateway_prepagos/env` (`root:gateway`, `0640`; carpeta `0750`) |
| Base de datos | PostgreSQL 17 local, base `gateway_prepagos`, usuario `gateway`, socket local sin contraseña |
| API | servicio `gateway-api`: uvicorn en `127.0.0.1:8000`, publicado por Nginx en `https://recargas.skilamy.com/v1/` |
| Worker | servicio `gateway-worker`: ejecuta recargas, reconcilia y sincroniza el catálogo cada 24 h |
| Proxy | Nginx (`/etc/nginx/sites-available/recargas.skilamy.com`), certificado de Let's Encrypt renovado por `certbot.timer` |
| Firewall | ufw: entrada solo 22 (LIMIT), 80 (redirige a HTTPS y renovación de certbot) y 443 |
| Logs | journald: `journalctl -u gateway-api`, `journalctl -u gateway-worker`; Nginx en `/var/log/nginx/` |

Ambos servicios corren como `gateway`, arrancan solos al reiniciar el VPS y se reinician si
se caen. No pueden escribir en disco ni ver `/home` (`ProtectSystem=strict`, `ProtectHome=yes`).

## Instalación desde cero

Requiere un usuario con sudo. Se parte de un Debian 13 con el usuario `gateway` creado.

1. **Paquetes del sistema:**

   ```bash
   sudo apt install postgresql nginx certbot python3-certbot-nginx git curl ufw
   ```

2. **uv para root** (instala las dependencias en `/opt`). Se instala una copia propia de
   root, no la del usuario `gateway`:

   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
   ```

3. **Base de datos** (autenticación peer: el usuario `gateway` del sistema entra sin contraseña):

   ```bash
   sudo -u postgres createuser gateway
   sudo -u postgres createdb -O gateway gateway_prepagos
   ```

4. **Configuración** (ver [Variables de entorno](#variables-de-entorno)). La llave maestra se
   genera en el servidor y va directo al archivo; no se copia a ningún otro lado salvo al
   gestor de secretos de Skilamy:

   ```bash
   sudo install -d -o root -g gateway -m 0750 /etc/gateway_prepagos
   sudo install -o root -g gateway -m 0640 /dev/null /etc/gateway_prepagos/env
   sudo tee /etc/gateway_prepagos/env >/dev/null <<EOF
   GATEWAY_DATABASE_URL=postgresql+psycopg:///gateway_prepagos
   GATEWAY_MASTER_KEY=$(python3 -c 'import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')
   EOF
   ```

5. **Código, dependencias, migraciones y servicios.** La primera vez se clona a mano; después
   el script se ejecuta siempre desde `/opt` (root no debe ejecutar archivos de `/home`):

   ```bash
   UP="git -c safe.directory=/home/gateway/gateway_prepagos/.git upload-pack"
   sudo git clone --no-local --upload-pack "$UP" --config remote.origin.uploadpack="$UP" \
       /home/gateway/gateway_prepagos /opt/gateway_prepagos
   sudo /opt/gateway_prepagos/deploy/desplegar.sh main
   ```

   La copia de desarrollo es del usuario `gateway`, así que git (como root) necesita la
   excepción `safe.directory`. Como git no pasa la opción `-c` a `upload-pack` al clonar desde
   una ruta local, la excepción va dentro del comando `upload-pack`: `--upload-pack` para el
   clone y `remote.origin.uploadpack` (guardado en el clon) para cada `fetch`. Se puede probar
   sin root con `GIT_TEST_ASSUME_DIFFERENT_OWNER=1`.

   El repositorio fuente es la copia de desarrollo (cuyo `origin` es
   `git@github.com:skilamy-admin/gateway_prepagos.git`). Para desplegar desde otro clon:
   `sudo GATEWAY_FUENTE=/ruta/al/clon /opt/gateway_prepagos/deploy/desplegar.sh main`.

6. **Nginx y certificado:**

   ```bash
   # si el certificado no existe todavía:
   sudo certbot certonly --nginx -d recargas.skilamy.com
   sudo install -m 0644 /opt/gateway_prepagos/deploy/nginx-recargas.conf \
       /etc/nginx/sites-available/recargas.skilamy.com
   sudo ln -sf /etc/nginx/sites-available/recargas.skilamy.com /etc/nginx/sites-enabled/
   sudo rm /etc/nginx/sites-enabled/default
   sudo nginx -t && sudo systemctl reload nginx
   sudo certbot renew --dry-run
   ```

7. **Firewall:**

   ```bash
   sudo ufw default deny incoming
   sudo ufw limit 22/tcp && sudo ufw allow 80/tcp && sudo ufw allow 443/tcp
   sudo ufw enable
   ```

8. **Datos iniciales** (como `gateway`, ver [CLI](#comandos-de-la-cli)): credenciales de
   Prepaynation, sincronización del catálogo, país, producto, llave y recompensas.

9. **Comprobar:** `curl https://recargas.skilamy.com/health` → `{"status":"ok"}`.

## Actualizar a una versión nueva

1. Unir los cambios a `main` en la copia de desarrollo (tests en verde).
2. Desplegar:

   ```bash
   sudo /opt/gateway_prepagos/deploy/desplegar.sh main     # o una etiqueta/commit
   ```

   El script trae el código, instala las dependencias exactas de `uv.lock`, aplica las
   migraciones, reinstala las unidades systemd y reinicia los servicios. El worker termina la
   recarga en curso antes de detenerse (hasta 3 minutos).

3. **Volver atrás:** `sudo /opt/gateway_prepagos/deploy/desplegar.sh <commit anterior>` (el
   script muestra el commit anterior al desplegar). Ojo: las migraciones no se deshacen solas;
   si la versión nueva migró la base, hay que bajar con `alembic downgrade` a mano.

Si cambian las unidades systemd o la configuración de Nginx, el script reinstala las unidades;
Nginx se reinstala a mano (paso 6 de la instalación).

## Variables de entorno

Se leen de `/etc/gateway_prepagos/env` (systemd las carga con `EnvironmentFile`; la CLI lee el
archivo directamente). Las variables del entorno tienen prioridad sobre el archivo. Plantilla
sin valores: [`deploy/env.example`](deploy/env.example).

| Variable | Por defecto | Qué es |
|---|---|---|
| `GATEWAY_DATABASE_URL` | `postgresql+psycopg:///gateway_prepagos` | Conexión a PostgreSQL (socket local, sin contraseña) |
| `GATEWAY_MASTER_KEY` | — (obligatoria) | Llave Fernet que cifra las credenciales de Prepaynation guardadas en la base |
| `GATEWAY_API_HOST` | `127.0.0.1` | Dónde escucha la API. No cambiar: Nginx es la única entrada |
| `GATEWAY_API_PORT` | `8000` | Puerto de la API (Nginx apunta a 8000) |
| `GATEWAY_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |

**La llave maestra no se puede perder:** sin ella no se pueden leer las credenciales de
Prepaynation guardadas (habría que volver a cargarlas con `gateway credentials set`). Si se
filtra, cambiarla: generar una nueva, volver a cargar las credenciales de los dos entornos y
reiniciar los servicios. Debe guardarse también fuera del VPS, en el gestor de secretos de Skilamy.

Tras cambiar el archivo: `sudo systemctl restart gateway-api gateway-worker`.

## Servicios

```bash
systemctl status gateway-api gateway-worker
sudo systemctl restart gateway-api
sudo systemctl restart gateway-worker      # espera a que termine la recarga en curso (≤ 3 min)
journalctl -u gateway-worker -f            # seguir el log del worker
journalctl -u gateway-api --since "1 hour ago"
```

**Detener el worker no pierde recargas:** las PENDING se quedan en la cola; una SUBMITTED cuyo
worker murió a mitad de llamada la resuelve la reconciliación por `/transaction/status` a los
3 minutos de volver a arrancar. Nunca se reenvía un topup.

**Kill switch:** `gateway product set-status <producto> suspended` detiene un producto (la API
responde 403 y el worker no ejecuta sus recargas pendientes). Para detener todo, detener
`gateway-worker`: la API sigue aceptando solicitudes, que esperan en PENDING.

## Comandos de la CLI

Se ejecutan como `gateway`. En el servidor, la CLI instalada es
`/opt/gateway_prepagos/.venv/bin/gateway` (conviene un alias `gateway`); en la copia de
desarrollo, `uv run gateway`. Todos aceptan `--help`.

| Comando | Para qué |
|---|---|
| `credentials set --env sandbox\|production` | Guarda usuario y password de Prepaynation (el password se pide sin mostrarlo y se cifra) |
| `credentials show` | Qué credenciales están cargadas (nunca el password) |
| `balance --env sandbox\|production` | Saldo del wallet (Prepaynation lo da en negativo; la CLI lo muestra disponible) |
| `catalog sync --env …` / `catalog show --country CR` | Descarga el catálogo / muestra los SKUs en caché |
| `country add` / `country list` | Países (código ISO, prefijo, moneda, zona horaria) |
| `product add` / `list` / `show` | Productos de Skilamy. Empiezan en `test` (solo sandbox) |
| `product set-status <p> test\|live\|suspended` | Pasar a producción o suspender |
| `product set-caps` / `set-phone-limit` | Topes diario/mensual (moneda local) y recargas por teléfono |
| `product set-ips` / `set-rate-limit` | IPs permitidas y solicitudes por minuto |
| `key create` / `list` / `revoke` | Llaves de API. `create` muestra la llave **una sola vez** |
| `reward add` / `list` / `disable` | Recompensas (`reward_code` → monto), validadas contra el catálogo |
| `topup show <id\|correlation_id\|external_ref>` | Una recarga y su línea de tiempo completa |
| `topup recheck <id>` | Consulta ya `/transaction/status` de una SUBMITTED o UNKNOWN. Nunca reenvía |

## Cómo leer una transacción con problemas

1. **Buscarla:** `gateway topup show <ref>` acepta el id (`tp_…`), el `correlation_id` o la
   `external_ref` que manda el producto. Si la misma `external_ref` existe en los dos entornos,
   muestra ambas.

2. **Leer el estado:**

   | Estado | Qué significa | Qué hacer |
   |---|---|---|
   | `PENDING` | En cola, todavía no se llamó a `topup` | Si lleva minutos: ¿corre el worker? ¿el producto está suspendido, o es live con el producto en test? Buscar eventos `deferred` (fallo transitorio antes de enviar, se reintenta cada 60 s) |
   | `SUBMITTED` | Se llamó a `topup` y se espera la respuesta (hasta 130 s) | Normal durante 2 minutos. Más de 3 minutos: la reconciliación la toma sola |
   | `UNKNOWN` | No se sabe si se hizo (timeout, error de red, HTTP 5xx, `852`) | Nada: la reconciliación consulta a los 30 s, 1, 2 y 5 min y luego cada 15 min. Para consultar ya: `gateway topup recheck <id>` |
   | `SUCCESS` | Prepaynation respondió `000` | Final. `transactionId` es la referencia para soporte de Prepaynation |
   | `FAILED` | Rechazada | Final. Ver `respuesta PN` |

   **Nunca crear a mano otra recarga para «reintentar» una UNKNOWN**: puede haberse hecho.
   Esperar a que la reconciliación la cierre.

3. **Leer la línea de tiempo** (hora UTC, un evento por línea):

   - `validated`: la API aceptó la solicitud;
   - `pn_call`: cada llamada a Prepaynation, con método, ruta, cuerpo, `HTTP`, `responseCode`
     y latencia en ms. Sin credenciales;
   - `deferred`: fallo transitorio antes de enviar; sigue PENDING;
   - `submitted`: SKU, monto en USD y moneda local esperada, justo antes del `topup`;
   - `success` / `failed` / `unknown`: el resultado y su motivo;
   - `recheck`: consulta pedida por la CLI;
   - `late_response`: la respuesta del topup llegó cuando la reconciliación ya había cerrado la
     fila; no cambia nada, queda como registro.

4. **Códigos de error:** los de Prepaynation se guardan tal cual (la tabla completa está en la
   caché del catálogo; ejemplos del sandbox: `510` sin stock, `590` error interno, `043` la
   transacción no existe). Los propios del gateway terminan en FAILED **sin llamar a topup**:

   | Código | Motivo |
   |---|---|
   | `gw_oper` | El lookup no dio un operador con SKUs de saldo |
   | `gw_no_sku` | Ningún SKU del operador cubre el monto |
   | `gw_amount` | Ningún SKU entrega el monto dentro de la tolerancia (nunca menos, como mucho +1 %) |
   | `gw_retry` | 5 fallos transitorios seguidos antes de enviar |

5. **Una UNKNOWN que no se cierra** (sigue en `852` después de horas): escribir a
   support@prepaynation.com con el `correlationId`, la hora del `submitted` y el entorno.

6. **Consultas directas a la base** (solo lectura), si hace falta más detalle:

   ```bash
   psql gateway_prepagos -c "select type, at, http_status, latency_ms, request, response
                              from topup_events where topup_id = 'tp_…' order by at, id"
   ```

## Backups

El PRD pide un dump diario de PostgreSQL cifrado hacia Nextcloud (Hetzner) y un backup completo
del VPS (snapshots de Vultr). **Qué hay que respaldar:**

- la base `gateway_prepagos` (contiene las credenciales cifradas, nunca en claro);
- `/etc/gateway_prepagos/env` (la llave maestra), **por separado** del dump: con los dos
  juntos se pueden descifrar las credenciales de Prepaynation.

El código no se respalda: está en GitHub.

**Hacer un dump a mano:**

```bash
pg_dump -Fc gateway_prepagos > gateway_prepagos-$(date +%F).dump    # como gateway
```

## Restaurar un backup

1. Detener los servicios, para que nada escriba mientras tanto:

   ```bash
   sudo systemctl stop gateway-worker gateway-api
   ```

2. Guardar el estado actual, por si acaso: `pg_dump -Fc gateway_prepagos > antes-de-restaurar.dump`.

3. Restaurar sobre una base vacía:

   ```bash
   sudo -u postgres dropdb gateway_prepagos
   sudo -u postgres createdb -O gateway gateway_prepagos
   pg_restore --no-owner --role=gateway -d gateway_prepagos gateway_prepagos-AAAA-MM-DD.dump   # como gateway
   ```

4. Si el dump es de una versión anterior del código, migrar:
   `cd /opt/gateway_prepagos && .venv/bin/alembic upgrade head` (como `gateway`).

5. Comprobar que la llave maestra es la que corresponde al dump: `gateway credentials show` y
   `gateway balance --env sandbox` deben funcionar. Si fallan al descifrar, restaurar también
   `/etc/gateway_prepagos/env` de esa fecha (o volver a cargar las credenciales).

6. Arrancar: `sudo systemctl start gateway-api gateway-worker`.

7. **Revisar las recargas que quedaron en el aire.** El dump no sabe qué pasó después de
   hacerse:
   - las SUBMITTED y UNKNOWN las cierra la reconciliación sola por `/transaction/status`;
   - las PENDING se ejecutarán: si el producto ya las reintentó (con otra `external_ref`) o el
     usuario ya recibió su recompensa, suspender el producto antes de arrancar el worker y
     revisarlas una por una;
   - las recargas creadas **después** del dump no están en la base: el producto puede
     reenviarlas con la misma `external_ref`. Antes de arrancar el worker, comparar con el
     historial de Prepaynation (portal o `/transaction/status` de cada `correlationId` que
     aparezca en los logs) para no pagar dos veces.

Para un VPS nuevo: instalación desde cero (pasos 1–7), luego restaurar el dump y el archivo
`env`, y seguir desde el paso 3 de esta sección.
