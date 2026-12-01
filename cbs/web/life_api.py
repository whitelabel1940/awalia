"""Notebook corrections run on the same queue as daily generation."""
from fastapi import Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field


class LifeDetailEdit(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    content: str = Field(min_length=1, max_length=1000)


def install_life(app, selected):
    def change(pipeline, fact_id, content=None):
        from cbs.steward import submit
        changed = submit(pipeline.store, pipeline.store.change_life_detail,
                         pipeline.config.character.id, fact_id, content).result()
        if not changed:
            raise HTTPException(404, '暮らしのことが見つかりません。')
        return {'saved': True}

    @app.put('/api/note/life-details/{fact_id}')
    def edit(fact_id: int, body: LifeDetailEdit, pipeline=Depends(selected)):
        return change(pipeline, fact_id, body.content)

    @app.delete('/api/note/life-details/{fact_id}')
    def delete(fact_id: int, pipeline=Depends(selected)):
        return change(pipeline, fact_id)
