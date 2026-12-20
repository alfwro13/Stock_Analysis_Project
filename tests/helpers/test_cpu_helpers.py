from unittest.mock import patch

import pytest

from helpers import cpu_helpers


def _threads(cores, reserved):
    with patch.object(cpu_helpers, "host_cores", return_value=cores), \
            patch.object(cpu_helpers, "load_config", return_value={"CPU_RESERVED_CORES": reserved}):
        return cpu_helpers.compute_threads()


def test_compute_threads_is_cores_minus_the_reserve():
    assert _threads(4, 1) == 3
    assert _threads(8, 0) == 8


@pytest.mark.parametrize("cores,reserved", [(4, 4), (2, 10), (1, 1)])
def test_compute_threads_never_drops_below_one(cores, reserved):
    assert _threads(cores, reserved) == 1


def test_compute_threads_follows_a_changed_config_without_restart():
    config = {"CPU_RESERVED_CORES": 1}
    with patch.object(cpu_helpers, "host_cores", return_value=4), patch.object(cpu_helpers, "load_config", side_effect=lambda: config):
        assert cpu_helpers.compute_threads() == 3
        config["CPU_RESERVED_CORES"] = 3
        assert cpu_helpers.compute_threads() == 1


def test_compute_threads_defaults_the_reserve_when_the_key_is_missing():
    with patch.object(cpu_helpers, "host_cores", return_value=4), patch.object(cpu_helpers, "load_config", return_value={}):
        assert cpu_helpers.compute_threads() == 3


def test_thread_library_env_gives_every_library_the_compute_threads_value():
    with patch.object(cpu_helpers, "compute_threads", return_value=3):
        assert cpu_helpers.thread_library_env() == {
            "OMP_NUM_THREADS": "3",
            "OPENBLAS_NUM_THREADS": "3",
            "MKL_NUM_THREADS": "3",
        }
