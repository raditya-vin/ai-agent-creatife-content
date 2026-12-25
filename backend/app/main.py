from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.media import router as media_router
from app.api.local_processing import router as local_processing_router
from app.api.providers import router as providers_router
from app.api.workflow import router as workflow_router
from app.api.shared_data import router as shared_data_router
from app.core.config import get_settings, validate_environment
from app.db.database import initialize_database
from app.services.storage import create_storage

settings = get_settings()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    validate_environment(settings)
    initialize_database(settings.database_url)
    _app.state.storage = create_storage(settings)
    yield


app = FastAPI(title="Autonomous AI Content Creator API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Content-Type", "Authorization"],
)
app.include_router(media_router)
app.include_router(local_processing_router)
app.include_router(providers_router)
app.include_router(workflow_router)
app.include_router(shared_data_router)


@app.get("/health")
def health():
    return {
        "status": "ok",
        "database_backend": settings.database_backend,
        "storage_backend": settings.storage_backend,
    }
