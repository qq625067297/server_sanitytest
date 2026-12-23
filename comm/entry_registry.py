#!/usr/bin/env python3
"""Single registry for sanitytest entries.

CLI ``--entry`` choices, job aliases, Click ``default_map`` keys, and
workflow logger names all come from ``ENTRIES``. Add a feature here once.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple


# (alias, suite hint or None). Suite is injected only when the job has no suite.
_Alias = Tuple[str, Optional[str]]


class Entry:
    def __init__(self, name: str, logger: str, aliases: Sequence[_Alias] = ()):
        self.name = name
        self.logger = logger
        self.aliases = tuple(aliases)


# Order is the public --entry help order.
ENTRIES: Tuple[Entry, ...] = (
    Entry("flashfw_main", "flashfw", (
        ("flashfw", None),
        ("flash", None),
    )),
    Entry("flashfw_inband_main", "flashfw_inband", (
        ("flashfw_inband", None),
        ("flash_inband", None),
        ("inband_flash", None),
    )),
    Entry("reboot_main", "reboottest", (
        ("reboot", None),
        ("reboottest", None),
    )),
    Entry("switchinfo_baseline_main", "switchinfo_baseline", (
        ("switchinfo_baseline", None),
        ("switchinfo_std", None),
        ("sw_baseline", None),
    )),
    Entry("crosslink_fun_main", "crosslink_fun", (
        ("crosslink_fun", None),
        ("fun_023", None),
    )),
    Entry("lane_margin_main", "lane_margin", (
        ("lane_margin", None),
        ("lanemargin", None),
        ("lm", None),
    )),
    Entry("gpu_perf_main", "gpu_perf", (
        ("gpu_perf", None),
        ("gpuperf", None),
    )),
    Entry("switch_stress_main", "switch_stress", (
        ("switch_stress", None),
        ("switchstress", None),
        ("fabric_stress", None),
    )),
    Entry("nvme_perf_main", "nvme_perf", (
        ("nvme_perf", None),
        ("nvme", None),
    )),
    Entry("net_perf_main", "net_perf", (
        ("net_perf", None),
        ("netperf", None),
        ("ib_perf", None),
    )),
    Entry("lt_stress_main", "lt_stress", (
        ("lt_stress", None),
        ("lt_loop", "lt_loop"),
        ("mixed_stress", "mixed_stress"),
        ("mixed_stress_kill", "mixed_stress_kill"),
        ("mixed_stress_all", "mixed_stress_all"),
        ("mixed_all", "mixed_stress_all"),
        ("multi_stress", "multi_stress"),
        ("switch_system_burnin", "multi_stress"),
    )),
)

# ``run --entry`` values that mean "execute workflow.steps", not a Click command.
RUN_META_ENTRIES = ("workflow", "pipeline", "all")


def _key(text: str) -> str:
    return str(text or "").strip().lower().replace("-", "_")


def known_entries() -> Tuple[str, ...]:
    return tuple(e.name for e in ENTRIES)


def logger_for(entry: str) -> Optional[str]:
    key = _key(entry)
    for e in ENTRIES:
        if _key(e.name) == key:
            return e.logger
    return None


def logger_map() -> Dict[str, str]:
    return {e.name: e.logger for e in ENTRIES}


def alias_map() -> Dict[str, str]:
    """alias key → canonical entry. Canonical names are not included."""
    out: Dict[str, str] = {}
    for e in ENTRIES:
        for alias, _suite in e.aliases:
            k = _key(alias)
            if k in out and out[k] != e.name:
                raise RuntimeError("alias %r maps to both %s and %s" % (k, out[k], e.name))
            out[k] = e.name
    return out


def suite_hints() -> Dict[str, str]:
    out: Dict[str, str] = {}
    for e in ENTRIES:
        for alias, suite in e.aliases:
            if suite:
                out[_key(alias)] = suite
    return out


def lookup(raw: str) -> Tuple[str, Optional[str]]:
    """Return (canonical entry, suite hint or None). Raises KeyError if unknown."""
    key = _key(raw)
    if not key:
        raise KeyError(raw)
    for e in ENTRIES:
        if _key(e.name) == key:
            return e.name, None
    aliases = alias_map()
    if key not in aliases:
        raise KeyError(raw)
    return aliases[key], suite_hints().get(key)


def entry_choice_names() -> List[str]:
    """Values accepted by ``run --entry`` (canonical, aliases, workflow meta)."""
    names: List[str] = []
    seen = set()

    def _add(n: str) -> None:
        if n and n not in seen:
            seen.add(n)
            names.append(n)

    for e in ENTRIES:
        _add(e.name)
        for alias, _suite in e.aliases:
            _add(alias)
    for meta in RUN_META_ENTRIES:
        _add(meta)
    return names


def default_map_commands() -> Tuple[str, ...]:
    """Click subcommands that should inherit job YAML defaults."""
    return known_entries() + ("run",)
