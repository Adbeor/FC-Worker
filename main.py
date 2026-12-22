# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2025 Amritpal Singh <amrit3701@gmail.com>

import asyncio
import os

import redis
from celery import Celery
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fc_worker import (
    export_command,
    model_configurer_command,
    refine_part_command,
    run_code_snippet_command,
)
from fc_worker.api_utils import (
    CONFIGURE_MODEL_CMD,
    EXPORT_CMDS,
    HEALTH_CHECK_CMD,
    REFINE_PART_CMD,
    RUN_CODE_SNIPPET_CMD,
    trace_log,
)
from pydantic import BaseModel

# Load environment variables from .env file
load_dotenv()

app = FastAPI()

redis_host = os.environ["REDIS_HOST"]
redis_port = os.environ["REDIS_PORT"]
redis_password = os.environ.get("REDIS_PASSWORD", "")
redis_username = os.environ.get("REDIS_USERNAME", "default")

# Configure Celery with Redis from environment variables
if redis_password:
    broker_url = result_backend = f"redis://{redis_username}:{redis_password}@{redis_host}:{redis_port}/0"
else:
    broker_url = result_backend = f"redis://{redis_host}:{redis_port}/0"
celery = Celery(__name__, broker=broker_url, backend=result_backend)

BUSY_KEY = "fc_worker:busy"
_redis_client = redis.Redis(
    host=redis_host,
    port=int(redis_port),
    username=redis_username if redis_password else None,
    password=redis_password or None,
    db=0,
    socket_connect_timeout=1.5,
    socket_timeout=1.5,
)


def _is_worker_busy() -> bool:
    try:
        if _redis_client.exists(BUSY_KEY):
            return True
        if _redis_client.llen("celery") > 0:
            return True
    except Exception:
        return False
    return False


class ModelPayload(BaseModel):
    id: str | None = None
    fileName: str | None = None
    command: str
    accessToken: str | None = None
    attributes: dict = {}
    isSharedModel: bool | None = None
    sharedModelId: str | None = None
    selectedObjects: list[str] = []
    script: str | None = None
    executionId: str | None = None


class RefinePartPayload(BaseModel):
    id: str
    fileName: str
    realName: str
    targetNames: list[str] = []
    hdFileName: str
    accessToken: str | None = None


@app.get("/worker-status")
async def worker_status():
    return {"busy": _is_worker_busy()}


@app.post("/refine-part-sync")
async def refine_part_sync(payload: RefinePartPayload):
    """
    Synchronous on-demand HD part refinement.
    If Celery is already busy with another job, immediately returns HTTP 503
    so the browser can seamlessly compute HD locally via WASM instead of waiting.
    """
    if _is_worker_busy():
        raise HTTPException(status_code=503, detail={"status": "busy", "reason": "worker_busy"})

    task = run_refine_part_task.delay(payload.model_dump())
    try:
        result = await asyncio.to_thread(task.get, timeout=25)
        return result
    except Exception as ex:
        try:
            task.revoke(terminate=False)
        except Exception:
            pass
        raise HTTPException(status_code=503, detail={"status": "busy", "reason": str(ex)[:200]})


@app.post("/2015-03-31/functions/function/invocations", status_code=202)
async def start_job(payload: ModelPayload):
    command = payload.command
    if command == HEALTH_CHECK_CMD:
        return {"Status": "OK"}
    elif command.upper() in [CONFIGURE_MODEL_CMD, *EXPORT_CMDS, RUN_CODE_SNIPPET_CMD]:
        run_background_task.delay(payload.model_dump())
        return {"Status": "Job started"}
    else:
        return f"Thank you strace, worker is running."


@celery.task
def run_background_task(payload):
    try:
        _redis_client.set(BUSY_KEY, payload.get("command", "job"), ex=300)
    except Exception:
        pass
    try:
        print(f"Processing job with payload: {payload}")
        result = lambda_handler(payload, {})
        print(f"Completed processing job with payload: {payload} And result: {result}")
        return result
    finally:
        try:
            _redis_client.delete(BUSY_KEY)
        except Exception:
            pass


@celery.task
def run_refine_part_task(payload):
    try:
        _redis_client.set(BUSY_KEY, REFINE_PART_CMD, ex=120)
    except Exception:
        pass
    try:
        return refine_part_command(payload, {})
    finally:
        try:
            _redis_client.delete(BUSY_KEY)
        except Exception:
            pass


@trace_log
def lambda_handler(event, context):
    print(f"Starting job for event: {event}")
    command = event.get("command", None)
    if command.upper() == CONFIGURE_MODEL_CMD:
        return model_configurer_command(event, context)
    elif command.upper() in EXPORT_CMDS:
        export_command(event, command)
    elif command.upper() == RUN_CODE_SNIPPET_CMD:
        return run_code_snippet_command(event, context)
    else:
        return f"Invalid command: {command}"


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8080)
