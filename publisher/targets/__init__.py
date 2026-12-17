"""Targets of the publisher.  E0 defines the interface only; ``sterbrust_bitrix`` and ``kda_file`` come with E2."""
from .base import SITE_TARGET_METHODS, SiteTarget

__all__ = ["SiteTarget", "SITE_TARGET_METHODS"]
