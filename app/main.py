"""
Main FastAPI application entry point for UrbanFix.
"""

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.database import init_db
from app.routes.auth import router as auth_router
from app.routes.health import router as health_router
from app.routes.issues import router as issues_router

BASE_DIR = Path(__file__).resolve().parent.parent
UPLOADS_DIR = BASE_DIR / "uploads"
FRONTEND_PATH = BASE_DIR.parent / "community-project-" / "frontend.html"


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Run startup and shutdown tasks for the UrbanFix API.
    - Ensures the local uploads/ directory exists.
    - Initializes the SQLite database tables.
    """
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    init_db()
    yield


app = FastAPI(
    title="UrbanFix API",
    description="Backend API for the UrbanFix community civic issue reporting platform.",
    version="0.1.0",
    lifespan=lifespan,
)

# Configure CORS so the local frontend (file:// or localhost dev servers)
# can send requests to this backend during development.
# Note: allow_credentials is False so wildcard "*" works cleanly with file:// (Origin: null).
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register API routers
app.include_router(health_router, prefix="/api")
app.include_router(auth_router, prefix="/api")
app.include_router(issues_router, prefix="/api")

app.mount(
    "/uploads",
    StaticFiles(directory=str(UPLOADS_DIR), check_dir=False),
    name="uploads",
)


@app.get("/", include_in_schema=False)
def frontend() -> FileResponse:
    """Serve the existing single-file UrbanFix frontend from the API origin."""
    return FileResponse(FRONTEND_PATH)
