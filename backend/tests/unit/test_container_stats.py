from typing import Any

from app.utils.docker.stats import ContainerStats, read_stats

MB = 1024 * 1024
SECOND = 1_000_000_000


def raw_stats(**changes: Any) -> dict[str, Any]:
    """The daemon's statistics of a container that ran for half a second of the
    last one, on a host with 4 CPUs."""
    return {
        "cpu_stats": {
            "cpu_usage": {"total_usage": 10 * SECOND + SECOND // 2},
            "system_cpu_usage": 804 * SECOND,
            "online_cpus": 4,
        },
        "precpu_stats": {
            "cpu_usage": {"total_usage": 10 * SECOND},
            "system_cpu_usage": 800 * SECOND,
            "online_cpus": 4,
        },
        "memory_stats": {"usage": 60 * MB, "stats": {"inactive_file": 20 * MB}},
        "networks": {
            "eth0": {"rx_bytes": 3 * MB, "tx_bytes": MB},
            "eth1": {"rx_bytes": MB // 2, "tx_bytes": 0},
        },
        **changes,
    }


def test_statistics_are_read_in_plain_units() -> None:
    assert read_stats(raw_stats()) == ContainerStats(
        cpus_used=0.5,
        memory_used_mb=40,
        network_received_mb=3.5,
        network_sent_mb=1,
    )


def test_a_container_on_no_network_received_and_sent_nothing() -> None:
    raw = raw_stats()
    del raw["networks"]

    stats = read_stats(raw)

    assert stats is not None
    assert (stats.network_received_mb, stats.network_sent_mb) == (0, 0)


def test_the_first_sample_of_a_container_counts_from_the_host_s_start() -> None:
    # The daemon has no earlier sample to compare it with
    stats = read_stats(raw_stats(precpu_stats={"cpu_usage": {"total_usage": 0}}))

    assert stats is not None
    assert stats.cpus_used == round(10.5 / 804 * 4, 3)


def test_two_samples_of_the_same_moment_show_no_cpu_use() -> None:
    raw = raw_stats()

    stats = read_stats(raw | {"precpu_stats": raw["cpu_stats"]})

    assert stats is not None
    assert stats.cpus_used == 0


def test_a_container_that_does_not_run_has_no_statistics() -> None:
    # As the daemon answers for one
    stopped = raw_stats(
        cpu_stats={"cpu_usage": {"total_usage": 0}},
        precpu_stats={"cpu_usage": {"total_usage": 0}},
        memory_stats={},
    )

    assert read_stats(stopped) is None
