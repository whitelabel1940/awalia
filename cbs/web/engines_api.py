"""PC-only engine inventory and cleanup endpoints."""
from fastapi import HTTPException, Request
from pydantic import BaseModel

from cbs.engines import cleanup_engines, engine_inventory
from cbs.web.settings_api import SETTINGS_LOCK


class CleanupInput(BaseModel):
    ids: list[str] | None = None


def install_engines(app, data_dir):
    @app.get('/api/engines')
    def inventory():
        return {**engine_inventory(data_dir, app.state.pipeline.config,
                                   voice_installer=app.state.voice_download.installer,
                                   stt_installer=app.state.stt_installer,
                                   embedding_installer=app.state.embedding_download.installer),
                'trial': app.state.first_run}

    def stop_services():
        app.state.tts.stop()
        app.state.stt_server.stop()

    @app.post('/api/engines/cleanup')
    def cleanup(request: Request, body: CleanupInput | None = None):
        origins = request.headers.getlist('origin')
        if origins and origins != [str(request.base_url).rstrip('/')]:
            raise HTTPException(403, 'この画面から整理できません。')
        if app.state.first_run:
            raise HTTPException(403, 'お試しでは整理しません。')
        with SETTINGS_LOCK:
            result = cleanup_engines(data_dir, app.state.pipeline.config, body.ids if body else None,
                                     stop_services=stop_services)
        return result
