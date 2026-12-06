"""R10 (DT paper), a local patch, never pushed: keep WindField answers fast
while models change.

Two application-level measures, on with R10_PREWARM=1 (needs the R8
warm-model cache, R8_WARM_MODEL=1):

* Pre-warm: a pool worker's first FNO or PINN answer used to take about
  10 s (TensorFlow import, CUDA setup, first model build).  `prewarm()`
  does that work once per worker process, with the reference archives in
  $R10_REF_DIR, before the worker serves the twin.  The agent sends one
  pre-warm task per pool worker at start (wind_agent.py), and the selector
  starts it in the background on any worker it reaches cold.

* Answer while loading: when a worker gets a newly published model it has
  not loaded yet, it answers with the latest model of the same kind it
  already holds and loads the new one in a background thread; the next
  answer on that worker uses the new model.  A worker that holds no model
  of that kind yet loads synchronously.  The selector also starts these
  loads ahead of use for the newest model of each kind it sees.

The mode of every answer (cached, stale, sync) and the model it used are
returned with the answer's timings.
"""
import os
import threading
import time

from . import r8_timing

LOCK = threading.Lock()
_WLOCK = threading.Lock()   # one pre-warm at a time per worker
INFLIGHT: dict = {}   # archive path -> threading.Event
LATEST: dict = {}     # kind -> (seq, archive path) of the newest loaded model
SEQ = [0]
LOADERS: dict = {}    # kind -> fn(archive path) -> cache value
WARMERS: dict = {}    # kind -> fn() -> None (one prediction with a loaded model)
KEEP = 3              # loaded models kept per kind and worker
_WARM = {"state": "cold", "t": None, "err": None}


def on() -> bool:
    return os.environ.get("R10_PREWARM") == "1"


def _loaders():
    # importing the task modules registers their loaders (and pulls TF)
    # importlib, not `from ..do_fno import main`: the task packages define a
    # lazy PEP 562 __getattr__ that recurses on the from-import
    import importlib
    if "fno" not in LOADERS:
        importlib.import_module("..do_fno.main", __package__)
    if "pinn" not in LOADERS:
        importlib.import_module("..do_pinn.main", __package__)


def _evict(kind):
    keys = [k for k, v in list(r8_timing.CACHE.items())
            if isinstance(v, tuple) and len(v) and k in _KIND and _KIND[k] == kind]
    cur = LATEST.get(kind, (None, None))[1]
    for k in keys[:-KEEP]:
        if k != cur:
            r8_timing.CACHE.pop(k, None)
            _KIND.pop(k, None)


_KIND: dict = {}   # archive path -> kind, for eviction


def _load(kind, key, seq):
    try:
        val = LOADERS[kind](key)
        with LOCK:
            r8_timing.CACHE[key] = val
            _KIND[key] = kind
            if seq > LATEST.get(kind, (-1, None))[0]:
                LATEST[kind] = (seq, key)
            _evict(kind)
        r8_timing.log("r10load", kind=kind, key=key, ok=True)
    except Exception as exc:  # the synchronous path retries and raises
        r8_timing.log("r10load", kind=kind, key=key, ok=False, err=repr(exc)[:300])
    finally:
        with LOCK:
            ev = INFLIGHT.pop(key, None)
        if ev is not None:
            ev.set()


def prefetch(kind, key):
    """Start loading `key` in the background unless loaded or loading."""
    _loaders()
    with LOCK:
        if key in r8_timing.CACHE:
            return None
        ev = INFLIGHT.get(key)
        if ev is not None:
            return ev
        ev = threading.Event()
        INFLIGHT[key] = ev
        SEQ[0] += 1
        seq = SEQ[0]
    threading.Thread(target=_load, args=(kind, key, seq), daemon=True,
                     name=f"r10-load-{kind}").start()
    return ev


def get(kind, key):
    """Return (model tuple, archive path used, mode)."""
    v = r8_timing.CACHE.get(key)
    if v is not None:
        return v, key, "cached"
    if os.environ.get("R12_TWO_PHASE") == "1":
        # R12: no stale answers; a worker the two-phase loader missed
        # loads here, synchronously
        _loaders()
        v = LOADERS[kind](key)
        with LOCK:
            r8_timing.CACHE[key] = v
            _KIND[key] = kind
        return v, key, "sync"
    ev = prefetch(kind, key)
    with LOCK:
        old = LATEST.get(kind, (None, None))[1]
        oldv = r8_timing.CACHE.get(old) if old else None
    if oldv is not None:
        return oldv, old, "stale"
    if ev is not None:
        ev.wait()
    v = r8_timing.CACHE.get(key)
    if v is None:  # the background load failed: load here, so the error surfaces
        v = LOADERS[kind](key)
        with LOCK:
            r8_timing.CACHE[key] = v
            _KIND[key] = kind
    return v, key, "sync"


def prefetch_models(models):
    """Selector hook: prefetch the newest published model of each kind."""
    newest = {}
    for m in models or []:
        try:
            args = m["model_args"]
            kind = (args.get("config") or {}).get("INVESTIGATOR_NAME")
            path = args.get("model")
        except Exception:
            continue
        if kind in ("fno", "pinn") and path and path != "na":
            newest[kind] = path
    for kind, path in newest.items():
        prefetch(kind, path)


def prewarm():
    """Import TF, set up CUDA and build each kind once (reference archives)."""
    with _WLOCK:
        if _WARM["state"] == "warm":
            return dict(_WARM, pid=os.getpid(), already=True)
        _WARM["state"] = "warming"
        t0 = time.time()
        try:
            _loaders()
            for kind in ("fno", "pinn"):
                WARMERS[kind]()
            _WARM.update(state="warm", t=time.time() - t0)
        except Exception as exc:
            _WARM.update(state="failed", t=time.time() - t0, err=repr(exc)[:300])
        r8_timing.log("r10warm", **_WARM)
        return dict(_WARM, pid=os.getpid(), already=False)


def prewarm_async():
    """Selector hook: warm a cold worker in the background."""
    with LOCK:
        if _WARM["state"] != "cold":
            return
        _WARM["state"] = "queued"
    threading.Thread(target=prewarm, daemon=True, name="r10-prewarm").start()


def ref(kind):
    d = os.environ.get("R10_REF_DIR", "/pscratch/sd/m/merzky/xgf_playground/WindField")
    return os.path.join(d, kind, "0", "results", f"{kind}.tar.gz")
