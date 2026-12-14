"""提交 Java 源码并查询索引。进程内保存最近的扫描结果。"""

from __future__ import annotations

import uuid

from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from codebase_knowledge.i18n import install, negotiate, translate_payload
from codebase_knowledge.index import SYMBOL_KINDS, CodeIndex, ScanStore, answer, context_for_task, outline, structure
from codebase_knowledge.mcp_server import mount


class FileIn(BaseModel):
    path: str
    content: str


class ScanIn(BaseModel):
    files: list[FileIn] = Field(min_length=1)


class AskIn(BaseModel):
    question: str


def _mount_console(app: FastAPI) -> None:
    web = Path(__file__).resolve().parent / "web"

    @app.get("/", include_in_schema=False)
    def console_page():
        return FileResponse(web / "index.html")

    app.mount("/assets", StaticFiles(directory=web), name="assets")


def create_app(db_path: str | None = None) -> FastAPI:
    app = FastAPI(title="Codebase Knowledge", version="0.1.10")
    install(app)
    mount(app)
    _mount_console(app)
    app.state.scans = {}
    app.state.store = ScanStore(db_path) if db_path else None

    @app.get("/api/health")
    def health():
        return {"status": "ok"}

    @app.post("/api/scans")
    def scan(body: ScanIn):
        index = CodeIndex()
        for item in body.files:
            if item.path.startswith("/") or ".." in item.path.split("/"):
                raise HTTPException(status_code=400, detail="只接受相对路径")
            index.add_file(item.path, item.content)
        scan_id = uuid.uuid4().hex
        app.state.scans[scan_id] = index
        if app.state.store:
            app.state.store.save(scan_id, index)
        return {"id": scan_id, "summary": index.summary(), "issues": index.issues}

    def get_index(scan_id: str) -> CodeIndex:
        index = app.state.scans.get(scan_id)
        if index is None and app.state.store:
            index = app.state.store.load(scan_id)
            if index is not None:
                app.state.scans[scan_id] = index
        if index is None:
            raise HTTPException(status_code=404, detail="扫描不存在")
        return index

    @app.get("/api/scans")
    def list_scans():
        identifiers = list(app.state.scans)
        if app.state.store is not None:
            for scan_id in app.state.store.ids():
                if scan_id not in identifiers:
                    identifiers.append(scan_id)
        items = []
        for scan_id in identifiers:
            index = app.state.scans.get(scan_id)
            if index is None and app.state.store is not None:
                index = app.state.store.load(scan_id)
                if index is not None:
                    app.state.scans[scan_id] = index
            if index is None:
                continue
            items.append({"id": scan_id, "summary": index.summary()})
        return items

    @app.get("/api/scans/{scan_id}/types")
    def types(scan_id: str):
        return get_index(scan_id).types()

    @app.get("/api/scans/{scan_id}/symbols")
    def symbol_list(scan_id: str, kind: str = "", prefix: str = ""):
        if kind and kind not in SYMBOL_KINDS:
            raise HTTPException(status_code=400, detail="未知符号类型")
        if prefix:
            try:
                return get_index(scan_id).find_symbols(prefix, kind or None)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return get_index(scan_id).symbols(kind or None)

    @app.get("/api/scans/{scan_id}/imports")
    def import_degrees(scan_id: str):
        return get_index(scan_id).import_degrees()

    @app.get("/api/scans/{scan_id}/loc")
    def line_ranking(scan_id: str):
        return get_index(scan_id).line_ranking()

    @app.get("/api/scans/{scan_id}/uncalled")
    def uncalled_methods(scan_id: str):
        return get_index(scan_id).uncalled_methods()

    @app.get("/api/scans/{scan_id}/unused-private")
    def unused_private_methods(scan_id: str):
        return get_index(scan_id).unused_private_methods()

    @app.get("/api/scans/{scan_id}/duplicates")
    def duplicate_methods(scan_id: str):
        return get_index(scan_id).duplicate_methods()

    @app.get("/api/scans/{scan_id}/package-cycles")
    def package_cycles(scan_id: str):
        return get_index(scan_id).package_cycles()

    @app.get("/api/scans/{scan_id}/wildcard-imports")
    def wildcard_imports(scan_id: str):
        return get_index(scan_id).wildcard_imports()

    @app.get("/api/scans/{scan_id}/protocols")
    def protocols(scan_id: str):
        return get_index(scan_id).protocols()

    @app.get("/api/scans/{scan_id}/annotation-retentions")
    def annotation_retentions(scan_id: str):
        return get_index(scan_id).annotation_retentions()

    @app.get("/api/scans/{scan_id}/static-methods")
    def static_methods(scan_id: str):
        return get_index(scan_id).static_methods()

    @app.get("/api/scans/{scan_id}/python-enums")
    def python_enums(scan_id: str):
        return get_index(scan_id).python_enums()

    @app.get("/api/scans/{scan_id}/deprecated-types")
    def deprecated_types(scan_id: str):
        return get_index(scan_id).deprecated_types()

    @app.get("/api/scans/{scan_id}/outline")
    def module_outline(scan_id: str):
        return {"markdown": outline(get_index(scan_id))}

    @app.get("/api/scans/{scan_id}/structure")
    def graph(scan_id: str):
        return structure(get_index(scan_id))

    @app.get("/api/scans/{scan_id}/routes")
    def routes(scan_id: str, http: str = "", path: str = ""):
        rows = get_index(scan_id).routes()
        if http:
            rows = [row for row in rows if row["http"] == http.upper()]
        if path:
            rows = [row for row in rows if row["path"] == path]
        return rows

    @app.post("/api/scans/{scan_id}/context")
    def context(scan_id: str, body: AskIn):
        return context_for_task(get_index(scan_id), body.question)

    @app.post("/api/scans/{scan_id}/ask")
    def ask(scan_id: str, body: AskIn, request: Request):
        locale = negotiate(request.headers.get("accept-language"), request.query_params.get("lang"))
        return translate_payload(answer(get_index(scan_id), body.question), locale)

    return app


app = create_app()
