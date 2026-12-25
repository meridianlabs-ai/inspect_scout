"""Dump all stacks on SIGUSR1 in every process of the worker-error scenario.

The e2e test puts this directory on PYTHONPATH, so Python loads it at startup
in the scenario, the manager and the spawned workers, before any import that
can hang. The test sends SIGUSR1 on timeout.
"""

import faulthandler
import signal

faulthandler.register(signal.SIGUSR1, all_threads=True)
