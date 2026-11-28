"""Operator panel routes: Parser inspector and single-product reparse.

Moved unchanged from web.create_app; registered there in a fixed order.
"""
from __future__ import annotations

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from universal_supplier.stage6e import validate_fetch_targets, validate_supplier_url
from ..rate_control import (
    DomainRatePolicy,
    OPTIMUM_DEFAULT_RATE_POLICY,
    PARTNER_ST_DEFAULT_RATE_POLICY,
)
from ..web import (
    form_dependency,
    form_values,
    interactive_transport,
    MUTATING_ROLES,
    require_trusted_origin,
)


def register(app, ctx) -> None:
    admin_store = ctx.admin_store
    check_csrf = ctx.check_csrf
    context = ctx.context
    guard = ctx.guard
    page_error = ctx.page_error
    stage6e_service = ctx.stage6e_service
    store = ctx.store
    templates = ctx.templates

    @app.get("/parser-inspector", response_class=HTMLResponse)
    def parser_inspector(request: Request):
        guard(request); supplier_code=request.query_params.get("supplier",""); external_id=request.query_params.get("external_id",""); known_url=""
        if supplier_code and external_id:
            known=store.product(supplier_code,external_id)
            known_url=(known or {}).get("source_url","")
        return templates.TemplateResponse(request,"parser_inspector.html",context(request,suppliers=store.suppliers(),result=None,selected_supplier=supplier_code,known_url=known_url,active="inspector"))

    @app.post("/parser-inspector", response_class=HTMLResponse)
    def parser_inspector_submit(request: Request, values: dict[str, str] = Depends(form_dependency)):
        # Plain def: the blocking HTTP fetch runs in Starlette's threadpool, not on the event loop.
        user=guard(request,MUTATING_ROLES); require_trusted_origin(request); check_csrf(request,values)
        supplier=next((x for x in store.suppliers() if str(x.get("code"))==values.get("supplier")),None)
        if not supplier: return page_error(request,"Поставщик не найден")
        from urllib.parse import urlparse
        allowed=[urlparse(str(supplier.get("base_url",""))).hostname or ""]
        try: checked=validate_supplier_url(values.get("url",""),allowed,resolve_dns=True)
        except ValueError as error: return page_error(request,str(error))
        rate=DomainRatePolicy.from_mapping(supplier.get("rate_settings") or {})
        try:
            transport=interactive_transport(rate)
            validator=lambda target: validate_supplier_url(target,allowed,resolve_dns=True)
            fetched=transport.get_validated(checked,validator)
            validate_fetch_targets(fetched,allowed,resolve_dns=True)
            if supplier.get("code")=="partner_st":
                from universal_supplier.adapters.partner_st import PartnerStAdapter
                card=PartnerStAdapter().parse_product(fetched)
            elif supplier.get("code")=="optimum":
                from universal_supplier.adapters.optimum_source.parser import OptimumProductParser
                from universal_supplier.adapters.optimum import to_product_card
                parsed=OptimumProductParser().parse_product(fetched.text,checked,fetched.final_url,())
                card=to_product_card(parsed,final_url=fetched.final_url)
            else: raise ValueError("Для поставщика не зарегистрирован инспектор")
            result={"url":checked,"supplier":supplier.get("name"),"status":fetched.status_code,"canonical_url":card.canonical_url,"external_id":card.external_id,"sku":card.sku,"name":card.name,"brand":card.brand,"model":card.raw_data.get("model") or card.raw_data.get("source_record",{}).get("identity",{}).get("model"),"price":card.price,"currency":card.currency,"availability":card.availability_normalized,"description":card.description_text,"properties_count":len(card.properties),"images_count":sum(x.media_type=="image" for x in card.media),"documents_count":sum(x.media_type=="document" for x in card.media),"relations_count":len(card.options),"raw":card.raw_data,"normalized":card.as_jsonable()}
        except Exception as error:
            return page_error(request,"Проверка парсера завершилась ошибкой",details=f"{type(error).__name__}: {str(error)[:1000]}")
        admin_store.audit(user.id,"PARSER_INSPECTION_REQUESTED","supplier",supplier.get("id"),None,{"url":checked})
        return templates.TemplateResponse(request,"parser_inspector.html",context(request,suppliers=store.suppliers(),result=result,selected_supplier=supplier.get("code"),known_url=checked,active="inspector"))

    @app.get("/products/{supplier_code}/{external_id}/reparse", response_class=HTMLResponse)
    def product_reparse(request: Request,supplier_code:str,external_id:str):
        guard(request)
        target=stage6e_service.reparse_target(supplier_code,external_id) if hasattr(stage6e_service,"reparse_target") else None
        if not target: raise HTTPException(404,"Товар для повторной проверки не найден")
        return templates.TemplateResponse(request,"reparse.html",context(request,target=target,preview=None,active="products"))

    @app.post("/products/{supplier_code}/{external_id}/reparse", response_class=HTMLResponse)
    def product_reparse_run(request: Request,supplier_code:str,external_id:str,values: dict[str, str] = Depends(form_dependency)):
        user=guard(request,MUTATING_ROLES); require_trusted_origin(request); check_csrf(request,values)
        target=stage6e_service.reparse_target(supplier_code,external_id) if hasattr(stage6e_service,"reparse_target") else None
        if not target: raise HTTPException(404,"Товар для повторной проверки не найден")
        from urllib.parse import urlparse
        allowed=[urlparse(str(target["base_url"])).hostname or ""]
        try:
            checked=validate_supplier_url(str(target["source_url"]),allowed,resolve_dns=True)
            default_policy=PARTNER_ST_DEFAULT_RATE_POLICY if supplier_code=="partner_st" else OPTIMUM_DEFAULT_RATE_POLICY
            overlay=default_policy.snapshot(); overlay.update(target.get("rate_settings") or {})
            transport=interactive_transport(DomainRatePolicy.from_mapping(overlay))
            fetched=transport.get_validated(checked,lambda value: validate_supplier_url(value,allowed,resolve_dns=True))
            validate_fetch_targets(fetched,allowed,resolve_dns=True)
            if supplier_code=="partner_st":
                from universal_supplier.adapters.partner_st import PartnerStAdapter
                card=PartnerStAdapter().parse_product(fetched)
            elif supplier_code=="optimum":
                from universal_supplier.adapters.optimum_source.parser import OptimumProductParser
                from universal_supplier.adapters.optimum import to_product_card
                card=to_product_card(OptimumProductParser().parse_product(fetched.text,checked,fetched.final_url,()),final_url=fetched.final_url)
            else: raise ValueError("Для поставщика не зарегистрирован повторный парсинг")
            preview=stage6e_service.save_reparse_preview(target,card,user.id)
        except Exception as error: return page_error(request,"Повторная проверка завершилась ошибкой",details=f"{type(error).__name__}: {str(error)[:1000]}")
        admin_store.audit(user.id,"SINGLE_PRODUCT_REPARSE_PREVIEW","source_product",target["source_product_id"],None,{"preview_id":preview["id"],"http_calls":1,"discovery_calls":0,"full_crawl_calls":0})
        return templates.TemplateResponse(request,"reparse.html",context(request,target=target,preview=preview,active="products"))

    @app.post("/reparse/{preview_id}/persist")
    async def reparse_persist(request: Request,preview_id:int):
        user=guard(request,MUTATING_ROLES); require_trusted_origin(request); values=await form_values(request); check_csrf(request,values)
        if values.get("confirm")!="true": return page_error(request,"Нужно подтвердить сохранение одного товара")
        try: row=stage6e_service.persist_reparse_preview(preview_id,user.id)
        except (ValueError,KeyError) as error: return page_error(request,str(error))
        admin_store.audit(user.id,"SINGLE_PRODUCT_REPARSE_PERSISTED","reparse_preview",preview_id,None,dict(row))
        return RedirectResponse(f"/products?reparse_persisted={preview_id}",303)
