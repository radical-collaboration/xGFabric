import time
import glob
import subprocess
import tempfile
import logging

import cloudpickle
import numpy as np

from utils_architecture import register_task, close_task
from ..common.log_formatter import register_log
from .MPWB2_CFD import PINN_Config, pinn_main_entry
from .inference import (
    pinn_predict_field,
    prepare,
    x_min,
    x_max,
    y_min,
    y_max,
    z_min,
    z_max,
)


def tk_do_pinn(config, sims_list):
    env = register_task(
        config,
        config["AGENT_NAME"],
        config["INVESTIGATOR_NAME"],
        "",
        config["TASK_COUNTER"],
    )

    # Short
    # close_task(env)
    # return env["OUTPUT_DIR"] + "/pinn.tar.gz"

    logger = register_log(env, logging.INFO)

    logging.getLogger("matplotlib.font_manager").setLevel(logging.INFO)
    logging.getLogger("matplotlib.colorbar").setLevel(logging.INFO)

    # Require conda cfdaai

    pinn_config = PINN_Config()

    # quick train:
    # pinn_config.max_points_per_file = 600
    # pinn_config.epochs = 1

    pinn_main_entry(sims_list, env["OUTPUT_DIR"], pinn_config, logger)

    # results should be in env['OUTPUT_DIR']
    files_to_archive = list(glob.glob(env["OUTPUT_DIR"] + "/*.weights.h5"))
    files_to_archive += list(glob.glob(env["OUTPUT_DIR"] + "/*.normalization.json"))
    files_to_archive += list(glob.glob(env["OUTPUT_DIR"] + "/*.model_meta.json"))
    files_to_archive += list(glob.glob(env["OUTPUT_DIR"] + "/*.run.json"))

    # keep everything after OUTPUT_DIR
    for i in range(len(files_to_archive)):
        files_to_archive[i] = files_to_archive[i][len(env["OUTPUT_DIR"]) + 1 :]

    # launch tar.
    cmd_tar = [
        "tar",
        "-czf",
        env["OUTPUT_DIR"] + "/pinn.tar.gz",
        "-C",
        env["OUTPUT_DIR"],
    ] + files_to_archive
    logger.info(f"Running tar: {' '.join(cmd_tar)}")

    tarproc = subprocess.Popen(
        cmd_tar,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    tarproc.communicate()

    if tarproc.returncode != 0:
        logger.warning(f"Error executing tar!")
        raise ValueError(f"Error executing tar! Files: {files_to_archive}")

    close_task(env)
    return env["OUTPUT_DIR"] + "/pinn.tar.gz"


def _r10_load_pinn(path):
    """R10: load one PINN archive into memory (model, metadata)."""
    with tempfile.TemporaryDirectory(prefix="r10-pinn-") as d:
        subprocess.run(["tar", "-xf", path, "-C", d], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return tuple(prepare(d + "/pinn.weights.h5", d + "/pinn.model_meta.json",
                             logging.getLogger(__name__)))


def _r10_warm_pinn():
    from ..common import r10
    model, metadata = _r10_load_pinn(r10.ref("pinn"))
    x = np.linspace(x_min, x_max, 85)
    y = np.linspace(y_min, y_max, 38)
    pinn_predict_field(model, metadata, np.meshgrid(x, y), 0.5, z=1.0)


def _r10_register():
    from ..common import r10
    r10.LOADERS["pinn"] = _r10_load_pinn
    r10.WARMERS["pinn"] = _r10_warm_pinn


_r10_register()


def tk_pinn_eval(config, path_to_pinn_tar, wind):
    from ..common import r8_timing
    _t0 = time.time()
    env = register_task(
        config,
        config["AGENT_NAME"],
        config["INVESTIGATOR_NAME"],
        "INFERENCE",
        "",
        exist_ok=True,
    )
    logger = register_log(env, logging.INFO)

    # a private interim dir per call: concurrent evals share the
    # INFERENCE task dir, and close_task(clean=True) removes INTERIM_DIR
    env["INTERIM_DIR"] = tempfile.mkdtemp(dir=env["INTERIM_DIR"])

    _t1 = time.time()
    _key = path_to_pinn_tar
    from ..common import r10
    _served, _mode = _key, None
    _cached = r8_timing.warm() and _key in r8_timing.CACHE
    if r10.on() and r8_timing.warm():
        _t2 = time.time()
        (model, metadata), _served, _mode = r10.get("pinn", _key)
        _t3 = time.time()
        _cached = _mode == "cached"
    elif _cached:
        _t2 = time.time()
        model, metadata = r8_timing.CACHE[_key]
        _t3 = time.time()
    else:
        cmd_tar = ["tar", "-xf", path_to_pinn_tar, "-C", env["INTERIM_DIR"]]

        tarproc = subprocess.Popen(
            cmd_tar,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        tarproc.communicate()

        if tarproc.returncode != 0:
            logger.warning(f"Error executing tar!")
            raise ValueError(f"Error executing tar! {' '.join(cmd_tar)}")

        # Now, files are in env['INTERIM_DIR'], named as tk_do_pinn archived them
        _t2 = time.time()
        model, metadata = prepare(
            env["INTERIM_DIR"] + "/pinn.weights.h5",
            env["INTERIM_DIR"] + "/pinn.model_meta.json",
            logger,
        )
        _t3 = time.time()
        if r8_timing.warm():
            r8_timing.CACHE[_key] = (model, metadata)


    # wind = (np.random.rand(1) * metadata["WS_MAX"])[0]

    x = np.linspace(x_min, x_max, 85)  # PCR counts
    y = np.linspace(y_min, y_max, 38)  # PCR counts
    pts_interested = np.meshgrid(x, y)
    out = []
    out.append(pinn_predict_field(model, metadata, pts_interested, wind, z=1.0))
    out.append(pinn_predict_field(model, metadata, pts_interested, wind, z=3.0))
    out.append(pinn_predict_field(model, metadata, pts_interested, wind, z=5.0))

    _t4 = time.time()
    close_task(env, clean=True)
    _t5 = time.time()
    r8_timing.LAST.clear()
    r8_timing.LAST.update(eval_start=_t0, setup_s=_t1 - _t0, extract_s=_t2 - _t1,
                          reload_s=_t3 - _t2, field_s=_t4 - _t3, cleanup_s=_t5 - _t4,
                          cached=_cached, r10_mode=_mode, r10_served=_served,
                          r10_fresh=_served == _key)
    return out
