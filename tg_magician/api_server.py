from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel


PROJECT_ROOT = Path(__file__).resolve().parent.parent


class CommandRequest(BaseModel):
    command: str


class CommandExecResponse(BaseModel):
    stdout: str
    stderr: str
    exit_code: int


class CommandStartResponse(BaseModel):
    job_id: str


class JobStatusResponse(BaseModel):
    job_id: str
    status: str
    exit_code: int | None
    error: str | None
    logs: list[str]
    next_offset: int
    progress: dict[str, Any] | None = None


@dataclass
class Job:
    job_id: str
    status: str = "running"
    exit_code: int | None = None
    error: str | None = None
    logs: list[str] = field(default_factory=list)
    progress: dict[str, Any] | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    cancel_flag: bool = False
    process: subprocess.Popen[str] | None = None

    def append_log(self, line: str) -> None:
        with self.lock:
            self.logs.append(line)

    def set_progress(self, payload: dict[str, Any]) -> None:
        with self.lock:
            self.progress = payload


class JobManager:
    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()

    def create(self) -> Job:
        jid = str(uuid.uuid4())
        job = Job(job_id=jid)
        with self.lock:
            self.jobs[jid] = job
        return job

    def get(self, job_id: str) -> Job | None:
        with self.lock:
            return self.jobs.get(job_id)

    def cancel(self, job_id: str) -> bool:
        job = self.get(job_id)
        if not job:
            return False
        job.cancel_flag = True
        if job.process and job.process.poll() is None:
            try:
                job.process.terminate()
            except Exception:
                pass
        return True


jobs = JobManager()
app = FastAPI(title="tg-magician-api")


def _normalize_commands(command: str) -> list[list[str]]:
    parts = [p.strip() for p in command.split("&&") if p.strip()]
    cmds: list[list[str]] = []
    for part in parts:
        if part.startswith("python -m tg_magician "):
            part = part[len("python -m tg_magician ") :]
        elif part.startswith("python3 -m tg_magician "):
            part = part[len("python3 -m tg_magician ") :]
        args = shlex.split(part)
        if not args:
            continue
        cmds.append([sys.executable, "-m", "tg_magician", *args])
    return cmds


def _run_subprocess(
    argv: list[str],
    *,
    job: Job | None = None,
) -> int:
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        argv,
        cwd=str(PROJECT_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    if job is not None:
        job.process = proc

    def _read_stream(stream, prefix: str) -> None:
        for line in iter(stream.readline, ""):
            s = line.rstrip("\n")
            if s.startswith("@@progress "):
                try:
                    payload = json.loads(s[len("@@progress ") :])
                    if isinstance(payload, dict):
                        job.set_progress(payload)
                except Exception:
                    pass
            if job is not None:
                job.append_log(f"[{prefix}] {s}\n")
        stream.close()

    if job is None:
        stdout, stderr = proc.communicate()
        return proc.returncode or 0

    t1 = threading.Thread(target=_read_stream, args=(proc.stdout, "stdout"), daemon=True)
    t2 = threading.Thread(target=_read_stream, args=(proc.stderr, "stderr"), daemon=True)
    t1.start()
    t2.start()
    rc = proc.wait()
    t1.join()
    t2.join()
    return rc or 0


def _exec_command(command: str) -> CommandExecResponse:
    cmds = _normalize_commands(command)
    if not cmds:
        return CommandExecResponse(stdout="", stderr="", exit_code=0)

    all_out: list[str] = []
    all_err: list[str] = []
    exit_code = 0
    for argv in cmds:
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        proc = subprocess.Popen(
            argv,
            cwd=str(PROJECT_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        out, err = proc.communicate()
        if out:
            all_out.append(out)
        if err:
            all_err.append(err)
        exit_code = proc.returncode or 0
        if exit_code != 0:
            break
    return CommandExecResponse(stdout="".join(all_out), stderr="".join(all_err), exit_code=exit_code)


def _run_job(job: Job, command: str) -> None:
    cmds = _normalize_commands(command)
    if not cmds:
        job.status = "done"
        job.exit_code = 0
        job.finished_at = time.time()
        return

    for argv in cmds:
        if job.cancel_flag:
            job.status = "cancelled"
            job.exit_code = 130
            job.finished_at = time.time()
            return
        rc = _run_subprocess(argv, job=job)
        if rc != 0:
            job.status = "error"
            job.exit_code = rc
            job.error = f"command failed: exit_code={rc}"
            job.finished_at = time.time()
            return

    job.status = "done"
    job.exit_code = 0
    job.finished_at = time.time()


@app.post("/command/exec", response_model=CommandExecResponse)
async def command_exec(req: CommandRequest) -> CommandExecResponse:
    return await asyncio.to_thread(_exec_command, req.command)


@app.post("/command", response_model=CommandStartResponse)
def command_start(req: CommandRequest) -> CommandStartResponse:
    job = jobs.create()
    t = threading.Thread(target=_run_job, args=(job, req.command), daemon=True)
    t.start()
    return CommandStartResponse(job_id=job.job_id)


@app.get("/jobs/{job_id}", response_model=JobStatusResponse)
def job_status(job_id: str, offset: int = 0) -> JobStatusResponse:
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    with job.lock:
        logs = job.logs[offset:]
        next_offset = len(job.logs)
        return JobStatusResponse(
            job_id=job.job_id,
            status=job.status,
            exit_code=job.exit_code,
            error=job.error,
            logs=logs,
            next_offset=next_offset,
            progress=job.progress,
        )


@app.post("/jobs/{job_id}/cancel")
def job_cancel(job_id: str) -> dict[str, Any]:
    ok = jobs.cancel(job_id)
    if not ok:
        raise HTTPException(status_code=404, detail="job not found")
    return {"ok": True}


@app.get("/health")
def health() -> dict[str, Any]:
    return {"ok": True, "status": "running"}


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    return {"ok": True, "status": "running"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8088)
