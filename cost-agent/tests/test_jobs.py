"""세션 시작 백그라운드 작업: 바로 202, 진행률(파일·쪽), 끝나면 세션, 실패는 같은 오류 코드로."""

import threading
import time

from fastapi.testclient import TestClient

from app.jobs import JobFailed, JobRunner
from tests.test_agent import fake_backend


def _client(tmp_path, ocr="off"):
    from app.config import Settings
    from app.main import create_app
    settings = Settings(openai_api_key=None, openai_model="x", openai_base_url=None, llm_mask=True, mapper="rules",
                        spring_url="http://be", template_dir=str(tmp_path), max_upload_bytes=5 * 1024 * 1024,
                        agent_engine="workflow", ocr_engine=ocr)
    return TestClient(create_app(settings, backend=fake_backend()[0]))


def _wait(client, job_id, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        body = client.get(f"/v1/agent/jobs/{job_id}").json()
        if body["status"] in ("done", "error"):
            return body
        time.sleep(0.05)
    raise AssertionError("작업이 끝나지 않음")


def test_job_returns_202_then_session(tmp_path):
    from tests.conftest import DEPTS
    client = _client(tmp_path)
    files = [("files", (p.name, p.read_bytes(), "application/pdf")) for p in sorted(DEPTS.glob("*.pdf"))]
    r = client.post("/v1/agent/jobs", files=files, data={"terms": "3,5"})
    assert r.status_code == 202, r.text
    first = r.json()
    assert first["total"] == 8 and first["status"] in ("queued", "reading", "analyzing", "done")
    body = _wait(client, first["jobId"])
    assert body["status"] == "done" and body["done"] == 8
    s = body["session"]
    assert len(s["docs"]) == 8 and s["sheet"]["cells"]["acquisition"]["value"] == 1_009_000_000
    assert client.get(f"/v1/agent/sessions/{s['id']}").status_code == 200  # 이후 흐름은 기존 세션 API 그대로


def test_job_reports_same_error_codes(tmp_path):
    client = _client(tmp_path)
    r = client.post("/v1/agent/jobs", files=[("files", ("broken.pdf", b"%PDF-1.4 not really", "application/pdf"))])
    assert r.status_code == 202
    body = _wait(client, r.json()["jobId"])
    assert body["status"] == "error" and body["error"]["code"] in ("UNSUPPORTED_FILE", "FILE_UNREADABLE")
    assert "broken.pdf" in body["error"]["message"]


def test_job_checks_size_before_queueing(tmp_path):
    client = _client(tmp_path)
    r = client.post("/v1/agent/jobs", files=[("files", ("big.pdf", b"0" * (5 * 1024 * 1024 + 1), "application/pdf"))])
    assert r.status_code == 413 and r.json()["code"] == "FILE_TOO_LARGE"   # 큰 파일은 작업을 만들지 않고 바로 거절
    assert client.post("/v1/agent/jobs").json()["code"] == "FILE_REQUIRED"


def test_unknown_job_is_404(tmp_path):
    r = _client(tmp_path).get("/v1/agent/jobs/nope")
    assert r.status_code == 404 and r.json()["code"] == "JOB_NOT_FOUND"


def test_runner_runs_one_at_a_time_and_shows_queue():
    runner, gate, seen = JobRunner(workers=1), threading.Event(), []

    def slow(job):
        job.current, job.page, job.pages = "a.pdf", 2, 3
        gate.wait(5)
        seen.append(job.id)
        return {"id": "s1"}

    a = runner.submit(1, slow)
    b = runner.submit(1, lambda job: {"id": "s2"})
    time.sleep(0.1)
    va, vb = runner.get(a.id), runner.get(b.id)
    assert va["status"] == "reading" and (va["current"], va["page"], va["pages"]) == ("a.pdf", 2, 3)
    assert vb["status"] == "queued" and vb["ahead"] == 0  # 앞에서 '기다리는' 작업은 없고, 실행 중인 작업 뒤에 있다
    gate.set()
    for _ in range(100):
        if runner.get(b.id)["status"] == "done":
            break
        time.sleep(0.02)
    assert runner.get(a.id)["session"] == {"id": "s1"} and runner.get(b.id)["session"] == {"id": "s2"}


def test_runner_maps_failures():
    runner = JobRunner(workers=1)

    def bad(job):
        raise JobFailed("FILE_UNREADABLE", "'x.pdf' 파일을 읽지 못했어요.")

    def boom(job):
        raise RuntimeError("secret internal detail")

    j1, j2 = runner.submit(1, bad), runner.submit(1, boom)
    for _ in range(100):
        if runner.get(j2.id)["status"] == "error":
            break
        time.sleep(0.02)
    assert runner.get(j1.id)["error"] == {"code": "FILE_UNREADABLE", "message": "'x.pdf' 파일을 읽지 못했어요."}
    e2 = runner.get(j2.id)["error"]
    assert e2["code"] == "INTERNAL_ERROR" and "secret" not in e2["message"]


def test_extract_reports_page_progress(pdf_samples):
    from app.parsing import extract
    seen = []
    p = pdf_samples["bill_r1_kr_metered_krw.xlsx"]["text"]
    extract(p.name, p.read_bytes(), progress=lambda page, pages: seen.append((page, pages)))
    assert seen and seen[0][0] == 1 and all(pg == seen[0][1] for _, pg in seen) and seen[-1][0] == seen[-1][1]
