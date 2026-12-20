import os

from config import DEFAULT_CONFIG, load_config

_THREAD_LIBRARY_ENV = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")


def host_cores() -> int:
    return len(os.sched_getaffinity(0))


def compute_threads() -> int:
    """Threads a model fit may use: the host's cores minus Cores Left Free, at least one. Read live, so a Settings change applies to the next fit."""
    reserved = load_config().get("CPU_RESERVED_CORES", DEFAULT_CONFIG["CPU_RESERVED_CORES"])
    return max(1, host_cores() - reserved)


def thread_library_env() -> dict[str, str]:
    """Caps OpenMP/BLAS pools in a child interpreter, which read these only at start-up."""
    threads = str(compute_threads())
    return {name: threads for name in _THREAD_LIBRARY_ENV}
