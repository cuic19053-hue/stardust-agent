"""Exercise image intent recovery with real local Spring, PostgREST, PostgreSQL and engine HTTP.

Reuse the direct workbench fixture. Network access by the Python engine is loopback-only.
The image provider response and usage lookup are synthetic; billing uses the disposable ledger.
"""
import base64
import hashlib
import io
import json
import socket
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "server"), str(ROOT)]
from scripts.cloud_tracks_fixture import JAVA_SUBMIT, OWNER, UID, VISITOR, expect, http, local
from scripts.test_direct_workbench import check_response, denied, engine

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a6n8AAAAASUVORK5CYII=")


def main():
    with ExitStack() as ctx:
        sock = ctx.enter_context(socket.socket())
        sock.bind(("127.0.0.1", 0))
        stack = ctx.enter_context(local(engine_port=sock.getsockname()[1]))
        def client(token):
            return ctx.enter_context(httpx.Client(base_url=f"http://127.0.0.1:{stack.port}", trust_env=False,
                                     headers={"Authorization": "Bearer " + token}, timeout=90))
        owner, other = client(OWNER), client(VISITOR)
        with engine(stack, sock) as (calls, violations):
            pid = check_response(owner.post("/api/projects", json={}))["id"]
            project = "/api/projects/" + pid
            generate = project + "/images/generate"
            body = {"prompt": "绘制项目实验流程配图", "idempotency_key": "same-click", "llm_config": {"provider": "preset"}}
            initial = check_response(owner.get(project))
            body["expected_revision"] = initial["material_revision"]
            stack.sql(f"select workbench_grant_payment_credits('{UID}','synthetic-image-credit',12000000)")
            entered, release = threading.Event(), threading.Event()
            sent = []
            def provider(request, *, timeout):
                assert request.full_url == "https://model.invalid/v1/images/generations"
                assert json.loads(request.data)["model"] == "gpt-image-2"
                sent.append(request.get_header("User-agent"))
                entered.set()
                assert release.wait(60)
                if "传输中断" in json.loads(request.data)["prompt"]:
                    raise TimeoutError("Synthetic response loss after admission")
                return io.BytesIO(json.dumps({"data": [{"b64_json": base64.b64encode(PNG).decode()}]}).encode())

            def usage(self, request_id, key_id, model):
                assert key_id == 17 and model == "gpt-image-2"
                return 10, "local_" + request_id

            with patch("proposal.workbench_images.wopally_urlopen", side_effect=provider), \
                    patch("proposal.wopally_usage.WopallyUsage.find", autospec=True, side_effect=usage), \
                    ThreadPoolExecutor(2) as pool:
                denied(other.post(generate, json=body))
                first = pool.submit(owner.post, generate, json=body)
                try:
                    if not entered.wait(45):
                        raise AssertionError(("provider did not run", first.result().text))
                    active = owner.post(generate, json=body)
                    assert active.status_code == 409 and "处理中" in active.json()["detail"]
                    check_response(owner.patch(project, json={"title": "并发修改后的项目"}))
                finally:
                    release.set()
                conflict = first.result()
                assert conflict.status_code == 409, (conflict.status_code, conflict.text)
                assert stack.sql("select status from material_private.project_image_intents") == "ready"
                assert list(stack.objects.values()) == [PNG]
                assert check_response(owner.get(project))["diagrams"] == []

                # A second race can occur after Java reads the project but before the SQL
                # apply transaction gets its lock. A stale CAS must leave the ready file reusable.
                stale_apply = {"p_project": pid, "p_secret": JAVA_SUBMIT, "p_key": body["idempotency_key"],
                               "p_hash": hashlib.sha256(body["prompt"].encode()).hexdigest(), "p_action": "apply",
                               "p_args": {"revision": initial["material_revision"], "fields": {"diagrams": []}}}
                assert expect(http(stack.restport, "/rpc/direct_project_image", stale_apply,
                                   {"Authorization": "Bearer " + OWNER}))["status"] == "conflict"

                def replay():
                    return check_response(owner.post(generate, json=body))["diagram"]
                both = [pool.submit(replay) for _ in range(2)]
                one, two = [f.result() for f in both]
                assert one == two == replay()
                assert owner.get(one["preview_url"]).raise_for_status().content == PNG
                denied(other.get(one["preview_url"]))
                assert len(check_response(owner.get(project))["diagrams"]) == 1
                assert len(sent) == calls.count("project-image") == 1
                assert stack.sql("select count(*) from workbench_usage_events where model='gpt-image-2' and status='settled'") == "1"
                assert stack.sql("select total_spent_micro_cny from workbench_credit_wallets where user_id='%s'" % UID) == "10"
                assert owner.post(generate, json={**body, "prompt": "另一份不同的图"}).status_code == 409
                print("PASS concurrent claim, CAS conflict retains PNG, concurrent stale-revision replay, one invocation and one synthetic settlement")

                fresh = {**body, "idempotency_key": "explicit-new"}
                del fresh["expected_revision"]
                new = check_response(owner.post(generate, json=fresh))["diagram"]
                assert new["id"] != one["id"] and len(sent) == 2
                check_response(owner.delete(project + "/diagrams/" + new["id"]))
                assert owner.post(generate, json=fresh).status_code == 410
                assert len(sent) == 2
                lost = {**fresh, "prompt": "模拟上游传输中断后的图片", "idempotency_key": "lost-ack"}
                for _ in range(2):
                    result = owner.post(generate, json=lost)
                    assert result.status_code == 503 and all(s in result.json()["detail"] for s in ("待核对", pid, "lost-ack"))
                assert stack.sql("select status from material_private.project_image_intents where request_key='lost-ack'") == "uncertain"
                # Simulate a dead JVM that could not acknowledge whether invocation happened.
                stack.sql("update material_private.project_image_intents set status='claimed', claimed_at=now()-interval '6 minutes' "
                          "where request_key='lost-ack'")
                expired = owner.post(generate, json=lost)
                assert expired.status_code == 503 and "支持人员" in expired.json()["detail"]
                assert len(sent) == calls.count("project-image") == 3
                print("PASS explicit new intent, deleted result stays deleted, unknown provider outcome and expired claim never reinvoke")
                # Reopen a receipt at the precise crash boundary after the DB received
                # the generated bytes but before Java uploaded anything to Storage.
                staged = {**fresh, "prompt": "恢复上传之前持久化的文件", "idempotency_key": "before-upload"}
                params = {"p_project": pid, "p_key": staged["idempotency_key"],
                          "p_hash": hashlib.sha256(staged["prompt"].encode()).hexdigest(),
                          "p_action": "claim", "p_args": {}}
                rpc = "/rpc/direct_project_image"
                headers = {"Authorization": "Bearer " + OWNER}
                assert http(stack.restport, rpc, {**params, "p_secret": "invalid"}, headers)[0] == 403
                params["p_secret"] = JAVA_SUBMIT
                assert expect(http(stack.restport, rpc, params, {"Authorization": "Bearer " + VISITOR}))["status"] == "missing"
                assert expect(http(stack.restport, rpc, params, headers))["status"] == "invoke"
                params.update(p_action="stage", p_args={"content_base64": base64.b64encode(PNG).decode(), "mime": "image/png"})
                assert expect(http(stack.restport, rpc, params, headers))["status"] == "staged"
                resumed = check_response(owner.post(generate, json=staged))["diagram"]
                assert owner.get(resumed["preview_url"]).raise_for_status().content == PNG
                assert stack.sql("select status,content_base64 is null from material_private.project_image_intents "
                                 "where request_key='before-upload'") == "applied|t"
                assert len(sent) == calls.count("project-image") == 3
                print("PASS durable staged bytes resume without inference, capability and owner checked, temporary bytes released")
                assert not violations
        # The actual engine listener is stopped. Java still persists editable nodes with normal ownership and CAS.
        edit = {"title": "手工流程", "nodes": ["采集", "校验"], "diagram_id": "manual"}
        saved = check_response(owner.post(project + "/diagrams", json=edit))
        assert saved["warning"] and saved["diagram"]["nodes"] == edit["nodes"] and saved["diagram"]["preview"] == ""
        detail = check_response(owner.get(project))
        assert detail["diagrams"][-1] == saved["diagram"] and detail["title"] == "并发修改后的项目"
        assert owner.post(project + "/diagrams", json={**edit, "expected_revision": 0}).status_code == 409
        denied(other.post(project + "/diagrams", json=edit))
        print("PASS editable diagram persists and refreshes while Python is offline")


if __name__ == "__main__":
    main()
