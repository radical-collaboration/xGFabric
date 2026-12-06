import asyncio
import types

from radical.asyncflow import WorkflowEngine
from digitaltwin.components import Any, ModelInvestigator, TypedData
from digitaltwin.runtime import DTRuntime, RuntimeAPI

# NOTE: `.main` pulls TensorFlow at import.  It is imported lazily inside
# the task bodies below (which run on the endpoint, where TF lives), so
# packaging/instantiating this class on the client and broker stays
# TF-free.  See service/README.md "Real workload".

from rose.al.active_learner import Learner

from ..common.dtypes import *


class FNOInvestigator(ModelInvestigator):
    def __init__(self, flow: WorkflowEngine, config: dict, logger):
        super().__init__(flow)
        self.flow = flow
        self.logger = logger

        self.learner = Learner(flow)

        # callback: trigger event
        self.incoming = asyncio.Event()
        self.batch: list[Any] = []
        self.batch_out = ()
        self.config = config.copy()
        self.config["INVESTIGATOR_NAME"] = "fno"
        self.task_counter = 0

        async def incoming_cb(in_data: TypedData):
            if not self.incoming.is_set():
                self.batch.append(in_data.data)
                self.logger.info(
                    f"FNO batch: {len(self.batch)} / {config['CSPOT_LIMIT']}"
                )
            else:
                self.logger.info(f"FNO batch: Drop... already training...")
                return
            if (
                len(self.batch) == int(config["CSPOT_LIMIT"])
                and not self.incoming.is_set()
            ):
                self.incoming.set()
                self.batch_out = tuple(self.batch)
                self.batch = []

        self.incoming_callback = incoming_cb

        @self.flow.function_task
        async def do_inference(in_data: TypedData, config=None, model="na"):
            import os as _os
            import time as _time
            _ts = _time.time()
            if model == "na" or config is None:
                # pass through, no model yet
                return TypedData(WIND_FIELD, {"arch": "na", "t": {"task_start": _ts, "task_end": _time.time(), "pid": _os.getpid()}})

            from .main import tk_fno_eval

            # model available!
            # logger.info(f"Do FNO inference: {model}")
            wind = in_data.data["wind_speed"]
            result = tk_fno_eval(config, model, wind)

            from ..common import r8_timing as _r8
            _t = dict(_r8.LAST, task_start=_ts, task_end=_time.time(), pid=_os.getpid())
            return TypedData(WIND_FIELD, {"arch": "fno", "result": result, "w": wind, "t": _t})

        self.inference_task = do_inference

        @self.flow.function_task
        async def load_model(config=None, model="na"):
            # R12: the two-phase loader, one call per pool worker and version
            from ..common import r12 as _r12
            if model == "na" or config is None:
                return _r12.worker_id()
            return _r12.load("fno", model)

        self.load_task = load_model

    # Training Pipeline

    async def do_train(self, runtime: RuntimeAPI, batch):
        # train: I need to simulate each of the points

        # this below is the sim task. It's shared, so it doesn't use
        # rose sim right here...
        sim_tasks = []
        for point in batch:
            sim_tasks.append(runtime.call_shared_subtask(SIM_MASTER, point))

        sim_fnames = await asyncio.gather(*sim_tasks)

        @self.learner.training_task(as_executable=False)
        async def do_fno(config, sims):
            import time as _time
            from ..common import r8_timing as _r8
            from .main import tk_do_fno
            _ts = _time.time()
            _out = tk_do_fno(config, sims)
            _r8.log("train", model="fno", t0=_ts, t1=_time.time(), sims=len(sims), out=_out)
            return _out

        self.config["TASK_COUNTER"] = self.task_counter
        fno_tar = await do_fno(self.config.copy(), sim_fnames)
        self.task_counter += 1

        return fno_tar

    async def main_loop(self, runtime: RuntimeAPI):
        # runtime
        runtime.set_inference_task(self.inference_task)
        if self.config.get("R12_TWO_PHASE") == "1":
            runtime.set_model_loader(
                self.load_task,
                workers=int(self.config.get("R12_WORKERS", "64")),
                parallel=int(self.config.get("R12_PARALLEL", "6")),
                timeout=float(self.config.get("R12_TIMEOUT", "180")))

        # register callback
        runtime.subscribe_to_topic(runtime.ON_INPUT, self.incoming_callback)
        runtime.publish_new_model({"config": None, "model": "na"})

        # Main loop: drain on the queue
        while True:
            await self.incoming.wait()
            batch = self.batch_out

            model = await self.do_train(runtime, batch)
            cpy = self.config.copy()
            from ..common import r12 as _r12
            _r12.publish_log("fno", model)
            runtime.publish_new_model({"config": cpy, "model": model})
            self.incoming.clear()


# Dry Run

# if __name__ == "__main__":
#     fno = FNOInvestigator(None,)
