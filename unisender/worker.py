"""``python -m unisender.worker``: the queue of UniSender passes, apart from the supplier collection."""
from __future__ import annotations

import logging
from time import sleep

from .service import Service, enabled

LOGGER = logging.getLogger("unisender")


def main() -> None:
    if not enabled():
        LOGGER.warning("unisender_worker_off: SKU_UNISENDER_ENABLED is not YES")
        return
    from universal_supplier.control_plane.runtime_config import guarded_connect, runtime_config
    service = Service.from_env(runtime_config(), guarded_connect)
    rotated = False
    while True:
        try:
            if not rotated:
                service.rotate_master_key()
                rotated = True
            service.tick()
        except Exception as error:  # noqa: BLE001 - keep the loop, the text may hold database values
            LOGGER.error("unisender_worker_tick_failed error=%s", type(error).__name__)
            sleep(10)
        else:
            sleep(5)


if __name__ == "__main__":
    from universal_supplier.log_setup import configure_logging

    configure_logging()
    main()
