"""Publisher switches (ТЗ 5.2).  Every switch is off by default; only the exact text ``YES`` turns one on.

``STERBRUST_WRITE_ENABLE`` of the old Stage 7 contract is deliberately not read here: the old contract and the
publisher must never be switched on by one variable by accident.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

SWITCH_NAMES = ("PUBLISHER_ENABLED", "PUBLISHER_WRITE_ENABLE", "PUBLISHER_STANDING_RULES_ENABLED",
                "PUBLISHER_DWH_ENABLED", "SUPPLY_CHANNELS_ENABLED")


def _yes(env: Mapping[str, str], name: str) -> bool:
    return env.get(name, "NO").strip() == "YES"


@dataclass(frozen=True)
class Switches:
    enabled: bool = False
    write_enable: bool = False
    standing_rules_enabled: bool = False
    dwh_enabled: bool = False
    supply_channels_enabled: bool = False
    targets_enabled: frozenset[str] = frozenset()

    def may_write(self, target_code: str) -> bool:
        """The worker writes only when the section is on, writing is on and the target is on the list."""
        return self.enabled and self.write_enable and target_code in self.targets_enabled

    def may_apply_standing_rules(self, target_code: str) -> bool:
        return self.may_write(target_code) and self.standing_rules_enabled


def load(env: Mapping[str, str] | None = None) -> Switches:
    source = os.environ if env is None else env
    targets = frozenset(item.strip() for item in source.get("PUBLISHER_TARGETS_ENABLED", "").split(",") if item.strip())
    return Switches(
        enabled=_yes(source, "PUBLISHER_ENABLED"), write_enable=_yes(source, "PUBLISHER_WRITE_ENABLE"),
        standing_rules_enabled=_yes(source, "PUBLISHER_STANDING_RULES_ENABLED"),
        dwh_enabled=_yes(source, "PUBLISHER_DWH_ENABLED"), supply_channels_enabled=_yes(source, "SUPPLY_CHANNELS_ENABLED"),
        targets_enabled=targets)
