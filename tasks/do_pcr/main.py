import asyncio
import glob
import os
import subprocess
import tempfile
import time
import logging
import random
import datetime

import cloudpickle
import numpy as np
import pandas as pd

from utils_architecture import register_task, close_task
from ..common.log_formatter import register_log

# step 1
from .partition_pcr_grid import PCR_Partition_Grid

# step 2
from .prepare_pcr_data import prepare_machine_data

# step 3
from .train_pcr_chunk import train_chunk

# inference
from .inference import predict_at_z, prepare


def tk_pcr_partition(config, sims_list, sensor_values):
    env = register_task(
        config,
        config["AGENT_NAME"],
        config["INVESTIGATOR_NAME"],
        config["TASK_NAME"],
        config["TASK_COUNTER"],
    )
    logger = register_log(env, logging.INFO)

    # close_task(env)
    # return [1, 2, 3]

    # partition PCR grid
    machinecount = int(env["PCR_MACHINE_SPLITS"])

    script_dir = os.path.dirname(__file__)
    grid = PCR_Partition_Grid(script_dir + "/grid_config.json")
    data, data_w_points = grid.partition_grid_equally(machinecount)

    sensor_df = pd.DataFrame(sensor_values)

    machine_data_outputs = prepare_machine_data(
        sensor_df, sims_list, data_w_points, env["OUTPUT_DIR"], logger
    )

    # stage the per-machine data to files and return their paths: the list
    # itself is about 10 MB, over the 2 MiB limit for a task's return value
    # through ORBIT (the investigator then received None).  tk_do_pcr runs
    # on the same endpoint and loads its file.
    paths = []
    for i, machine_data in enumerate(machine_data_outputs):
        path = os.path.join(env["OUTPUT_DIR"], f"machine_{i}.pkl")
        with open(path, "wb") as f:
            cloudpickle.dump(machine_data, f)
        paths.append(path)
    machine_data_outputs = paths

    close_task(env)
    # with open(
    #     "/global/homes/b/bcarter/pppl/repos/xGFabric-radical/debug.pkl", "wb"
    # ) as f:
    #     cloudpickle.dump((config, machine_data_outputs), f)
    return machine_data_outputs


def tk_do_pcr(config, machine_data_output):
    env = register_task(
        config,
        config["AGENT_NAME"],
        config["INVESTIGATOR_NAME"],
        config["TASK_NAME"],
        config["TASK_COUNTER"],
    )
    logger = register_log(env, logging.INFO)

    # close_task(env)
    # return env["OUTPUT_DIR"]

    if isinstance(machine_data_output, str):  # staged by tk_pcr_partition
        with open(machine_data_output, "rb") as f:
            machine_data_output = cloudpickle.load(f)

    u_id = machine_data_output["machine_id"]

    train_chunk(machine_data_output, env["OUTPUT_DIR"], logger)

    close_task(env)
    return env["OUTPUT_DIR"]


def tk_do_pcr_pack(config, *pcr_output_dirs):
    env = register_task(
        config,
        config["AGENT_NAME"],
        config["INVESTIGATOR_NAME"],
        config["TASK_NAME"],
        config["TASK_COUNTER"],
    )
    logger = register_log(env, logging.INFO)

    # close_task(env)
    # return env["OUTPUT_DIR"] + "/pcr.tar.gz"

    # results should be in env['OUTPUT_DIR']
    files_to_archive = []
    for pcr_output in pcr_output_dirs:
        files_to_archive += list(glob.glob(pcr_output + "/pcr_coefficients_*.csv"))
        files_to_archive += list(glob.glob(pcr_output + "/*.json"))

    cmd_tar = [
        "tar",
        "-czf",
        f"{env['OUTPUT_DIR']}/pcr.tar.gz",
        "--transform=s|.*/||",  # Strip directories, keep only filename
        "-T",
        "-",  # Read file list from stdin
    ]

    tarproc = subprocess.Popen(
        cmd_tar,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )

    tarproc.communicate(input="\n".join(files_to_archive))

    if tarproc.returncode != 0:
        logger.warning("Error executing tar!")
        raise ValueError(f"Error executing tar! Files: {files_to_archive}")

    close_task(env)
    return env["OUTPUT_DIR"] + "/pcr.tar.gz"


def tk_pcr_eval(config, path_to_pcr_tar, wind):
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
    _key = path_to_pcr_tar
    _cached = r8_timing.warm() and _key in r8_timing.CACHE
    if _cached:
        _t2 = time.time()
        df = r8_timing.CACHE[_key]
        _t3 = time.time()
    else:
        cmd_tar = ["tar", "-xf", path_to_pcr_tar, "-C", env["INTERIM_DIR"]]

        tarproc = subprocess.Popen(
            cmd_tar,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        tarproc.communicate()

        if tarproc.returncode != 0:
            logger.warning(f"Error executing tar!")
            raise ValueError(f"Error executing tar! {' '.join(cmd_tar)}")

        _t2 = time.time()
        df = prepare(env["INTERIM_DIR"], logger)
        _t3 = time.time()
        if r8_timing.warm():
            r8_timing.CACHE[_key] = (df,)


    out = []
    out.append(predict_at_z(df, wind, 1))
    out.append(predict_at_z(df, wind, 3))
    out.append(predict_at_z(df, wind, 5))
    _t4 = time.time()
    close_task(env, clean=True)
    _t5 = time.time()
    r8_timing.LAST.clear()
    r8_timing.LAST.update(eval_start=_t0, setup_s=_t1 - _t0, extract_s=_t2 - _t1,
                          reload_s=_t3 - _t2, field_s=_t4 - _t3, cleanup_s=_t5 - _t4,
                          cached=_cached)
    return out
