"""R12 (DT paper), a local patch, never pushed: WindField on the DT
framework's two-phase model activation.

On with R12_TWO_PHASE=1 (needs the R8 warm-model cache, R8_WARM_MODEL=1).
The FNO and PINN investigators register a loader with the runtime
(`RuntimeAPI.set_model_loader`).  A published model is then loaded into
the per-worker cache on the pool workers, a few at a time, while the
active model keeps answering; the runtime activates it once every worker
reported, so the eval code finds it cached.

Which mechanism does what:
* R10's start-up pre-warm (agent config R10_PREWARM=1, one task per pool
  worker) stays: it is the cold-start fix (TensorFlow import, CUDA setup,
  first model build), not a model-update mechanism.
* R10's answer-while-loading path (stale answers, background loads) and
  the selector's prefetch are off under R12: model updates go through the
  framework's two-phase activation only.
"""
import os
import socket
import time

from . import r8_timing


def on() -> bool:
    return os.environ.get("R12_TWO_PHASE") == "1"


def worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def load(kind: str, path: str) -> str:
    """Load one archive into this worker's cache; return the worker id."""
    from . import r10
    r10._loaders()
    t0 = time.time()
    cached = path in r8_timing.CACHE
    if not cached:
        val = r10.LOADERS[kind](path)
        with r10.LOCK:
            r8_timing.CACHE[path] = val
            r10._KIND[path] = kind
            r10.SEQ[0] += 1
            r10.LATEST[kind] = (r10.SEQ[0], path)
            r10._evict(kind)
    r8_timing.log("r12load", kind=kind, key=path, cached=cached, t0=t0,
                  t1=time.time())
    return worker_id()


def publish_log(kind: str, model) -> None:
    """Broker side: record when an investigator published a model."""
    r8_timing.log("r12publish", kind=kind, model=model, t=time.time())
