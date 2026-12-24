"""Durable jobs through actual API with real Git+pytest and subprocess fixtures."""
import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app
from app.services.run_queue import DurableQueue, QueueLock, queue_path
from test_parallel_executor import work, graph, git, commit


def submit(client, work, g, retry=None):
    url="/agents/queue"+("?retryOf="+retry if retry else "")
    return client.post(url,json={"graph":g,"projectDir":str(work),"allowCode":True,
        "provider":"deepseek","providerKeys":{"deepseek":"fixture-parallel-key"},
        "dispatchPolicy":{"engines":["deepseek-harness"],"maxAgentAttempts":9,"parallelWorkers":2}})


def jobs(client,work):
    response=client.get("/agents/queue",params={"projectDir":str(work)})
    assert response.status_code==200,response.text
    return response.json()["jobs"]


def wait_job(client,work,id,states):
    for _ in range(250):
        row=next(j for j in jobs(client,work) if j["id"]==id)
        if row["status"] in states:
            return row
        time.sleep(.08)
    raise AssertionError(row)


def decision(client,work,id,approve=True,confirmed=True):
    return client.post(f"/agents/queue/{id}/decision",params={
        "projectDir":str(work),"approve":str(approve).lower(),"confirmed":str(confirmed).lower()})


def test_queue_human_gate_and_reopen(work):
    base=git(work,"rev-parse","HEAD")
    g=graph(work)
    with TestClient(app) as client:
        resp=submit(client,work,g);assert resp.status_code==200,resp.text
        id=resp.json()["id"]
        ready=wait_job(client,work,id,{"awaiting_review","failed"})
        assert ready["status"]=="awaiting_review",ready
        ws=ready["workspace"];patch=Path(ws["runDir"])/"result.patch"
        assert ws["finalTestPassed"] and not patch.exists()
        assert decision(client,work,id,confirmed=False).status_code==400
        assert not patch.exists()
        # Simulate previous successful file creation immediately before crash.
        import subprocess
        patch.write_bytes(subprocess.check_output(["git","diff","--binary",base,ws["integrationCommit"],"--"],cwd=ws["integrationDir"]))
        response=decision(client,work,id)
        assert response.status_code==200,response.text
        assert response.json()["status"]=="ready" and patch.is_file()
    # History survives independent manager creation / backend reopening.
    rows=DurableQueue().list(str(work))
    assert rows[0]["status"]=="ready" and rows[0]["workspace"]["patch"]==str(patch)
    assert git(work,"rev-parse","HEAD")==base and git(work,"status","--porcelain")==""
    persisted=(queue_path(work)/(id+".json")).read_text()
    assert "fixture-parallel-key" not in persisted
    assert "Fix independently tested modules" not in persisted
    assert "agentAttempts" in persisted


def test_serial_queue_cancel_and_replay(work):
    g=graph(work)
    with TestClient(app) as client:
        first=submit(client,work,g).json()
        second=submit(client,work,g).json()
        assert second["status"]=="queued"
        r=client.post(f"/agents/queue/{second['id']}/cancel",params={"projectDir":str(work)})
        assert r.status_code==200 and r.json()["status"]=="cancelled"
        assert wait_job(client,work,first["id"],{"awaiting_review","failed"})["status"]=="awaiting_review"
        assert decision(client,work,first["id"],approve=False).json()["status"]=="rejected"
        replay=submit(client,work,g,retry=second["id"])
        assert replay.status_code==200,replay.text
        replayed=wait_job(client,work,replay.json()["id"],{"awaiting_review","failed"})
        assert replayed["status"]=="awaiting_review" and replayed["retryOf"]==second["id"]
        assert replayed["workspace"]["integrationDir"]!=jobs(client,work)[-1]["workspace"]["integrationDir"]
        assert decision(client,work,replayed["id"],approve=False).status_code==200
        g["nodes"][0]["purpose"]="Different plan"
        assert submit(client,work,g,retry=second["id"]).status_code==400
    (work/"new.txt").write_text("changed")
    commit(work)
    with TestClient(app) as client:
        assert submit(client,work,graph(work),retry=second["id"]).status_code==400


def test_stale_lock_and_malformed_records(work):
    folder=queue_path(work)
    id="0"*32
    (folder/(id+".json")).write_text(json.dumps({"id":id,"status":"running","createdAt":1}))
    (folder/("1"*32+".json")).write_text("{}")
    lock=QueueLock(folder)
    try:
        assert DurableQueue().list(str(work))[0]["status"]=="running"
    finally:lock.close()
    assert DurableQueue().list(str(work))[0]["status"]=="interrupted"


def test_approval_rejects_changed_source_or_patch(work):
    g=graph(work)
    with TestClient(app) as client:
        id=submit(client,work,g).json()["id"]
        result=wait_job(client,work,id,{"awaiting_review","failed"})
        assert result["status"]=="awaiting_review"
        patch=Path(result["workspace"]["runDir"])/"result.patch"
        patch.write_text("evil")
        assert decision(client,work,id).status_code==400
        assert patch.read_text()=="evil"
        patch.unlink()
        (work/"a.py").write_text("dirty")
        assert decision(client,work,id).status_code==400
        assert not patch.exists()
