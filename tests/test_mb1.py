import asyncio
import json
import shutil
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from cbs.llm import LLMError
from cbs.web import create_app


def sse_data(response, event):
    assert response.status_code == 200, response.text
    frame = next((frame for frame in response.text.split("\n\n") if frame.startswith(f"event: {event}\n")), None)
    assert frame is not None, response.text
    return json.loads(frame.split("\ndata: ", 1)[1])


def test_disconnected_send_and_concurrent_duplicate_share_a_saved_turn(pipeline, monkeypatch):
    app = create_app(pipeline)
    sid = pipeline.store.create_session("fixture")["id"]
    stream = f"/api/sessions/{sid}/messages/stream"
    status = f"/api/sessions/{sid}/requests/send-1"
    original = pipeline.run
    started, release = Event(), Event()
    calls = []

    def paused_run(*args, **kwargs):
        calls.append(args)
        started.set()
        assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(pipeline, "run", paused_run)

    async def exercise():
        duplicate_open = asyncio.Event()

        async def observe_duplicate(scope, receive, send):
            async def observe(message):
                if message["type"] == "http.response.start" and (b"x-duplicate", b"yes") in scope["headers"]:
                    duplicate_open.set()
                await send(message)
            await app(scope, receive, observe)

        transport = httpx.ASGITransport(app=observe_duplicate)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            data = {"content": "こんにちは", "request_id": "send-1"}
            first = asyncio.create_task(client.post(stream, json=data))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                running = await client.get(status)
                assert running.json() == {"status": "running"}
                assert running.headers["cache-control"] == "no-store"

                dropped_duplicate = asyncio.create_task(client.post(stream, json=data, headers={"X-Duplicate": "yes"}))
                await asyncio.wait_for(duplicate_open.wait(), 5)
                for disconnected in (first, dropped_duplicate):
                    disconnected.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await disconnected
                assert (await client.get(status)).json() == {"status": "running"}

                duplicate_open.clear()
                duplicate = asyncio.create_task(client.post(stream, json={**data, "content": "重複"},
                                                            headers={"X-Duplicate": "yes"}))
                await asyncio.wait_for(duplicate_open.wait(), 5)
                assert not duplicate.done()
                assert len(calls) == 1
            finally:
                release.set()

            reply = sse_data(await asyncio.wait_for(duplicate, 10), "reply")
            assert (await client.get(status)).json() == {"status": "completed", "turn_id": reply["turn_id"]}
            assert sse_data(await client.post(stream, json=data), "reply")["turn_id"] == reply["turn_id"]
            turns = (await client.get(f"/api/sessions/{sid}/turns")).json()
            assert [(t["id"], t["user_text"], t["assistant_text"]) for t in turns] == [
                (reply["turn_id"], data["content"], reply["assistant_text"]),
            ]
            assert len(calls) == 1
            await asyncio.gather(*app.state.bootstrap_tasks)

    asyncio.run(exercise())


def test_request_errors_and_ownership(pipeline, monkeypatch):
    other = pipeline.characters_root / "other"
    shutil.copytree(pipeline.characters_root / "fixture", other)
    model = other / "model.yaml"
    model.write_bytes(model.read_bytes().replace(b"character_id: fixture", b"character_id: other", 1))

    sid = pipeline.store.create_session("fixture")["id"]
    sibling = pipeline.store.create_session("fixture")["id"]
    foreign = pipeline.store.create_session("other")["id"]
    stream = f"/api/sessions/{sid}/messages/stream"
    status = f"/api/sessions/{sid}/requests"
    calls = []

    def fail(*args, **kwargs):
        calls.append(args)
        raise LLMError("内部の例外メッセージ", kind="auth")

    monkeypatch.setattr(pipeline, "run", fail)
    with TestClient(create_app(pipeline)) as client:
        assert client.get(f"{status}/missing").json() == {"status": "unknown"}
        assert client.post(stream, json={"content": "test", "request_id": "a" * 65}).status_code == 422
        data = {"content": "こんにちは", "request_id": "failed-send"}
        notice = sse_data(client.post(stream, json=data), "error")
        assert notice["kind"] == "auth"
        assert "内部の例外メッセージ" not in json.dumps(notice, ensure_ascii=False)
        assert client.get(f"{status}/failed-send").json() == {"status": "failed", "error": notice}
        assert sse_data(client.post(stream, json=data), "error") == notice
        assert len(calls) == 1
        assert client.get(f"/api/sessions/{sibling}/requests/failed-send").status_code == 404
        assert client.get(f"{status}/failed-send", params={"character_id": "other"}).status_code == 404
        assert client.get(f"/api/sessions/{foreign}/requests/failed-send",
                          params={"character_id": "other"}).status_code == 404
        assert client.get("/api/sessions/missing/requests/failed-send").status_code == 404


def test_legacy_send_without_request_id_runs_each_time(pipeline):
    pipeline.client.text_responses[:] = ["こんにちは。", "お話を聞かせてください。"]
    pipeline.client.json_responses[:] = [{}, {"problems": []}] * 2
    sid = pipeline.store.create_session("fixture")["id"]
    stream = f"/api/sessions/{sid}/messages/stream"
    app = create_app(pipeline)
    with TestClient(app) as client:
        first, second = [sse_data(client.post(stream, json={"content": "こんにちは"}), "reply") for _ in range(2)]
        assert first["turn_id"] != second["turn_id"]
        assert app.state.stream_requests == {}


def test_old_terminal_requests_are_pruned(pipeline, monkeypatch):
    sid = pipeline.store.create_session("fixture")["id"]
    stream = f"/api/sessions/{sid}/messages/stream"
    status = f"/api/sessions/{sid}/requests"
    turn_id = pipeline.store.add_turn(sid, "こんにちは", "こんにちは。", {})
    monkeypatch.setattr(pipeline, "run", lambda *args, **kwargs: {"turn_id": turn_id})
    app = create_app(pipeline)
    with TestClient(app) as client:
        for i in range(201):
            assert client.post(stream, json={"content": "こんにちは", "request_id": f"send-{i}"}).status_code == 200
        assert len(app.state.stream_requests) == 200
        assert client.get(f"{status}/send-0").json() == {"status": "unknown"}
        assert client.get(f"{status}/send-1").json()["turn_id"] == turn_id
        assert client.get(f"{status}/send-200").json()["turn_id"] == turn_id
