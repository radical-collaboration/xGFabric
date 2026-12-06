import time
import glob
import subprocess
import tempfile
import logging

import cloudpickle
import numpy as np

from .inference import (
    fno_predict_field,
    precompute_static,
    prepare,
    x_min,
    x_max,
    y_min,
    y_max,
)
from utils_architecture import register_task, close_task
from ..common.log_formatter import register_log
from .train_fno import fno_main_entry, FNO_Config


def tk_do_fno(config, sims_list):

    env = register_task(
        config,
        config["AGENT_NAME"],
        config["INVESTIGATOR_NAME"],
        "",
        config["TASK_COUNTER"],
    )
    logger = register_log(env, logging.INFO)

    logging.getLogger("matplotlib.font_manager").setLevel(logging.INFO)
    logging.getLogger("matplotlib.colorbar").setLevel(logging.INFO)

    # Short
    # close_task(env)
    # return env["OUTPUT_DIR"] + "/fno.tar.gz"

    # Require conda cfdaai

    # Start conda and then call main()

    fno_config = FNO_Config()

    # quick train:
    # fno_config.epochs = 1

    fno_main_entry(sims_list, env["OUTPUT_DIR"], fno_config, logger)

    # results should be in env['OUTPUT_DIR']
    files_to_archive = list(glob.glob(env["OUTPUT_DIR"] + "/*.weights.h5"))
    files_to_archive += list(glob.glob(env["OUTPUT_DIR"] + "/*.json"))
    files_to_archive += list(glob.glob(env["OUTPUT_DIR"] + "/*.json"))
    files_to_archive += list(glob.glob(env["OUTPUT_DIR"] + "/*.csv"))

    # keep everything after OUTPUT_DIR
    for i in range(len(files_to_archive)):
        files_to_archive[i] = files_to_archive[i][len(env["OUTPUT_DIR"]) + 1 :]

    # launch tar.
    cmd_tar = [
        "tar",
        "-czf",
        env["OUTPUT_DIR"] + "/fno.tar.gz",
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
    return env["OUTPUT_DIR"] + "/fno.tar.gz"


def _r10_load_fno(path):
    """R10: load one FNO archive into memory (model, meta, static grids)."""
    with tempfile.TemporaryDirectory(prefix="r10-fno-") as d:
        subprocess.run(["tar", "-xf", path, "-C", d], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        model, meta = prepare(d + "/model.weights.h5", d + "/model_meta.json",
                              logging.getLogger(__name__))
    return (model, meta) + tuple(precompute_static(meta))


def _r10_warm_fno():
    from ..common import r10
    model, meta, xg, yg, xl, yl = _r10_load_fno(r10.ref("fno"))
    x = np.linspace(x_min, x_max, 85)
    y = np.linspace(y_min, y_max, 38)
    fno_predict_field(model, meta, xg, yg, xl, yl, np.meshgrid(x, y), 0.5, 1)


def _r10_register():
    from ..common import r10
    r10.LOADERS["fno"] = _r10_load_fno
    r10.WARMERS["fno"] = _r10_warm_fno


_r10_register()


def tk_fno_eval(config, path_to_fno_tar, wind):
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

    # capture and save debugging

    # save = (config, path_to_fno_tar, wind)
    # with open(
    #     "/global/homes/b/bcarter/pppl/repos/xGFabric-radical/debug.pkl", "wb"
    # ) as f:
    #     cloudpickle.dump(save, f)

    # a private interim dir per call: concurrent evals share the
    # INFERENCE task dir, and close_task(clean=True) removes INTERIM_DIR
    env["INTERIM_DIR"] = tempfile.mkdtemp(dir=env["INTERIM_DIR"])

    _t1 = time.time()
    _key = path_to_fno_tar
    from ..common import r10
    _served, _mode = _key, None
    _cached = r8_timing.warm() and _key in r8_timing.CACHE
    if r10.on() and r8_timing.warm():
        _t2 = time.time()
        (model, meta, x_norm_grid, y_norm_grid, x_lin, y_lin), _served, _mode = r10.get("fno", _key)
        _t3 = time.time()
        _cached = _mode == "cached"
    elif _cached:
        _t2 = time.time()
        model, meta, x_norm_grid, y_norm_grid, x_lin, y_lin = r8_timing.CACHE[_key]
        _t3 = time.time()
    else:
        cmd_tar = ["tar", "-xf", path_to_fno_tar, "-C", env["INTERIM_DIR"]]

        tarproc = subprocess.Popen(
            cmd_tar,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        tarproc.communicate()

        if tarproc.returncode != 0:
            logger.warning(f"Error executing tar!")
            raise ValueError(f"Error executing tar! {' '.join(cmd_tar)}")

        # Now, files are in env['INTERIM_DIR']
        _t2 = time.time()
        model, meta = prepare(
            env["INTERIM_DIR"] + "/model.weights.h5",
            env["INTERIM_DIR"] + "/model_meta.json",
            logger,
        )

        x_norm_grid, y_norm_grid, x_lin, y_lin = precompute_static(meta)
        _t3 = time.time()
        if r8_timing.warm():
            r8_timing.CACHE[_key] = (model, meta, x_norm_grid, y_norm_grid, x_lin, y_lin)


    x = np.linspace(x_min, x_max, 85)  # PCR counts
    y = np.linspace(y_min, y_max, 38)  # PCR counts
    pts_interested = np.meshgrid(x, y)
    out = []
    out.append(
        fno_predict_field(
            model,
            meta,
            x_norm_grid,
            y_norm_grid,
            x_lin,
            y_lin,
            pts_interested,
            wind,
            1,
        )
    )
    out.append(
        fno_predict_field(
            model,
            meta,
            x_norm_grid,
            y_norm_grid,
            x_lin,
            y_lin,
            pts_interested,
            wind,
            3,
        )
    )
    out.append(
        fno_predict_field(
            model,
            meta,
            x_norm_grid,
            y_norm_grid,
            x_lin,
            y_lin,
            pts_interested,
            wind,
            5,
        )
    )

    _t4 = time.time()
    close_task(env, clean=True)
    _t5 = time.time()
    r8_timing.LAST.clear()
    r8_timing.LAST.update(eval_start=_t0, setup_s=_t1 - _t0, extract_s=_t2 - _t1,
                          reload_s=_t3 - _t2, field_s=_t4 - _t3, cleanup_s=_t5 - _t4,
                          cached=_cached, r10_mode=_mode, r10_served=_served,
                          r10_fresh=_served == _key)
    return out
