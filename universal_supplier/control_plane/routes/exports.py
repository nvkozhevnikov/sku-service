"""Operator panel routes: Sterbrust preview, XML export and section/change exports.

Moved unchanged from web.create_app; registered there in a fixed order.
"""
from __future__ import annotations

import tempfile

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from universal_supplier.stage6e import csv_bytes, safe_export_filename, xlsx_bytes
from ..collection_filters import COLLECTION_STATUSES, journal_rows_for_export, select_suppliers, supplier_filter
from ..store import MAX_PAGE
from ..web import filters_from_request, is_id, LOGGER, optional_int


def register(app, ctx) -> None:
    admin_store = ctx.admin_store
    context = ctx.context
    current_user = ctx.current_user
    filtered_review_cases = ctx.filtered_review_cases
    guard = ctx.guard
    page_error = ctx.page_error
    stage6e_service = ctx.stage6e_service
    store = ctx.store
    templates = ctx.templates
    xml_service = ctx.xml_service

    @app.get("/sterbrust-preview", response_class=HTMLResponse)
    def sterbrust_preview(request: Request):
        guard(request); result=stage6e_service.preview(page=min(MAX_PAGE,max(1,optional_int(request.query_params.get("page"),"страница") or 1)),page_size=100)
        return templates.TemplateResponse(request,"sterbrust_preview.html",context(request,result=result,active="preview"))

    def _xml_payload(request: Request):
        from universal_supplier.xml_export import (
            canonical_filename, generate_canonical_xml, iter_supplier_xml, preview_xml_text,
            supplier_filename, supplier_xml_bytes, xml_stats,
        )
        from universal_supplier.yml_feed import FeedGenerationError
        mode = request.query_params.get("mode") or "short"
        mode = {"canonical": "short", "supplier": "full"}.get(mode, mode)
        filters = filters_from_request(request)
        summary = {}; stats = {}; preview_text = ""; error = ""; data = b""; filename = "export.xml"
        offer_count = 0
        if request.query_params.get("action") in {"preview", "download"} or request.url.path.endswith("/download"):
            try:
                if mode == "full":
                    rows = []
                    for index, row in enumerate(xml_service.supplier_rows(filters)):
                        if index >= 10: break
                        rows.append(row)
                    data = supplier_xml_bytes(rows, xml_service.supplier_details)
                    summary = store.full_xml_summary(filters) if hasattr(store, "full_xml_summary") else {"products": len(rows)}
                    offer_count = int(summary.get("products") or 0)
                    filename = supplier_filename(filters.supplier)
                else:
                    artifact = xml_service.canonical_artifact(filters.supplier)
                    data = artifact.data
                    offer_count = int(artifact.manifest.get("exported_offer_count") or 0)
                    summary = xml_service.canonical_summary(filters.supplier)
                    summary.update(artifact.manifest.get("short_xml_exclusion_counts") or {})
                    summary["selected"] = offer_count
                    filename = canonical_filename(filters.supplier)
                stats = xml_stats(data); stats["offer_count"] = offer_count
                preview_text = preview_xml_text(data)
            except FeedGenerationError as exc:
                error = "XML не выдан: " + "; ".join(exc.violations[:20])
            except Exception as exc:
                LOGGER.exception("XML export failed")
                viewer = current_user(request)
                detail = f": {str(exc)[:500]}" if viewer and viewer.role == "ADMIN" else ""
                error = f"XML не выдан: {type(exc).__name__}{detail}"
        return mode, filters, summary, stats, preview_text, error, data, filename

    @app.get("/exports/xml", response_class=HTMLResponse)
    def xml_export_page(request: Request):
        guard(request)
        mode, filters, summary, stats, preview_text, error, data, filename = _xml_payload(request)
        return templates.TemplateResponse(request, "xml_export.html", context(
            request, mode=mode, filters=filters,
            options={"suppliers": select_suppliers(store)} if mode == "short" else store.filter_options(),
            preview=request.query_params.get("action") == "preview",
            summary=summary, stats=stats, preview_text=preview_text, error=error, active="xml_export"))

    @app.get("/exports/xml/download")
    def xml_export_download(request: Request):
        guard(request)
        requested_mode = request.query_params.get("mode") or "short"
        mode = {"canonical": "short", "supplier": "full"}.get(requested_mode, requested_mode)
        if mode == "full":
            filters = filters_from_request(request)
            from universal_supplier.xml_export import supplier_filename
            # Materialize first (RAM up to 16 MiB, then disk) so a mid-export DB error is a 500, not a truncated 200.
            spool = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024)
            try:
                for chunk in xml_service.iter_full(filters): spool.write(chunk)
                spool.seek(0)
            except Exception as exc:
                spool.close(); return page_error(request, f"XML не выдан: {type(exc).__name__}", status_code=500)
            def spooled():
                try:
                    while chunk := spool.read(256 * 1024): yield chunk
                finally: spool.close()
            return StreamingResponse(spooled(), media_type="application/xml; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{supplier_filename(filters.supplier)}"'})
        mode, filters, summary, stats, preview_text, error, data, filename = _xml_payload(request)
        if error or not data:
            return page_error(request, error or "Нет XML для скачивания")
        return Response(data, media_type="application/xml; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @app.get("/exports/{entity}.{extension}")
    def section_export(request: Request,entity:str,extension:str):
        user=guard(request)
        if entity=="review": rows=filtered_review_cases(request)
        elif entity=="suppliers": rows=store.suppliers()
        elif entity=="runs":
            q=request.query_params; status=q.get("status","")
            rows=journal_rows_for_export(store,status=status if status in COLLECTION_STATUSES else "",supplier=supplier_filter(q.get("supplier")),order=q.get("order",""))
        elif entity=="quality": rows=stage6e_service.quality()
        elif entity=="properties": rows=stage6e_service.property_dashboard()["mappings"]
        else: raise HTTPException(404,"Неизвестный раздел экспорта")
        # Runs and jobs without a run have different fields: the header must not depend on which one is first.
        first=[next((r for r in rows if r.get("entry_type")==kind),{}) for kind in ("run","job")] if entity=="runs" else rows[:1]
        keys=list(dict.fromkeys(key for row in first or rows[:1] for key in row)) or ["status"]; forbidden={"password_hash","session_secret","proxy_credentials","csrf_secret","signing_secret"}
        columns=tuple((key,key) for key in keys if key not in forbidden)
        admin_store.audit(user.id or None,"EXPORT_CREATED",entity,extension,None,{"rows":len(rows),"filters":dict(request.query_params)})
        if extension=="csv": body=csv_bytes(rows,columns); media="text/csv; charset=utf-8"
        elif extension=="xlsx": body=xlsx_bytes({entity[:31]:(columns,rows)}); media="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else: raise HTTPException(400,"Поддерживаются только CSV и XLSX")
        return Response(body,media_type=media,headers={"Content-Disposition":f'attachment; filename="{safe_export_filename(entity,extension,request.query_params.get("supplier",""))}"'})

    @app.get("/changes/export.{extension}")
    def changes_export(request:Request,extension:str):
        user=guard(request); period=request.query_params.get("period","7d")
        if period not in {"last_run","24h","7d","between"} or (period=="between" and not (is_id(request.query_params.get("run_a","")) and is_id(request.query_params.get("run_b","")))):
            raise HTTPException(400,"Для диапазона нужны корректные Run A и Run B")
        try: rows=store.change_rows(period=period,run_a=int(request.query_params["run_a"]) if is_id(request.query_params.get("run_a","")) else None,run_b=int(request.query_params["run_b"]) if is_id(request.query_params.get("run_b","")) else None)
        except ValueError as error: raise HTTPException(400,str(error))
        columns=(("supplier_name","Поставщик"),("external_id","External ID"),("article","Артикул"),("field","Поле"),("old_value","Было"),("new_value","Стало"),("changed_at","Время"),("run_id","Run ID"))
        admin_store.audit(user.id or None,"EXPORT_CREATED","changes",extension,None,{"rows":len(rows),"period":period})
        if extension=="csv": body=csv_bytes(rows,columns); media="text/csv; charset=utf-8"
        elif extension=="xlsx": body=xlsx_bytes({"Изменения":(columns,rows)}); media="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else: raise HTTPException(400,"Поддерживаются только CSV и XLSX")
        return Response(body,media_type=media,headers={"Content-Disposition":f'attachment; filename="{safe_export_filename("changes_"+period,extension)}"'})
