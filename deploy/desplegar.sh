#!/usr/bin/env bash
# Instala o actualiza Gateway_prepagos en /opt/gateway_prepagos. Se ejecuta con sudo
# desde la copia de /opt (nunca desde /home: root no debe ejecutar archivos que el
# usuario gateway puede modificar):
#
#   sudo /opt/gateway_prepagos/deploy/desplegar.sh [ref]
#
# ref: rama, etiqueta o commit del repositorio fuente (por defecto: main).
# Pasos: trae el código, instala dependencias exactas de uv.lock, aplica migraciones
# como usuario gateway, instala las unidades systemd y reinicia los servicios.
# No toca Nginx ni /etc/gateway_prepagos/env.
set -euo pipefail

REF="${1:-main}"
DESTINO=/opt/gateway_prepagos
FUENTE="${GATEWAY_FUENTE:-/home/gateway/gateway_prepagos}"
ENV_FILE=/etc/gateway_prepagos/env

die() { echo "ERROR: $*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "ejecutar con sudo"
command -v uv >/dev/null || die "falta uv en el PATH de root (ver README, «Instalación»)"
[[ -f $ENV_FILE ]] || die "falta $ENV_FILE (ver README, «Variables de entorno»)"
[[ "$(stat -c '%U:%G %a' "$ENV_FILE")" == "root:gateway 640" ]] \
    || die "$ENV_FILE debe ser root:gateway 0640"

# La fuente es del usuario gateway y git (como root) exige una excepción safe.directory
# para su carpeta .git. Al clonar desde una ruta local, git borra la configuración de
# -c antes de lanzar upload-pack, así que la excepción va dentro del propio comando
# upload-pack, guardado en la configuración del clon (vale también para cada fetch).
UPLOAD_PACK="git -c safe.directory=$FUENTE/.git upload-pack"
git_() { git -C "$DESTINO" "$@"; }

# 1. Código. --no-local: copia los objetos en vez de enlazarlos, para que ningún archivo
#    de /opt sea del usuario gateway.
if [[ ! -d $DESTINO/.git ]]; then
    # clone no lee remote.origin.uploadpack (usa su propio --upload-pack): van los dos.
    git clone --no-local --upload-pack "$UPLOAD_PACK" \
        --config remote.origin.uploadpack="$UPLOAD_PACK" "$FUENTE" "$DESTINO"
fi
git_ fetch --prune origin
if git_ rev-parse --verify --quiet "origin/$REF^{commit}" >/dev/null; then
    COMMIT=$(git_ rev-parse "origin/$REF^{commit}")
else
    COMMIT=$(git_ rev-parse --verify "$REF^{commit}")
fi
ANTERIOR=$(git_ rev-parse --short HEAD 2>/dev/null || echo ninguno)
git_ checkout --quiet --detach "$COMMIT"
[[ -z "$(git_ status --porcelain --untracked-files=no)" ]] || die "$DESTINO tiene cambios locales"
chown -R root:root "$DESTINO"
chmod -R go-w "$DESTINO"
echo "Código: $ANTERIOR → $(git_ rev-parse --short HEAD)"

# 2. Dependencias exactas de uv.lock (con hashes), solo con el Python del sistema.
export UV_PYTHON_PREFERENCE=only-system UV_PYTHON_DOWNLOADS=never
( cd "$DESTINO" && uv sync --frozen --no-dev --compile-bytecode --quiet )
"$DESTINO/.venv/bin/python" -m compileall -q "$DESTINO/app" "$DESTINO/migrations"
chmod -R go-w "$DESTINO/.venv"

# 3. Migraciones, como gateway (dueño de la base por autenticación peer).
( cd "$DESTINO" && runuser -u gateway -- "$DESTINO/.venv/bin/alembic" -c "$DESTINO/alembic.ini" upgrade head )

# 4. Unidades systemd y reinicio. El worker puede tardar hasta 180 s en detenerse
#    (termina la recarga en curso).
install -o root -g root -m 0644 "$DESTINO/deploy/gateway-api.service" /etc/systemd/system/
install -o root -g root -m 0644 "$DESTINO/deploy/gateway-worker.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --quiet gateway-api.service gateway-worker.service
echo "Reiniciando servicios (el worker puede tardar hasta 3 min si hay una recarga en curso)…"
systemctl restart gateway-api.service gateway-worker.service

sleep 3
systemctl is-active --quiet gateway-api.service || die "gateway-api no arrancó: journalctl -u gateway-api -n 50"
systemctl is-active --quiet gateway-worker.service || die "gateway-worker no arrancó: journalctl -u gateway-worker -n 50"
curl -fsS --max-time 5 http://127.0.0.1:8000/health >/dev/null || die "la API no responde en 127.0.0.1:8000"
echo "Listo: $(git_ log -1 --format='%h %s')"
