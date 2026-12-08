"""Warm join (DT paper, L1 experiment), a local patch: warm the workers of a
pilot that joins the pool before they take inputs.

On with WARM_JOIN=1 in the agent config (needs R10_PREWARM=1 and
R8_WARM_MODEL=1 on the workers; R12_TWO_PHASE=1 for the active models).

R10's pre-warm runs once, at twin start, so the workers of a replacement
pilot are cold: their first answers import TensorFlow, set up CUDA and load
the model.  The agent now watches the pool with a few cheap `check` tasks;
the dispatcher routes a task to its least-loaded pilot, so a pilot that just
joined (nothing in flight) gets them.  A check that lands on an unknown host,
or on a cold worker, starts a warm burst: one `warm` task per pool worker
slot.  A `warm` task on the joining host pre-warms its worker (R10) and loads
the models that are active now (R12's loader path); on any other host it
returns at once.  While the burst runs, the joining pilot has the most tasks
in flight, so the dispatcher sends inputs to the warm pilots.

Worker-side functions here; the agent loop is in wind_agent.py.
"""
import os
import socket
import time

from . import r8_timing


def on(config) -> bool:
    return str(config.get("WARM_JOIN", "0")) == "1"


def worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def check() -> dict:
    """Report this worker's host and warm state; start warming if cold."""
    from . import r10
    state = r10._WARM["state"]
    if state == "cold" and r10.on():
        r10.prewarm_async()
    return {"host": socket.gethostname(), "worker": worker_id(),
            "state": state, "t": time.time()}


def warm(target: str, models: list) -> dict:
    """Pre-warm this worker and load `models` [(kind, path)], on `target` only."""
    host = socket.gethostname()
    if host != target:
        return {"host": host, "worker": worker_id(), "skipped": True}
    from . import r10, r12
    t0 = time.time()
    info = r10.prewarm()
    loaded = []
    for kind, path in models or []:
        try:
            r12.load(kind, path)
            loaded.append(kind)
        except Exception as exc:  # the answer path loads it on first use
            r8_timing.log("warmjoin_err", kind=kind, path=path, err=repr(exc)[:300])
    t1 = time.time()
    r8_timing.log("warmjoin", t0=t0, t1=t1, host=host, loaded=loaded,
                  state=info.get("state"), already=info.get("already"))
    return {"host": host, "worker": worker_id(), "skipped": False,
            "state": info.get("state"), "loaded": loaded, "t0": t0, "t1": t1}
