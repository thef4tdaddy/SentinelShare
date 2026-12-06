import os
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request

from backend.routers import actions, auth, dashboard, history, learning, settings
from backend.services.scheduler import start_scheduler, stop_scheduler

# actually CI says backend.models.ProcessedEmail imported but unused.
# backend.database.create_db_and_tables imported but unused.


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    # 1. Run Alembic Migrations (Handles legacy DB stamping + new upgrades)
    if not os.environ.get("TESTING") and os.environ.get("SENTINEL_MIGRATED") != "1":
        try:
            from backend.migration_utils import run_migrations

            run_migrations()
        except Exception as e:
            print(f"Startup Migration Error: {e}")
    else:
        print("Startup: Skipping in-process migrations.")

    # 2. Safety Check: Ensure all tables defined in models exist (handles missing migrations or dirty state)
    try:
        from backend.database import create_db_and_tables

        create_db_and_tables()
        print("Startup: Table creation safety check complete.")
    except Exception as e:
        print(f"Startup Table Creation Error: {e}")

    print("Startup: Database checks complete.")
    start_scheduler()
    yield
    # Shutdown
    stop_scheduler()
    print("Shutdown: App stopping.")


app = FastAPI(title="Receipt Forwarder API", lifespan=lifespan)


# Custom Auth Middleware
@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path

    # Allow public endpoints
    if (
        path.startswith("/api/auth")
        or path in ["/api/health", "/api/health/mail", "/health"]
        or path.startswith("/assets")
        or path == "/"
        or path.startswith("/api/actions/quick")
        or path.startswith("/api/actions/update-preferences")
        or not path.startswith("/api")  # Serve frontend assets/SPA routes freely
    ):
        return await call_next(request)

    from backend.security import verify_dashboard_token

    # Check Authentication for protected API routes
    if not request.session.get("authenticated"):
        # If DASHBOARD_PASSWORD is not set, allow access (Backward compatibility/Dev mode)
        if not os.environ.get("DASHBOARD_PASSWORD"):
            return await call_next(request)

        # Check for Token in Query Params
        token = request.query_params.get("token")
        if token:
            print(f"DEBUG MIDDLEWARE: Token received: {token[:10]}...")
            if verify_dashboard_token(token):
                print("DEBUG MIDDLEWARE: Token Valid")
                return await call_next(request)
            print("DEBUG MIDDLEWARE: Token Invalid")
        else:
            print("DEBUG MIDDLEWARE: No Token Check")
        return JSONResponse({"detail": "Unauthorized"}, status_code=401)

    return await call_next(request)


app.include_router(auth.router)
app.include_router(dashboard.router)
app.include_router(settings.router)
app.include_router(history.router)
app.include_router(actions.router)
app.include_router(learning.router)

# Session Middleware (Required for Auth) - Added LAST to be OUTERMOST (runs first)
app.add_middleware(
    SessionMiddleware, secret_key=os.environ.get("SECRET_KEY", "CHANGEME_DEV_KEY")
)


# Mount API first
@app.get("/api/health/mail")
def mail_heartbeat():
    """Report recent whole-poll success without exposing mailbox details."""
    from sqlalchemy.exc import SQLAlchemyError
    from sqlmodel import Session, col, select

    from backend.database import engine
    from backend.models import ProcessingRun

    try:
        with Session(engine) as session:
            last = session.exec(
                select(ProcessingRun.status, ProcessingRun.completed_at)
                .where(col(ProcessingRun.status).in_(["completed", "error"]))
                .order_by(col(ProcessingRun.id).desc())
                .limit(1)
            ).first()
    except SQLAlchemyError:
        return JSONResponse({"status": "database_unavailable"}, status_code=503)

    if last is None or last[1] is None:
        status = "awaiting_poll"
    elif last[0] == "error":
        status = "poll_failed"
    else:
        completed = last[1]
        if completed.tzinfo is None:
            completed = completed.replace(tzinfo=timezone.utc)
        interval = int(os.environ.get("POLL_INTERVAL", "60"))
        stale = datetime.now(timezone.utc) - completed > timedelta(minutes=3 * interval)
        status = "stale" if stale else "healthy"
    return JSONResponse(
        {"status": status}, status_code=200 if status == "healthy" else 503
    )


@app.get("/api/health")
def health_check():
    return {"status": "healthy"}


# Serve Frontend (Dist)
# Check if frontend/dist exists (Production)
frontend_dist_path = os.path.join(os.path.dirname(__file__), "..", "frontend", "dist")

if os.path.exists(frontend_dist_path):
    app.mount(
        "/assets",
        StaticFiles(directory=os.path.join(frontend_dist_path, "assets")),
        name="assets",
    )

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        # Allow API calls to pass through (handled above if matched, but here we need to be careful)
        if full_path.startswith("api/"):
            return {"error": "API endpoint not found"}

        # Serve index.html for everything else (SPA)
        return FileResponse(os.path.join(frontend_dist_path, "index.html"))


@app.get("/")
def read_root():
    # If dist exists, serve index.html
    if os.path.exists(frontend_dist_path):
        return FileResponse(os.path.join(frontend_dist_path, "index.html"))
    return {
        "status": "ok",
        "message": "Receipt Forwarder Backend Running (Frontend not built)",
    }


# Removed redefined health_check
