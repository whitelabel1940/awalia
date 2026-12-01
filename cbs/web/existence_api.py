"""Partner-scoped existence settings and preview."""
from fastapi import Depends, HTTPException
from pydantic import ValidationError

from cbs.existence import (
    ExistenceConflict, ExistenceEdit, ExistenceInputError, ExistenceTarget, ExistenceVersion,
    current_existence, preview_existence_update, save_existence,
)
from cbs.llm import LLMError


def install_existence(app, selected):
    @app.get('/api/partner/existence')
    def get_existence(pipeline=Depends(selected)):
        return current_existence(pipeline)

    @app.post('/api/partner/existence/preview')
    def preview(body: ExistenceTarget, pipeline=Depends(selected)):
        try:
            return preview_existence_update(pipeline, body)
        except LLMError:
            raise HTTPException(502, '変更案をつくれませんでした。もう一度お試しください。') from None
        except ValidationError:
            raise HTTPException(422, '存在の種類・接点・答え方を確認してください。') from None

    def change(pipeline, body, *, undo=False):
        try:
            return save_existence(pipeline, body, undo=undo)
        except ExistenceConflict as error:
            raise HTTPException(409, str(error)) from None
        except (ExistenceInputError, ValidationError):
            raise HTTPException(422, '変更する設定や記録を確認してください。') from None

    @app.put('/api/partner/existence')
    def apply(body: ExistenceEdit, pipeline=Depends(selected)):
        return change(pipeline, body)

    @app.post('/api/partner/existence/undo')
    def undo(body: ExistenceVersion, pipeline=Depends(selected)):
        return change(pipeline, body, undo=True)
