"""Bridge the synchronous turn pipeline to an SSE response."""
import asyncio
import json
from concurrent.futures import Future
from threading import Lock

from fastapi import Depends, HTTPException, Response
from fastapi.responses import StreamingResponse

from cbs.llm import LLMError
from cbs.llm.errors import failure_notice
from cbs.llm.failures import FailureState
from cbs.photos import public_photos


def sse(event, data):
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def saved_reply(store, session_id, turn_id):
    with store.connect() as db:
        turn = db.execute(
            "SELECT assistant_text, assistant_at, expression FROM turns WHERE session_id=? AND id=?",
            (session_id, turn_id),
        ).fetchone()
    if turn is None:
        return None
    return {**dict(turn), "session_id": session_id, "turn_id": turn_id, "photos": public_photos(store, turn_id)}


def install_stream(app, selected, message_input):
    requests = app.state.stream_requests = {}
    lock = Lock()

    def request_key(pipeline, session_id, request_id):
        character_id = pipeline.config.character.id
        try:
            if pipeline.store.get_session(session_id)["character_id"] != character_id:
                raise KeyError(session_id)
        except KeyError:
            raise HTTPException(404, "セッションがありません。") from None
        return character_id, session_id, request_id

    def finish(key, entry, status, **data):
        with lock:
            entry.set_result({"status": status, **data})
            # Keep the most recent terminal requests in completion order.
            requests[key] = requests.pop(key)
            finished = [key for key, request in requests.items() if request.done()]
            for expired in finished[:-200]:
                del requests[expired]

    @app.get("/api/sessions/{session_id}/requests/{request_id}")
    def request_status(session_id: str, request_id: str, response: Response, pipeline=Depends(selected)):
        key = request_key(pipeline, session_id, request_id)
        response.headers["Cache-Control"] = "no-store"
        with lock:
            entry = requests.get(key)
            if entry is not None:
                return entry.result() if entry.done() else {"status": "running"}
            if any(other[2] == request_id for other in requests):
                raise HTTPException(404, "送信がありません。")
        return {"status": "unknown"}

    def stream_response(events):
        return StreamingResponse(events, media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/sessions/{session_id}/messages/stream")
    async def stream(session_id: str, body: message_input, pipeline=Depends(selected)):
        key = request_key(pipeline, session_id, body.request_id)
        entry = duplicate = None
        if body.request_id is not None:
            with lock:
                duplicate = requests.get(key)
                if duplicate is None:
                    entry = requests[key] = Future()

        if duplicate is not None:
            async def replay():
                # Cancelling one duplicate's stream must leave the shared result intact.
                outcome = await asyncio.shield(asyncio.wrap_future(duplicate))
                if outcome["status"] == "failed":
                    yield sse("error", outcome["error"])
                    return
                reply = await asyncio.to_thread(saved_reply, pipeline.store, session_id, outcome["turn_id"])
                if reply is None:
                    yield sse("error", {"message": "保存された返事が見つかりませんでした。"})
                else:
                    yield sse("reply", reply)
            return stream_response(replay())

        loop = asyncio.get_running_loop()
        queue = asyncio.Queue()

        def run():
            turn_id = None

            def emit(event, data):
                nonlocal turn_id
                if event == "reply":
                    turn_id = data["turn_id"]
                loop.call_soon_threadsafe(queue.put_nowait, (event, data))

            try:
                result = pipeline.run(session_id, body.content, event_sink=emit, photos=body.photos)
                turn_id = result["turn_id"]
                if entry is not None:
                    finish(key, entry, "completed", turn_id=turn_id)
                pipeline.wait_for_expression(turn_id)
                pipeline.wait_for_notice(turn_id)
                notice = pipeline.store.costs.notice(consume=True)
                if notice:
                    emit("cost_notice", notice)
            except Exception as error:
                safe = error if isinstance(error, LLMError) else LLMError("返答に失敗しました。")
                notice = failure_notice(safe, pipeline.character.model.display_name, config=pipeline.config)
                if entry is not None and not entry.done():
                    if turn_id is None:
                        finish(key, entry, "failed", error=notice)
                    else:
                        # The reply event follows the database commit.
                        finish(key, entry, "completed", turn_id=turn_id)
                from cbs.telemetry import record_error
                record_error(pipeline.store, "reply", error)
                emit("error", notice)
            finally:
                try:
                    emit("llm_failures", {"notices": FailureState(pipeline.store).notices(pipeline.character.model.display_name, pipeline.config)})
                finally:
                    emit(None, None)

        # Start before handing off to the response so an early disconnect cannot strand a reservation.
        task = asyncio.create_task(asyncio.to_thread(run))
        app.state.bootstrap_tasks.add(task)
        task.add_done_callback(app.state.bootstrap_tasks.discard)

        async def events():
            while True:
                event, data = await queue.get()
                if event is None:
                    break
                yield sse(event, data)

        return stream_response(events())
