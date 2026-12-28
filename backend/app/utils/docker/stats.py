from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

BYTES_PER_MB = 1024 * 1024


@dataclass(frozen=True)
class ContainerStats:
    """What a running container uses, in the units of its limits: a number of the
    host's CPUs, averaged over the last second, and memory in MB. The network
    figures are totals in MB since the container started."""

    cpus_used: float
    memory_used_mb: float
    network_received_mb: float
    network_sent_mb: float


def read_stats(raw: Mapping[str, Any]) -> ContainerStats | None:
    """The daemon's statistics of a container in plain units, or None for one
    that does not run, whose statistics are empty."""
    memory = raw["memory_stats"]
    if "usage" not in memory:
        return None

    networks = (raw.get("networks") or {}).values()
    return ContainerStats(
        cpus_used=round(_cpus_used(raw["cpu_stats"], raw["precpu_stats"]), 3),
        # Without the file cache the kernel frees when memory runs short, as
        # `docker stats` counts it
        memory_used_mb=_megabytes(
            memory["usage"] - memory.get("stats", {}).get("inactive_file", 0)
        ),
        network_received_mb=_megabytes(sum(net["rx_bytes"] for net in networks)),
        network_sent_mb=_megabytes(sum(net["tx_bytes"] for net in networks)),
    )


def _cpus_used(current: Mapping[str, Any], previous: Mapping[str, Any]) -> float:
    """How many CPUs a container used between two samples: its share of the time
    that all the host's CPUs spent, idle time included."""
    used = current["cpu_usage"]["total_usage"] - previous["cpu_usage"]["total_usage"]
    spent = current["system_cpu_usage"] - previous.get("system_cpu_usage", 0)
    if used <= 0 or spent <= 0:
        return 0.0
    return float(used / spent * current["online_cpus"])


def _megabytes(size: int) -> float:
    return round(size / BYTES_PER_MB, 3)
