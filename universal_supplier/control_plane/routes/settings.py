"""Operator panel routes: Settings, data quality, matching rules and property mappings.

Moved unchanged from web.create_app; registered there in a fixed order.
"""
from __future__ import annotations

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from universal_supplier.stage6e import PostgresStage6EService, safe_export_filename, xlsx_bytes
from ..collection_filters import select_suppliers
from ..presentation import mark_quality_repeats
from ..web import form_values, is_id, MUTATING_ROLES, require_trusted_origin


def register(app, ctx) -> None:
    admin_store = ctx.admin_store
    check_csrf = ctx.check_csrf
    context = ctx.context
    guard = ctx.guard
    page_error = ctx.page_error
    stage6e_service = ctx.stage6e_service
    store = ctx.store
    templates = ctx.templates

    @app.get("/settings", response_class=HTMLResponse)
    def settings(request: Request):
        user = guard(request)
        try: redirect_rule = store.redirect_settings() if user.role == "ADMIN" else None
        except (AttributeError, RuntimeError): redirect_rule = None  # Read-only and offline sources have no such rule.
        return templates.TemplateResponse(request, "settings.html", context(request, redirect_rule=redirect_rule, users=admin_store.list_users() if user.role == "ADMIN" else [], audit=admin_store.audit_events() if user.role == "ADMIN" else [], active="settings"))

    @app.post("/settings/redirects")
    async def save_redirect_settings(request: Request):
        user = guard(request, {"ADMIN"}); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        if getattr(type(store), "read_only", False): return page_error(request, "Источник доступен только для чтения")
        try: store.save_redirect_settings(values, int(values["revision"]), user.id or None)
        except (ValueError, KeyError, AttributeError, RuntimeError) as error: return page_error(request, f"Правило не сохранено: {error}")
        return RedirectResponse("/settings?redirects_saved=1#redirects", 303)

    @app.get("/data-quality", response_class=HTMLResponse)
    def data_quality(request: Request):
        guard(request); history=stage6e_service.quality_history(request.query_params.get("supplier") or None,10) if hasattr(stage6e_service,"quality_history") else []
        return templates.TemplateResponse(request,"data_quality.html",context(request,rows=stage6e_service.quality(),history=mark_quality_repeats(history),active="data_quality"))

    @app.get("/rules", response_class=HTMLResponse)
    def rules(request: Request):
        guard(request); rows=stage6e_service.list_rules() if hasattr(stage6e_service,"list_rules") else stage6e_service.rules
        return templates.TemplateResponse(request,"rules.html",context(request,rows=rows,suppliers=select_suppliers(store),active="rules"))

    @app.post("/rules")
    async def add_rule(request: Request):
        user=guard(request,{"ADMIN"}); require_trusted_origin(request); values=await form_values(request); check_csrf(request,values)
        if not values.get("reason","").strip(): return page_error(request,"Для правила обязательна причина")
        rule_type=values.get("rule_type","FORCE_REVIEW"); config_value=values.get("config_value","").strip(); config={}
        if rule_type in {"BRAND_OVERRIDE","CATEGORY_OVERRIDE"}: config={"value":config_value}
        elif rule_type=="DO_NOT_USE_SUPPLIER_FIELD": config={"field":config_value}
        elif rule_type=="PROPERTY_MAPPING_OVERRIDE" and is_id(config_value): config={"canonical_property_id":int(config_value)}
        before=None
        try: created=stage6e_service.add_rule({"supplier_id":values.get("supplier_id"),"scope":values.get("scope","product"),"entity_key":values.get("entity_key",""),"rule_type":rule_type,"config":config,"reason":values["reason"].strip()},user.id)
        except (ValueError,KeyError) as error: return page_error(request,f"Правило не сохранено: {error}")
        admin_store.audit(user.id,"BUSINESS_RULE_CREATED","business_rule",created["id"],before,dict(created))
        return RedirectResponse("/rules?saved=1",303)

    @app.post("/rules/{rule_id}/active")
    async def rule_active(request: Request, rule_id: int):
        user=guard(request,{"ADMIN"}); require_trusted_origin(request); values=await form_values(request); check_csrf(request,values)
        try: row=stage6e_service.set_rule_active(rule_id,values.get("active")=="true",user.id,values.get("reason",""))
        except (ValueError,KeyError) as error: return page_error(request,str(error))
        admin_store.audit(user.id,"BUSINESS_RULE_LIFECYCLE_CHANGED","business_rule",rule_id,None,dict(row))
        return RedirectResponse("/rules?saved=1",303)

    @app.get("/properties", response_class=HTMLResponse)
    def properties(request: Request, page: int = 1):
        guard(request)
        page = min(100_000, max(1, page))
        page_size = 50
        offset = (page - 1) * page_size
        if isinstance(stage6e_service, PostgresStage6EService):
            data = stage6e_service.property_dashboard(mapping_limit=page_size, mapping_offset=offset)
        else:
            data = stage6e_service.property_dashboard()
            data = {**data, "mappings": data["mappings"][offset:offset + page_size]}
        pages = max(1, (data["total"] + page_size - 1) // page_size)
        return templates.TemplateResponse(request, "properties.html", context(
            request, data=data, mapping_page=page, mapping_pages=pages, active="properties"))

    @app.post("/properties/mappings/{mapping_id}/confirm")
    async def confirm_property_mapping(request: Request,mapping_id:int):
        user=guard(request,MUTATING_ROLES); require_trusted_origin(request); values=await form_values(request); check_csrf(request,values)
        try: row=stage6e_service.confirm_mapping(mapping_id,int(values.get("canonical_property_id","0")),user.id)
        except (ValueError,KeyError) as error: return page_error(request,str(error))
        admin_store.audit(user.id,"PROPERTY_MAPPING_CONFIRMED","supplier_property_mapping",mapping_id,None,dict(row))
        return RedirectResponse("/properties?saved=1",303)

    @app.post("/properties/mappings/{mapping_id}/decision")
    async def decide_property_mapping(request: Request,mapping_id:int):
        user=guard(request,MUTATING_ROLES); require_trusted_origin(request); values=await form_values(request); check_csrf(request,values)
        try: row=stage6e_service.decide_mapping(mapping_id,values.get("status",""),user.id,values.get("comment",""))
        except (ValueError,KeyError) as error: return page_error(request,str(error))
        admin_store.audit(user.id,"PROPERTY_MAPPING_DECIDED","supplier_property_mapping",mapping_id,None,dict(row))
        return RedirectResponse("/properties?saved=1",303)

    @app.post("/properties/canonical")
    async def create_canonical_property(request: Request):
        user=guard(request,{"ADMIN"}); require_trusted_origin(request); values=await form_values(request); check_csrf(request,values)
        for key in ("show_in_characteristics","usable_for_identity","identity_critical","usable_as_filter"):
            values[key]=values.get(key)=="true"
        try: row=stage6e_service.create_canonical_property(values,user.id)
        except (ValueError,KeyError) as error: return page_error(request,str(error))
        admin_store.audit(user.id,"CANONICAL_PROPERTY_CREATED","canonical_property",row["id"],None,dict(row))
        return RedirectResponse("/properties?saved=1",303)

    @app.post("/properties/profiles")
    async def save_property_profile(request: Request):
        user=guard(request,{"ADMIN"}); require_trusted_origin(request); values=await form_values(request); check_csrf(request,values)
        values["use_as_characteristic"]=values.get("use_as_characteristic")=="true"; values["use_as_filter"]=values.get("use_as_filter")=="true"
        try: row=stage6e_service.save_profile_property(values,user.id)
        except (ValueError,KeyError) as error: return page_error(request,str(error))
        admin_store.audit(user.id,"CATEGORY_FILTER_PROFILE_UPDATED","category_filter_profile",row["profile_id"],None,dict(row))
        return RedirectResponse("/properties?saved=1",303)

    @app.post("/properties/profiles/{profile_id}/{canonical_property_id}/remove")
    async def remove_property_profile(request: Request,profile_id:int,canonical_property_id:int):
        user=guard(request,{"ADMIN"}); require_trusted_origin(request); values=await form_values(request); check_csrf(request,values)
        stage6e_service.remove_profile_property(profile_id,canonical_property_id)
        admin_store.audit(user.id,"CATEGORY_FILTER_PROFILE_PROPERTY_REMOVED","category_filter_profile",profile_id,{"canonical_property_id":canonical_property_id},None)
        return RedirectResponse("/properties?saved=1",303)

    @app.post("/properties/profiles/{profile_id}/{canonical_property_id}/update")
    async def update_property_profile(request: Request,profile_id:int,canonical_property_id:int):
        user=guard(request,{"ADMIN"}); require_trusted_origin(request); values=await form_values(request); check_csrf(request,values)
        action=values.get("action","")
        payload={}
        if action=="toggle_characteristic": payload["use_as_characteristic"]=values.get("use_as_characteristic")=="true"
        elif action=="toggle_filter": payload["use_as_filter"]=values.get("use_as_filter")=="true"
        elif action=="set_position":
            try: payload["position"]=int(values.get("position","0"))
            except ValueError: return page_error(request,"Позиция должна быть числом")
        else: return page_error(request,"Неизвестное действие профиля")
        try: row=stage6e_service.update_profile_property(profile_id,canonical_property_id,payload)
        except (ValueError,KeyError) as error: return page_error(request,str(error))
        admin_store.audit(user.id,"CATEGORY_FILTER_PROFILE_PROPERTY_UPDATED","category_filter_profile",profile_id,None,dict(row))
        return RedirectResponse("/properties?saved=1",303)

    @app.get("/properties/export.xlsx")
    def properties_export(request: Request):
        user=guard(request); data=stage6e_service.property_dashboard(); rows=[]
        for row in data["mappings"]:
            rows.append({"category":row.get("category_context"),"supplier":row.get("supplier_name"),"source":row.get("source_name"),"sample":row.get("sample_value"),"type":row.get("inferred_type"),"source_unit":row.get("source_unit"),"canonical":row.get("canonical_name"),"canonical_unit":row.get("canonical_unit"),"sterbrust":row.get("sterbrust_name") or row.get("sterbrust_code") or row.get("sterbrust_property_id") or "","characteristic":"Да" if row.get("show_in_characteristics") else "Нет" if row.get("canonical_property_id") else "","filter":"Да" if row.get("usable_as_filter") else "Нет" if row.get("canonical_property_id") else "","identity":"Да" if row.get("identity_critical") else "Нет" if row.get("canonical_property_id") else "","status":row.get("status"),"comment":row.get("comment")})
        columns=(("category","Категория"),("supplier","Поставщик"),("source","Исходное свойство"),("sample","Пример значения"),("type","Тип значения"),("source_unit","Исходная единица"),("canonical","Каноническое свойство"),("canonical_unit","Каноническая единица"),("sterbrust","Свойство Sterbrust"),("characteristic","Использовать в характеристиках"),("filter","Использовать в фильтре"),("identity","Identity critical"),("status","Статус"),("comment","Комментарий"))
        admin_store.audit(user.id or None,"EXPORT_CREATED","property_mapping","xlsx",None,{"rows":len(rows)})
        return Response(xlsx_bytes({"Сопоставление свойств":(columns,rows)}),media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",headers={"Content-Disposition":f'attachment; filename="{safe_export_filename("properties_mapping","xlsx")}"'})
