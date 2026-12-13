import asyncio
import logging
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.core.config import get_settings
from app.db.database import get_db
from app.services.content_analysis import (
    AnalysisNotConfigured,
    AnalysisProviderError,
)
from app.services.content_workflow import (
    WorkflowMediaNotFound,
    run_content_workflow,
    workflow_capabilities,
)
from app.services.storage import StorageError, StorageNotFound
from app.services.workflow_models import WorkflowRequest, WorkflowRunResponse


router = APIRouter(prefix="/api/workflow", tags=["content workflow"])
logger = logging.getLogger(__name__)


@router.get("/capabilities")
def get_workflow_capabilities():
    return workflow_capabilities(get_settings())


@router.post("/run", response_model=WorkflowRunResponse)
async def run_workflow(
    payload: WorkflowRequest,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),
):
    try:
        return await asyncio.to_thread(
            run_content_workflow,
            payload,
            db,
            request.app.state.storage,
            get_settings(),
        )
    except AnalysisNotConfigured as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except WorkflowMediaNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except StorageNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except StorageError as exc:
        logger.exception("Could not read or save workflow media")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Media storage failed during the workflow",
        ) from exc
    except AnalysisProviderError as exc:
        logger.exception("Gemini failed during content workflow")
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    except sqlite3.Error as exc:
        logger.exception("Could not persist workflow outputs")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Workflow output metadata could not be saved",
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
