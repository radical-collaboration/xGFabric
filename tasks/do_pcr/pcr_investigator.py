import asyncio
import types

import numpy as np
from radical.asyncflow import WorkflowEngine
from digitaltwin.components import Any, ModelInvestigator, TypedData
from digitaltwin.runtime import RuntimeAPI

# NOTE: `.main` pulls scikit-learn (and the PCR train stack) at import --
# the tk_* helpers are imported lazily in the task bodies below (which run
# on the endpoint) so packaging/instantiating on client/broker stays light.

from rose.al.active_learner import Learner

from ..common.dtypes import *

import logging

logger = logging.getLogger(__name__)


class PCRInvestigator(ModelInvestigator):
    def __init__(self, flow: WorkflowEngine, config):
        super().__init__(flow)
        self.flow = flow

        @self.flow.function_task
        async def do_inference(in_data: TypedData, config=None, model="na"):
            import os as _os
            import time as _time
            _ts = _time.time()
            if model == "na" or config is None:
                # pass through, no model yet
                return TypedData(WIND_FIELD, {"arch": "na", "t": {"task_start": _ts, "task_end": _time.time(), "pid": _os.getpid()}})

            # PCR works on a range rather than a single data point.
            # for now, assume the wind is stable.
            from .main import tk_pcr_eval

            wind_single = in_data.data["wind_speed"]
            wind = np.ones(13) * wind_single
            result = tk_pcr_eval(config, model, wind)

            from ..common import r8_timing as _r8
            _t = dict(_r8.LAST, task_start=_ts, task_end=_time.time(), pid=_os.getpid())
            return TypedData(WIND_FIELD, {"arch": "pcr", "result": result, "w": wind_single, "t": _t})

        self.inference_task = do_inference

        # callback: trigger event
        self.incoming = asyncio.Event()
        self.batch: list[Any] = []
        self.batch_out = ()
        self.config = config.copy()
        self.config["INVESTIGATOR_NAME"] = "pcr"
        self.task_counter = 0

        async def incoming_cb(in_data: TypedData):
            if not self.incoming.is_set():
                self.batch.append(in_data.data)
                logger.info(f"PCR batch: {len(self.batch)} / {config['CSPOT_LIMIT']}")
            else:
                logger.info(f"PCR batch: Drop... already training...")
                return

            if (
                len(self.batch) == int(config["CSPOT_LIMIT"])
                and not self.incoming.is_set()
            ):
                self.incoming.set()
                self.batch_out = tuple(self.batch)
                self.batch = []

        self.incoming_callback = incoming_cb

        # Training Pipeline

    async def do_train(self, runtime: RuntimeAPI, batch):

        # train: I need to simulate each of the points

        # this below is the sim task. It's shared, so it doesn't use
        # rose sim right here...

        sim_tasks = []
        for point in batch:
            sim_tasks.append(runtime.call_shared_subtask(SIM_MASTER, point))

        sim_fnames = await asyncio.gather(*sim_tasks)

        # now, given the sims, create a PCR dataflow.

        @self.flow.function_task
        async def partition(config, sims, sensor_vals):
            from .main import tk_pcr_partition
            import time as _time
            from ..common import r8_timing as _r8
            _ts = _time.time()
            _out = tk_pcr_partition(config, sims, sensor_vals)
            _r8.log("train", model="pcr", step="tk_pcr_partition", t0=_ts, t1=_time.time(), out=_out)
            return _out

        @self.flow.function_task
        async def do_pcr(config, machine_data_output):
            from .main import tk_do_pcr
            import time as _time
            from ..common import r8_timing as _r8
            _ts = _time.time()
            _out = tk_do_pcr(config, machine_data_output)
            _r8.log("train", model="pcr", step="tk_do_pcr", t0=_ts, t1=_time.time(), out=_out)
            return _out

        @self.flow.function_task
        async def do_pack(config, *pcr_output_dirs):
            from .main import tk_do_pcr_pack
            return tk_do_pcr_pack(config, *pcr_output_dirs)

        self.config["TASK_NAME"] = "partition"
        self.config["TASK_COUNTER"] = self.task_counter
        parts = await partition(self.config.copy(), sim_fnames, batch)

        self.config["TASK_NAME"] = f"do_pcr/{self.task_counter}"

        tk = []
        for i, part in enumerate(parts):
            self.config["TASK_COUNTER"] = i
            tk.append(do_pcr(self.config.copy(), part))

        results = await asyncio.gather(*tk)

        self.config["TASK_NAME"] = "pack"
        self.config["TASK_COUNTER"] = self.task_counter
        finish = await do_pack(self.config.copy(), *results)
        self.task_counter += 1

        return finish

    async def main_loop(self, runtime: RuntimeAPI):
        # runtime
        runtime.set_inference_task(self.inference_task)

        # register callback
        runtime.subscribe_to_topic(runtime.ON_INPUT, self.incoming_callback)
        runtime.publish_new_model({"config": None, "model": "na"})

        # Main loop: drain on the queue
        while True:
            await self.incoming.wait()
            batch = self.batch_out

            model = await self.do_train(runtime, batch)
            cpy = self.config.copy()
            runtime.publish_new_model({"config": cpy, "model": model})
            self.incoming.clear()
