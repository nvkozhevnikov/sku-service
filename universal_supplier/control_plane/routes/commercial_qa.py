"""Operator panel routes: Commercial QA runs, diagnostic XML and proposal files.

Moved unchanged from web.create_app; registered there in a fixed order.
"""
from __future__ import annotations

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from ..commercial_qa import CommercialQaUnavailable
from ..web import form_values, MUTATING_ROLES, require_trusted_origin


def register(app, ctx) -> None:
    check_csrf = ctx.check_csrf
    commercial_qa_service = ctx.commercial_qa_service
    context = ctx.context
    guard = ctx.guard
    page_error = ctx.page_error
    templates = ctx.templates

    @app.get("/commercial-qa", response_class=HTMLResponse)
    def commercial_qa_page(request: Request):
        guard(request)
        return templates.TemplateResponse(request, "commercial_qa.html", context(
            request, data=commercial_qa_service.overview(), active="commercial_qa"))

    @app.post("/commercial-qa/runs")
    async def commercial_qa_start(request: Request):
        guard(request, MUTATING_ROLES); require_trusted_origin(request)
        values = await form_values(request); check_csrf(request, values)
        try:
            scope_args = {"full_scope": True} if values.get("full_scope") == "full" else {}
            run = commercial_qa_service.start(values.get("source", ""), int(values.get("limit", "0")),
                                               values.get("dry_run") == "true",
                                               full_manifest=values.get("full_manifest") == "true",
                                               write_confirmed=values.get("write_confirmed") == "true",
                                               **scope_args)
        except (CommercialQaUnavailable, ValueError) as error:
            return page_error(request, str(error))
        return RedirectResponse(f"/commercial-qa/runs/{run.id}", 303)

    @app.get("/commercial-qa/runs/{run_id}", response_class=HTMLResponse)
    def commercial_qa_run(request: Request, run_id: str):
        guard(request)
        run = commercial_qa_service.run(run_id)
        if run is None:
            raise HTTPException(404, "Тестовый запуск не найден")
        return templates.TemplateResponse(request, "commercial_qa_run.html", context(
            request, run=run, active="commercial_qa"))

    @app.get("/api/commercial-qa/runs/{run_id}")
    def commercial_qa_status(request: Request, run_id: str):
        guard(request)
        run = commercial_qa_service.run(run_id)
        if run is None:
            raise HTTPException(404, "Тестовый запуск не найден")
        allowed = {"id", "source", "limit", "mode", "status", "started_at", "finished_at", "error",
                   "processed", "total", "site_summary", "counts_before", "counts_after",
                   "xml_sha256", "xml_products", "proposals_sha256"}
        return JSONResponse({key: value for key, value in run.items() if key in allowed})

    @app.get("/commercial-qa/runs/{run_id}/report")
    def commercial_qa_report(request: Request, run_id: str):
        guard(request)
        try:
            body = commercial_qa_service.report_bytes(run_id)
        except (CommercialQaUnavailable, KeyError):
            raise HTTPException(404, "Диагностический отчёт пока недоступен")
        return Response(body, media_type="application/json; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="commercial-qa-{run_id}.json"'})

    @app.get("/commercial-qa/xml", response_class=HTMLResponse)
    def commercial_qa_xml(request: Request):
        guard(request)
        try:
            body, info = commercial_qa_service.diagnostic_xml()
        except CommercialQaUnavailable as error:
            return page_error(request, str(error))
        return templates.TemplateResponse(request, "commercial_qa_xml.html", context(
            request, info=info, preview=body.decode("utf-8")[:16000], active="commercial_qa"))

    @app.get("/commercial-qa/xml/download")
    def commercial_qa_xml_download(request: Request):
        guard(request)
        try:
            body, _ = commercial_qa_service.diagnostic_xml()
        except CommercialQaUnavailable as error:
            return page_error(request, str(error))
        return Response(body, media_type="application/xml; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="stage5d-commercial-qa.xml"'})

    @app.get("/commercial-qa/proposals", response_class=HTMLResponse)
    def commercial_qa_proposals(request: Request):
        guard(request)
        try:
            proposals = commercial_qa_service.proposals()
            unavailable = ""
        except CommercialQaUnavailable as error:
            proposals = None
            unavailable = str(error)
        return templates.TemplateResponse(request, "commercial_proposals.html", context(
            request, proposals=proposals, unavailable=unavailable, active="commercial_qa"))

    @app.get("/commercial-qa/proposals/files/{filename}")
    def commercial_qa_proposal_file(request: Request, filename: str):
        guard(request)
        try:
            body = commercial_qa_service.proposal_artifact(filename)
        except CommercialQaUnavailable:
            raise HTTPException(404, "Диагностический файл недоступен")
        kind = ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if filename.endswith(".xlsx")
                else "text/csv; charset=utf-8" if filename.endswith(".csv") else "application/xml; charset=utf-8")
        return Response(body, media_type=kind,
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})
