"""
Model API — view and control LLM configuration.
"""

import sys
import os
from uuid import uuid4

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from fastapi import APIRouter, HTTPException, Path
from typing import Annotated
from Mila_observatory.models import (
    DecisionModelParams, MainModelParams, MediaModelParams, ModelParams, ModelResponse,
    SavedModelParams, TestQueryRequest, TestQueryResponse,
)
from Mila_observatory.llm_manager import llm_manager
from Mila_observatory.api.dashboard import add_event
from Mila_observatory.runtime import runtime_config
from core.media_models import AnalyzerSettings, MediaAnalyzer

router = APIRouter(tags=["model"])


@router.get("/api/model", response_model=ModelResponse)
async def get_model_config():
    """Get current LLM model configuration."""
    main_params = llm_manager.get_main_params()
    night_params = llm_manager.get_night_params()
    return ModelResponse(
        main=main_params,
        night=night_params,
        media={
            **runtime_config.get_model_section("media_llm"),
            "analyzers": [row.model_dump() for row in runtime_config.get_media_analyzers()],
        },
        decision=runtime_config.get_model_section("decision_llm"),
        saved_models=runtime_config.get("saved_models"),
    )


async def _update_saved_model(model_id: str, params: SavedModelParams | None, *, create: bool = False):
    connection = params.model_dump(mode="json") if params is not None else None
    try:
        runtime_config.update_saved_model(model_id, connection, create=create)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Модель больше не доступна.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return await get_model_config()


@router.post("/api/model/saved", response_model=ModelResponse, status_code=201)
async def create_saved_model(params: SavedModelParams):
    return await _update_saved_model(uuid4().hex, params, create=True)


@router.put("/api/model/saved/{model_id}", response_model=ModelResponse)
async def update_saved_model(model_id: str, params: SavedModelParams):
    return await _update_saved_model(model_id, params)


@router.delete("/api/model/saved/{model_id}", response_model=ModelResponse)
async def delete_saved_model(model_id: str):
    return await _update_saved_model(model_id, None)


@router.put("/api/model/main", response_model=ModelResponse)
async def update_main_model(params: MainModelParams):
    """Update main LLM configuration (applies immediately)."""
    update_dict = params.model_dump(exclude_none=True)
    if not update_dict:
        raise HTTPException(status_code=400, detail="No parameters to update")

    llm_manager.configure_main(update_dict)

    changed = ", ".join(update_dict.keys())
    add_event("model_change", f"Main LLM updated: {changed}")

    return await get_model_config()


@router.put("/api/model/night", response_model=ModelResponse)
async def update_night_model(params: ModelParams):
    """Update night LLM configuration (applies on next night run, no restart)."""
    update_dict = params.model_dump(exclude_none=True)
    if not update_dict:
        raise HTTPException(status_code=400, detail="No parameters to update")

    llm_manager.configure_night(update_dict)

    changed = ", ".join(update_dict.keys())
    add_event("model_change", f"Night LLM updated: {changed}")

    return await get_model_config()


async def _update_model_section(section: str, params: DecisionModelParams):
    updates = params.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(status_code=400, detail="No parameters to update")
    runtime_config.update(updates, prefix=section)
    add_event("model_change", f"{section} updated: {', '.join(updates)}")
    return await get_model_config()


@router.put("/api/model/media", response_model=ModelResponse)
async def update_media_model(params: MediaModelParams):
    """Update the shared media model and its visual/audio overrides."""
    return await _update_model_section("media_llm", params)


async def _save_analyzer(model_id: str, params: AnalyzerSettings, *, create: bool):
    analyzer = MediaAnalyzer(id=model_id, **params.model_dump())
    try:
        runtime_config.save_media_analyzer(analyzer, create=create)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return await get_model_config()


@router.post("/api/model/media", response_model=ModelResponse)
async def create_media_analyzer(params: AnalyzerSettings):
    return await _save_analyzer(uuid4().hex, params, create=True)


@router.put("/api/model/media/{model_id}", response_model=ModelResponse)
async def update_media_analyzer(model_id: Annotated[str, Path(pattern=r"^[a-zA-Z0-9_-]{1,64}$")],
                                params: AnalyzerSettings):
    return await _save_analyzer(model_id, params, create=False)


@router.put("/api/model/decision", response_model=ModelResponse)
async def update_decision_model(params: DecisionModelParams):
    """Update the OpenRouter Decisions endpoint and model."""
    return await _update_model_section("decision_llm", params)


@router.post("/api/model/test", response_model=TestQueryResponse)
async def test_model(req: TestQueryRequest):
    """Send a test query to the LLM (Model Playground)."""
    params = {}
    if req.temperature is not None:
        params["temperature"] = req.temperature
    if req.max_tokens is not None:
        params["max_tokens"] = req.max_tokens

    result = await llm_manager.test_query(
        prompt=req.prompt,
        client_type=req.client_type,
        params=params if params else None,
    )

    add_event("test_query", f"Test query to {req.client_type} LLM: {result['success']}")
    return TestQueryResponse(**result)
