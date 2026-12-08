"""Compatibility for embedders that supply schedule settings to the engine (DL-591)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType

from dsl41.ir import CatalogIR
from dsl41.reload_diff import catalog_hash_v2
from dsl41.semantics import DEFAULTS, SemanticSwitches


@dataclass(frozen=True, init=False)
class Scheduler:
    """The former scheduler constructor supplies profile pins only. The run's opening
    comes from its clock observation, and the job owns its pending occurrence (DL-591)."""

    catalog_hash: str
    default_tz: str | None
    tz_aliases: Mapping[str, str]
    semantics: SemanticSwitches

    def __init__(
        self,
        catalog: CatalogIR,
        *,
        start: datetime,
        default_tz: str | None = None,
        tz_aliases: Mapping[str, str] | None = None,
        semantics: SemanticSwitches | None = None,
    ) -> None:
        object.__setattr__(self, "catalog_hash", catalog_hash_v2(catalog))
        object.__setattr__(self, "default_tz", default_tz)
        object.__setattr__(self, "tz_aliases", MappingProxyType(dict(tz_aliases or {})))
        object.__setattr__(self, "semantics", semantics or DEFAULTS)
