from contextlib import asynccontextmanager
from hashlib import sha256
import os
from pathlib import Path
import re

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from typing import Literal

from .ingest import UPLOAD_ORIGIN
from .service import Assurance, queue

MAX_UPLOAD_REQUEST = 5 * 1024 * 1024 + 64 * 1024


STATIC = Path(__file__).with_name("static")


class Disposition(BaseModel):
    action: Literal["record_resolution", "reject"]
    note: str = Field(min_length=1, max_length=1000)


def create_app(directory: Path | None = None):
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.assurance = Assurance(directory or Path(os.environ.get("ASSURE_STATE", ".assure")))
        yield

    app = FastAPI(title="ALFRD ASSURE", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.middleware("http")
    async def reject_cross_origin_writes(request: Request, call_next):
        if request.method == "POST":
            if request.url.path.endswith("/upload") and int(request.headers.get("content-length") or 0) > MAX_UPLOAD_REQUEST:
                return JSONResponse({"detail": "Upload must be between 1 byte and 5 MiB"}, status_code=413)
            origin = request.headers.get("origin")
            if origin is not None and origin != f"{request.url.scheme}://{request.url.netloc}":
                return JSONResponse({"detail": "Cross-origin writes are not allowed"}, status_code=403)
        return await call_next(request)

    @app.get("/", include_in_schema=False)
    def home():
        return FileResponse(STATIC / "index.html")

    def engine(request: Request, client=None):
        service = request.app.state.assurance
        if client is not None and client not in service.snapshots:
            raise HTTPException(404, "Unknown client")
        return service

    @app.get("/api/dashboard")
    def dashboard(request: Request):
        service = engine(request)
        with service.lock:
            snapshots = list(service.snapshots.values())
            return {"clients": [s.summary() for s in snapshots], "queue": queue(snapshots)}

    @app.get("/api/clients/{client}")
    def get_client(client: str, request: Request):
        service = engine(request, client)
        with service.lock:
            snap = service.snapshots[client]
            return {**snap.summary(), "figures": list(snap.figures.values()), "findings": snap.findings,
                    "quarantine": snap.quarantine, "impact": service.latest_impact.get(client),
                    "loaded": sorted(service.loaded(client))}

    @app.get("/api/clients/{client}/trace/{node:path}")
    def get_trace(client: str, node: str, request: Request):
        service = engine(request, client)
        with service.lock:
            try:
                return service.trace(client, node)
            except KeyError:
                raise HTTPException(404, "Unknown trace") from None

    @app.get("/api/clients/{client}/decisions")
    def history(client: str, request: Request):
        service = engine(request, client)
        with service.lock:
            return service.history(client)

    @app.get("/api/clients/{client}/source")
    def source(client: str, file: str, request: Request):
        service = engine(request, client)
        with service.lock:
            try:
                data = service.source(client, file)
            except KeyError:
                raise HTTPException(404, "Unknown source") from None
        suffix = Path(file).suffix.lower()
        headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
                   "Content-Security-Policy": "default-src 'none'; sandbox"}
        if suffix in {".csv", ".eml", ".json", ".md", ".txt", ".xml"}:
            return Response(data, media_type="text/plain", headers=headers)
        name = re.sub(r"[^A-Za-z0-9._ -]", "_", Path(file).name)
        headers["Content-Disposition"] = f'attachment; filename="{name}"'
        return Response(data, media_type="application/octet-stream", headers=headers)

    @app.post("/api/clients/{client}/fixture/{batch}")
    def add_fixture(client: str, batch: str, request: Request):
        service = engine(request, client)
        with service.lock:
            try:
                return service.fixture(client, batch)
            except KeyError:
                raise HTTPException(404, "Unknown evidence batch") from None

    @app.post("/api/clients/{client}/upload")
    def upload(client: str, request: Request, file: UploadFile = File(), finding: str | None = None):
        service = engine(request, client)
        data = file.file.read(5 * 1024 * 1024 + 1)
        name = Path(file.filename or "evidence").name
        if not data or len(data) > 5 * 1024 * 1024:
            raise HTTPException(400, "Upload must be between 1 byte and 5 MiB")
        name = re.sub(r"[^A-Za-z0-9._ -]", "_", name)[:160]
        key = sha256(data).hexdigest()
        with service.lock:
            try:
                return service.add(client, [(f"upload/{key[:12]}/{name}", data, UPLOAD_ORIGIN, key)],
                                   finding_id=finding)
            except KeyError:
                raise HTTPException(404, "Unknown finding") from None

    @app.post("/api/clients/{client}/findings/{node:path}/disposition")
    def disposition(client: str, node: str, body: Disposition, request: Request):
        service = engine(request, client)
        if not body.note.strip():
            raise HTTPException(422, "A note is required")
        with service.lock:
            try:
                return service.human(client, node, body.action, body.note.strip())
            except KeyError:
                raise HTTPException(404, "Unknown finding") from None

    @app.post("/api/clients/{client}/reassess")
    def reassess(client: str, request: Request):
        service = engine(request, client)
        with service.lock:
            snap = service.snapshots[client]
            return service.evaluate(snap.client, snap.records, snap.quarantine).summary()

    return app


app = create_app()
