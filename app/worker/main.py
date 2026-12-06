"""Servicio gateway-worker: ejecución, reconciliación y catálogo en un solo bucle.

- Al arrancar y cada 24 h sincroniza el catálogo de cada entorno con credenciales cargadas.
- En cada vuelta: reconcilia las recargas con consulta vencida y ejecuta una PENDING.
- SIGTERM/SIGINT: termina la recarga en curso y sale. Un topup puede tardar hasta 130 s,
  así que systemd debe esperar más que eso (TimeoutStopSec en la unidad).
"""

import logging
import signal
import threading
from datetime import datetime, timedelta
from types import FrameType
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app import db
from app.config import get_settings
from app.models import Setting
from app.prepaynation.catalog_sync import sync_catalog
from app.prepaynation.client import PnError
from app.prepaynation.events import persist_calls
from app.worker.common import ClientFactory, default_client_factory, utcnow
from app.worker.execute import ExecResult, execute_next
from app.worker.reconcile import reconcile_due

logger = logging.getLogger(__name__)

CATALOG_EVERY: Final = timedelta(hours=24)
CATALOG_RETRY: Final = timedelta(hours=1)  # si una sincronización falla
IDLE_SLEEP: Final = 2.0  # segundos sin trabajo antes de volver a mirar la cola
ERROR_SLEEP: Final = 10.0


def sync_catalogs(
    factory: sessionmaker[Session], client_factory: ClientFactory = default_client_factory
) -> bool:
    """Sincroniza el catálogo de cada entorno con credenciales. False si alguno falló."""
    todo_bien = True
    with factory() as s:
        entornos = [f.env for f in s.scalars(select(Setting)) if f.pn_user_id and f.pn_password_enc]
    for env in entornos:
        try:
            with factory() as s, client_factory(s, env, persist_calls(factory, env)) as c:
                r = sync_catalog(s, c)
            logger.info("Catálogo %s: %d productos, %d SKUs", env.value, r.products, r.skus)
        except PnError as e:
            todo_bien = False
            logger.error("Catálogo %s no sincronizado: %s", env.value, e)
    if not entornos:
        logger.warning("No hay credenciales de Prepaynation cargadas: catálogo sin sincronizar")
    return todo_bien


class Worker:
    def __init__(
        self,
        factory: sessionmaker[Session],
        client_factory: ClientFactory = default_client_factory,
    ) -> None:
        self.factory = factory
        self.client_factory = client_factory
        self.stop = threading.Event()
        self.next_catalog: datetime = utcnow()

    def _detener(self, signum: int, _frame: FrameType | None) -> None:
        logger.info("Señal %s: se termina la recarga en curso y se sale", signum)
        self.stop.set()

    def tick(self) -> bool:
        """Una vuelta. True si hubo trabajo (no hay que esperar antes de la siguiente)."""
        if utcnow() >= self.next_catalog:
            ok = sync_catalogs(self.factory, self.client_factory)
            self.next_catalog = utcnow() + (CATALOG_EVERY if ok else CATALOG_RETRY)
        revisadas = reconcile_due(self.factory, self.client_factory)
        resultado = execute_next(self.factory, self.client_factory)
        return revisadas > 0 or resultado not in (ExecResult.IDLE, ExecResult.DEFERRED)

    def run(self) -> None:
        signal.signal(signal.SIGTERM, self._detener)
        signal.signal(signal.SIGINT, self._detener)
        logger.info("gateway-worker iniciado")
        while not self.stop.is_set():
            try:
                hubo_trabajo = self.tick()
            except Exception:
                # Nunca un secreto en el log: las excepciones del cliente no los llevan.
                logger.exception("Error en el bucle del worker")
                self.stop.wait(ERROR_SLEEP)
                continue
            if not hubo_trabajo:
                self.stop.wait(IDLE_SLEEP)
        logger.info("gateway-worker detenido")


def run() -> None:
    logging.basicConfig(
        level=get_settings().log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    Worker(db.get_sessionmaker()).run()
