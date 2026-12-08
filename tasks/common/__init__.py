# L1 (local experiment): with XGF_GPU_SPREAD=<n>, each worker process uses
# one of the node's n GPUs (pid % n) instead of all of them sharing GPU 0.
# Set here, before any task module creates a TensorFlow device: the pool's
# workers are CPU workers that see every GPU, and 64 TensorFlow processes
# on one 40 GB A100 ran out of GPU memory after ~1.4 h (L1 run 62880304).
import os as _os

_n = _os.environ.get("XGF_GPU_SPREAD")
_cur = _os.environ.get("CUDA_VISIBLE_DEVICES")
if _n and (_cur is None or "," in _cur):   # unset, or all GPUs
    try:
        _os.environ["CUDA_VISIBLE_DEVICES"] = str(_os.getpid() % max(1, int(_n)))
    except ValueError:
        pass
