"""Local, project-bound durable dispatch metadata and explicit acceptance.

Only authorized parallel DAGs are queued. Credentials and graphs live in RAM.
When the sidecar stops, jobs are interrupted, never relaunched automatically.
Recovery is a fresh replay from the original committed base; retained worktrees
are not silently trusted or overwritten.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any

from app.schemas import RunDagRequest
from app.services.parallel_executor import (
    extract_modules, git, head, run_parallel_dag_stream, source_preflight, status,
)

ID = re.compile(r"^[a-f0-9]{32}$")
ACTIVE = {"queued", "running", "cancel_requested"}
RECOVERABLE = {"interrupted", "failed", "conflict", "cancelled", "paused", "rejected"}
WORKSPACE_FIELDS = {
    "status", "runId", "runDir", "integrationDir", "manifest", "baseCommit",
    "integrationCommit", "patch", "patchSha256", "sourceUnchanged", "finalTestPassed",
    "integrationClean", "agentAttempts", "modules", "conflicts",
}
MODULE_FIELDS = {
    "id", "title", "status", "dependsOn", "workDir", "baseCommit",
    "commit", "integratedCommit", "assignedEngine", "writerEngine", "files", "conflicts",
}


def _now() -> int:
    return int(time.time() * 1000)


def _scoped_dir(parent: Path, name: str, create: bool = True) -> Path:
    path = parent / name
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or (path.exists() and not path.is_dir()) or path.resolve().parent != parent:
        raise ValueError("Unsafe queue directory.")
    return path


def project_path(project: str) -> Path:
    path = Path(project).resolve()
    if not path.is_dir() or not (path / ".git").exists():
        raise ValueError("Choose a Git repository root.")
    return path


def queue_path(src: Path, create: bool = True) -> Path:
    runs = _scoped_dir(src.parent, ".mag-runs", create)
    identity = hashlib.sha256(os.fsencode(str(src))).hexdigest()
    return _scoped_dir(runs, "queue-" + identity, create)


def _fingerprint(req: RunDagRequest) -> str:
    # Retain no graph or credentials on disk. Reauthorization submits a new
    # snapshot. Positions and previous run records are not execution input.
    data = req.model_dump(mode="json", by_alias=True, exclude={"providerKeys", "projectDir", "projectPath"})
    for n in data["graph"]["nodes"]:
        for key in ("position", "runHistory"):
            n.pop(key, None)
    data["graph"]["nodes"] = [n for n in data["graph"]["nodes"] if not n.get("metadata", {}).get("traceNode")]
    ids = {n["id"] for n in data["graph"]["nodes"]}
    data["graph"]["links"] = [e for e in data["graph"]["links"] if e["source"] in ids and e["target"] in ids]
    # Lock plan, budget, and engine grants. Current historical evidence may
    # change while waiting; it is advisory and cannot add new engines.
    data["dispatchPolicy"].pop("history", None)
    data["dispatchPolicy"].pop("benchmarks", None)
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _write(path: Path, value: dict) -> None:
    if path.is_symlink():
        raise ValueError("Unsafe queue record.")
    temp = path.with_name("." + path.name + "." + uuid.uuid4().hex)
    with temp.open("x", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    temp.replace(path)


def _read(path: Path) -> dict:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 5_000_000:
        raise ValueError("Queue record not found or invalid.")
    return json.loads(path.read_text(encoding="utf-8"))


def _workspace(report: dict) -> dict:
    safe = {k:v for k,v in report.items() if k in WORKSPACE_FIELDS}
    safe["modules"] = [{k:v for k,v in m.items() if k in MODULE_FIELDS} for m in report.get("modules", [])]
    return safe


class QueueLock:
    """Nonblocking OS file lock, released on process death."""
    def __init__(self, folder: Path):
        self.file = None
        lock = folder / ".lock"
        if lock.is_symlink():
            raise ValueError("Unsafe queue lock.")
        self.file = lock.open("a+b")
        self.file.seek(0, os.SEEK_END)
        if not self.file.tell():
            self.file.write(b"0")
            self.file.flush()
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.close()
            raise ValueError("Queue is active in another backend; retry later.") from None

    def close(self):
        if self.file:
            self.file.close()
            self.file = None


class DurableQueue:
    def __init__(self):
        self.pending: dict[Path, deque] = {}
        self.workers: dict[Path, asyncio.Task] = {}
        self.current: dict[Path, tuple[str, asyncio.Task]] = {}

    def _update(self, folder: Path, record: dict, **updates):
        record.update(updatedAt=_now(), **updates)
        _write(folder / (record["id"] + ".json"), record)

    def records(self, folder: Path) -> list[dict]:
        if not folder.exists():
            return []
        records = []
        for path in folder.glob("*.json"):
            if not ID.fullmatch(path.stem):
                continue
            try:
                r = _read(path)
                if (isinstance(r,dict) and r.get("id")==path.stem and
                        isinstance(r.get("status"),str) and type(r.get("createdAt")) is int):
                    records.append(r)
            except (ValueError, OSError, KeyError, TypeError):
                continue
        return sorted(records, key=lambda r: (r.get("createdAt", 0), r["id"]), reverse=True)

    def _recover_stale(self, folder: Path):
        for r in self.records(folder):
            if r["status"] in ACTIVE:
                self._update(folder, r, status="interrupted",
                             note="Backend stopped; reauthorize replay from original base. No automatic restart.")

    def list(self, project: str) -> list[dict]:
        src=Path(project).resolve()
        if not src.is_dir() or not (src/".git").exists():
            return []  # Ordinary non-Git projects still use the original DAG.
        folder = queue_path(src, False)
        if not folder.exists():
            return []
        if folder not in self.workers:
            try:
                lock = QueueLock(folder)
            except ValueError:
                pass  # Another process actually owns the queue.
            else:
                try:
                    self._recover_stale(folder)
                finally:
                    lock.close()
        return self.records(folder)[:100]

    def _record(self, folder: Path, job_id: str):
        if not ID.fullmatch(job_id):
            raise ValueError("Invalid queue ID.")
        record = _read(folder / (job_id + ".json"))
        if record.get("id") != job_id:
            raise ValueError("Queue record identity mismatch.")
        return record

    async def enqueue(self, req: RunDagRequest, key: str | None, retry_of: str | None = None) -> dict:
        policy = req.dispatchPolicy
        if not req.projectDir or not req.allowCode or req.rootNodeId or not policy or not policy.parallelWorkers:
            raise ValueError("Queue requires explicit full isolated parallel DAG authorization.")
        _, modules, final = extract_modules(req.graph)
        if 3*len(modules) > policy.maxAgentAttempts:
            raise ValueError("Agent attempt budget too small for all modules.")
        src = project_path(req.projectDir)
        base, _ = await source_preflight(src, [m.test for m in modules]+[final])
        folder = queue_path(src)
        fingerprint = _fingerprint(req)
        lock = None
        if folder not in self.workers:
            lock = QueueLock(folder)
            self._recover_stale(folder)
        try:
            pending = self.pending.setdefault(folder, deque())
            if len(pending) >= 8:
                raise ValueError("Queue is full (8 waiting jobs).")
            if retry_of:
                prior = self._record(folder, retry_of)
                if prior["status"] not in RECOVERABLE or prior["fingerprint"] != fingerprint or prior["baseCommit"] != base:
                    raise ValueError("Replay requires a terminal recoverable run, identical authorized plan and unchanged baseline.")
            record = {"id": uuid.uuid4().hex, "status": "queued", "createdAt": _now(),
                      "baseCommit": base, "fingerprint": fingerprint, "engines": list(policy.engines),
                      "maxAgentAttempts": policy.maxAgentAttempts, "modulesCount": len(modules),
                      "retryOf": retry_of}
            self._update(folder, record)
            pending.append((record, req, key))
            if lock:
                self.workers[folder] = asyncio.create_task(self._worker(folder, lock))
                lock = None  # Worker owns it.
            return dict(record)
        finally:
            if lock:
                lock.close()

    async def _worker(self, folder: Path, lock: QueueLock):
        try:
            pending = self.pending[folder]
            while pending:
                record, req, key = pending.popleft()
                self._update(folder, record, status="running")
                task = asyncio.create_task(self._execute(folder, record, req, key))
                self.current[folder] = (record["id"], task)
                try:
                    if req.dispatchPolicy.queueWallSeconds:
                        await asyncio.wait_for(task, req.dispatchPolicy.queueWallSeconds)
                    else:
                        await task
                except TimeoutError:
                    self._update(folder, record, status="failed", note="Queue wall-time limit reached; cancellation requested and artifacts retained.")
                except asyncio.CancelledError:
                    self._update(folder, record, status="cancelled", note="Stopped; retained artifacts are not delivered.")
                    if asyncio.current_task().cancelling():
                        raise
                except Exception:
                    self._update(folder, record, status="failed", note="Execution failed; inspect retained worktrees.")
                finally:
                    self.current.pop(folder, None)
        finally:
            self.workers.pop(folder, None)
            self.pending.pop(folder, None)
            lock.close()

    async def _execute(self, folder, record, req, key):
        async for frame in run_parallel_dag_stream(
            graph=req.graph, project_path=None, provider=req.provider, model=req.model,
            api_key=key, allow_code=True, project_dir=req.projectDir, expected_base=record["baseCommit"],
            provider_keys={k:v.get_secret_value() for k,v in req.providerKeys.items()},
            dispatch_policy=req.dispatchPolicy, require_human_review=True,
        ):
            event, rest = frame.split("\n", 1)
            if event == "event: workspace":
                data = json.loads(rest[6:])
                self._update(folder, record, workspace=_workspace(data))
        state = record.get("workspace", {}).get("status", "failed")
        if state not in {"awaiting_review", "conflict", "failed", "paused", "cancelled"}:
            state = "failed"
        self._update(folder, record, status=state)

    def cancel(self, project: str, job_id: str) -> dict:
        folder = queue_path(project_path(project), False)
        record = self._record(folder, job_id)
        for entry in list(self.pending.get(folder, ())):
            if entry[0]["id"] == job_id:
                self.pending[folder].remove(entry)
                self._update(folder, record, status="cancelled")
                return record
        active = self.current.get(folder)
        if active and active[0] == job_id and record["status"] == "running":
            self._update(folder, record, status="cancel_requested")
            active[1].cancel()
            return record
        raise ValueError("Only waiting or running jobs owned by this backend may be cancelled.")

    async def decision(self, project: str, job_id: str, approve: bool) -> dict:
        src = project_path(project)
        folder = queue_path(src, False)
        # Do not race an active worker, including another backend process.
        if folder in self.workers:
            raise ValueError("Wait for the project's queue to finish before reviewing delivery.")
        lock = QueueLock(folder)
        try:
            record = self._record(folder, job_id)
            if record["status"] != "awaiting_review":
                raise ValueError("Only a tested, awaiting-review run can be accepted or rejected.")
            if not approve:
                self._update(folder, record, status="rejected", note="Human review rejected delivery.")
                return record
            ws = record["workspace"]
            run_id = ws.get("runId", "")
            if not re.fullmatch(r"mag-[a-f0-9]{32}", run_id):
                raise ValueError("Invalid isolated run identifier.")
            run_dir = _scoped_dir(folder.parent, run_id, False)
            integration = _scoped_dir(run_dir, "integration", False)
            base, final = record["baseCommit"], ws.get("integrationCommit")
            if (not ws.get("finalTestPassed") or not ws.get("patchSha256") or
                await head(src) != base or await status(src) or
                await head(integration) != final or await status(integration)):
                raise ValueError("Source or tested integration changed; no patch released.")
            patch = (await git(integration, "diff", "--binary", base, final, "--"))[1]
            if len(patch)>100_000_000 or hashlib.sha256(patch).hexdigest()!=ws["patchSha256"]:
                raise ValueError("Tested patch fingerprint changed; no patch released.")
            patch_path = run_dir / "result.patch"
            # A crash after patch creation but before metadata publication
            # can be recovered only when that exact verified patch already exists.
            if patch_path.is_symlink():
                raise ValueError("Unsafe delivery patch.")
            if patch_path.exists():
                if not patch_path.is_file() or patch_path.stat().st_size!=len(patch) or patch_path.read_bytes()!=patch:
                    raise ValueError("Existing delivery patch differs; no approval recorded.")
            else:
                with patch_path.open("xb") as f:
                    f.write(patch)
                    f.flush()
                    os.fsync(f.fileno())
            ws.update(status="ready", patch=str(patch_path), sourceUnchanged=True)
            self._update(folder, record, status="ready", reviewedAt=_now())
            return record
        finally:
            lock.close()

    async def shutdown(self):
        tasks = list(self.workers.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


queue = DurableQueue()
