"""Run only the Unisender queue on the guarded Unified RC database."""
import logging
import os
from time import sleep

from ..runtime_config import guarded_connect, runtime_config
from .service import Service

LOGGER = logging.getLogger(__name__)


def main():
    if os.environ.get("SKU_UNISENDER_ENABLED") != "YES":
        return
    service = Service.from_env(runtime_config(), connection_factory=guarded_connect)
    while True:
        try:
            service.tick()
        except Exception:
            LOGGER.error("Unisender worker could not access its queue")
            sleep(10)
        else:
            sleep(2)


if __name__ == "__main__":
    from universal_supplier.log_setup import configure_logging

    configure_logging()
    main()
