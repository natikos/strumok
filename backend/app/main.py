import logging
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api import (
    admin_router,
    auth_router,
    bank_router,
    billing_router,
    cron_router,
    inbox_trigger_router,
    electricity_rates_router,
    meter_readings_router,
    push_router,
)
from app.api.app_config.routes import router as app_config_router
from app.api.billing.routes import me_router as me_billing_router
from app.core.config import settings
from app.core.body_limit import UploadSizeMiddleware
from app.core.csrf import CsrfMiddleware
from app.db.engine import init_db, is_db_reachable

logger = logging.getLogger(__name__)

DIST_DIR = Path(__file__).resolve().parent.parent / "dist"


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(title=settings.app_name, lifespan=lifespan)
app.add_middleware(CsrfMiddleware)
app.add_middleware(UploadSizeMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "X-Requested-With"],
)
app.include_router(auth_router)
app.include_router(meter_readings_router)
app.include_router(billing_router)
app.include_router(me_billing_router)
app.include_router(admin_router)
app.include_router(bank_router)
app.include_router(electricity_rates_router)
app.include_router(push_router)
app.include_router(app_config_router)
# Under e2e the jobs would read the shifted clock and fire mid-test.
if settings.environment != "e2e":
    app.include_router(cron_router)
    app.include_router(inbox_trigger_router)

if settings.environment == "e2e":
    from app.api.e2e.routes import router as e2e_router

    app.include_router(e2e_router)


@app.exception_handler(Exception)
async def unhandled_exception_handler(_: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled exception")
    return JSONResponse(status_code=500, content={"detail": "internalServerError"})


@app.api_route("/health", methods=["GET", "HEAD"], include_in_schema=False)
def health() -> JSONResponse:
    if not is_db_reachable():
        return JSONResponse(
            status_code=503, content={"status": "degraded", "db": "unreachable"}
        )
    return JSONResponse(content={"status": "ok"})


# dist/ is created by the frontend build (bun run build) and won't exist during development
if DIST_DIR.is_dir():
    app.mount("/assets", StaticFiles(directory=DIST_DIR / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def serve_spa(path: str):
        file = DIST_DIR / path
        if file.is_file():
            return FileResponse(file)
        return FileResponse(DIST_DIR / "index.html")


if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        port=settings.app_port,
        reload=settings.environment == "development",
    )
