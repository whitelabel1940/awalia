"""Partner notebook edits share the Steward write queue."""
from fastapi import Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from cbs.aspects import ASPECT_LIMITS, CONTENT_LIMIT, AspectDraftItem, AspectKind, draft_aspects
from cbs.llm import LLMError
from cbs.steward import submit


class AspectEdit(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    content: str = Field(min_length=1, max_length=CONTENT_LIMIT)


class AspectAdd(AspectEdit):
    kind: AspectKind


class DraftSelection(AspectDraftItem):
    kind: AspectKind


class DraftApply(BaseModel):
    model_config = ConfigDict(extra='forbid')
    items: list[DraftSelection] = Field(min_length=1, max_length=sum(ASPECT_LIMITS.values()))


def install_aspects(app, selected):
    route = '/api/note/aspects'

    def change(pipeline, method, *args):
        try:
            result = submit(pipeline.store, method, pipeline.config.character.id, *args).result()
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        if result is False:
            raise HTTPException(404, 'ノートの項目が見つかりません。')
        return {'saved': True}

    @app.post(route)
    def add(body: AspectAdd, pipeline=Depends(selected)):
        return change(pipeline, pipeline.store.add_aspect, body.kind, body.content)

    @app.put(route + '/{aspect_id}')
    def edit(aspect_id: int, body: AspectEdit, pipeline=Depends(selected)):
        return change(pipeline, pipeline.store.edit_aspect, aspect_id, body.content)

    @app.delete(route + '/{aspect_id}')
    def delete(aspect_id: int, pipeline=Depends(selected)):
        return change(pipeline, pipeline.store.delete_aspect, aspect_id)

    @app.post(route + '/draft')
    def draft(pipeline=Depends(selected)):
        try:
            return draft_aspects(pipeline)
        except (LLMError, ValidationError):
            raise HTTPException(502, '下書きをつくれませんでした。もう一度お試しください。') from None

    @app.post(route + '/draft/apply')
    def apply(body: DraftApply, pipeline=Depends(selected)):
        return change(pipeline, pipeline.store.apply_draft_aspects, [item.model_dump() for item in body.items])
