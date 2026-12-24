"""Dump all stacks on SIGUSR1 in every process of the worker-error scenario.

The e2e test puts this directory on PYTHONPATH, so Python loads it at startup
in the scenario, the manager and the spawned workers, before any import that
can hang. The test sends SIGUSR1 on timeout, then runs py-spy on each
process. Yama's ptrace_scope=1 lets only ancestors attach, and py-spy is not
one, so each process allows any tracer.
"""

import ctypes
import faulthandler
import signal
import sys

faulthandler.register(signal.SIGUSR1, all_threads=True)

if sys.platform == "linux":
    PR_SET_PTRACER = 0x59616D61
    PR_SET_PTRACER_ANY = ctypes.c_ulong(-1)
    ctypes.CDLL(None).prctl(PR_SET_PTRACER, PR_SET_PTRACER_ANY)
