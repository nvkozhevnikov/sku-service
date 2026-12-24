"""Routes of the price wizard (ТЗ V2): brands, new profiles, steps 1–5, rules, links, duplicate.

Every step is an ordinary form with POST + CSRF; JavaScript only improves it.  Permissions are set by
``access_policy.request_permission``: uploading, fetching and testing a file need prices.process, every route
that creates or changes a brand, profile, source, columns, matching, rules or link needs prices.manage.
The service never writes to the Sterbrust site.
"""
from __future__ import annotations

import json
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from universal_supplier.price_lists.recipe import RECIPE_JSON_SCHEMA

from ..list_query import price_rows_page, with_query
from ..web import form_values, require_trusted_origin

STEPS = ((1, "Бренд"), (2, "Источник"), (3, "Колонки"), (4, "Сверка"), (5, "Результат"))
MAX_CONDITIONS = 4


def _num(value) -> bool:
    """ASCII digits only («²» passes str.isdigit() and then breaks int())."""
    return isinstance(value, str) and value.isascii() and value.isdigit()


def run_view_for(svc, o, run, request) -> dict:
    """Template values for a run of a wizard profile: counts, rows of the chosen group and files."""
    from universal_supplier.price_lists import generic_match as GM
    from universal_supplier.price_lists.service import STATUS_LABELS, TRIGGER_LABELS
    selected = request.query_params.get("status", "")
    # Step 5 can show an older run (?run=): the links of the page must stay on it.
    chosen = {"run": run["id"]} if run and _num(request.query_params.get("run", "")) else {}
    listing, files = {"rows": [], "pager": None}, {}
    if run:
        files = svc.store.run_files(run["id"])
        wanted = {"matched": GM.STATUS_GROUPS["matched"], "not_found": (GM.NOT_FOUND,), "review": (GM.REVIEW,), "skipped": (GM.NO_PRICE,),
                  "not_in_price": (GM.NOT_IN_PRICE,), "import": (GM.UPDATE,), "": None}.get(selected)
        listing = price_rows_page(request, {**chosen, "status": selected}, lambda: svc.store.generic_row_count(run["id"], wanted),
                                  lambda **page: svc.store.generic_rows(run["id"], wanted, **page))
    return {"run": run, "files": files, **listing, "selected": selected,
            "group_url": lambda key: with_query("", chosen, {"status": key}) or "?", "status_labels": STATUS_LABELS,
            "trigger_labels": TRIGGER_LABELS, "row_labels": GM.STATUS_LABELS, "reason_labels": GM.REASON_LABELS,
            "warning_labels": GM.WARNING_LABELS}


def register(app, ctx) -> None:
    check_csrf, context, guard, page_error, templates = ctx.check_csrf, ctx.context, ctx.guard, ctx.page_error, ctx.templates

    def service():
        value = getattr(ctx, "price_list_service", None)
        if value is None:
            raise HTTPException(404, "Раздел «Прайсы поставщиков» выключен")
        return value

    def errors():
        from universal_supplier.price_lists.generic_service import PriceWizardError
        from universal_supplier.price_lists.service import PriceListError
        from universal_supplier.price_lists.store import ProfileBusy
        return PriceWizardError, PriceListError, ProfileBusy

    def can(user, permission: str) -> bool:
        from ..access_policy import allowed
        return allowed(user, permission)

    async def form(request: Request):
        user = guard(request)
        require_trusted_origin(request)
        values = await form_values(request)
        check_csrf(request, values)
        return user, values

    def generic(code: str):
        """(service, overview) of a wizard profile; a KAMI code is not a wizard profile."""
        svc = service()
        PriceWizardError, PriceListError, _ = errors()
        try:
            overview = svc.overview(code)
        except PriceListError as error:
            raise HTTPException(404, str(error))
        if getattr(overview["profile"], "kind", "") != "generic":
            raise HTTPException(404, "Это не профиль мастера")
        return svc, overview

    def step_url(code: str, step: int, **query) -> str:
        suffix = "".join(f"&{k}={quote(str(v))}" for k, v in query.items())
        return f"/prices/{quote(code)}/step/{step}" + ("?" + suffix[1:] if suffix else "")

    def render(request, name, user, **values):
        return templates.TemplateResponse(request, name, context(
            request, active="prices", can_manage=can(user, "prices.manage"), can_process=can(user, "prices.process"),
            steps=STEPS, notice=request.query_params.get("notice", ""), **values))

    # ------------------------------------------------------------------ step 1: brand and profile
    @app.get("/prices/new", response_class=HTMLResponse)
    def price_new(request: Request):
        user = guard(request)
        svc = service()
        brand_id = request.query_params.get("brand_id", "")
        return render(request, "price_new.html", user, title="Новый прайс", brands=svc.store.brands(),
                      selected=int(brand_id) if _num(brand_id) else None, step=1, profile=None, code="",
                      suggestion=request.query_params.get("name", ""))

    @app.post("/prices/brands")
    async def brand_create(request: Request):
        user, values = await form(request)
        PriceWizardError, _, _ = errors()
        try:
            brand, created = await run_in_threadpool(service().create_brand, user.id, values.get("name", ""))
        except PriceWizardError as error:
            return page_error(request, str(error))
        return RedirectResponse(f"/prices/new?brand_id={brand['id']}&notice={'brand_created' if created else 'brand_exists'}", 303)

    @app.post("/prices/new")
    async def profile_create(request: Request):
        user, values = await form(request)
        PriceWizardError, _, _ = errors()
        brand_id = values.get("brand_id", "")
        if not _num(brand_id):
            return page_error(request, "Выберите бренд или добавьте новый")
        try:
            row = await run_in_threadpool(lambda: service().create_profile(user.id, int(brand_id), values.get("title", "")))
        except PriceWizardError as error:
            return page_error(request, str(error))
        return RedirectResponse(step_url(row["code"], 2, notice="created"), 303)

    @app.post("/prices/templates/jet")
    async def template_jet(request: Request):
        user, _ = await form(request)
        PriceWizardError, _, _ = errors()
        try:
            rows = await run_in_threadpool(service().create_from_templates, user.id, "jet")
        except PriceWizardError as error:
            return page_error(request, str(error))
        return RedirectResponse(step_url(rows[0]["code"], 2, notice="template"), 303)

    @app.post("/prices/templates/maihong")
    async def template_maihong(request: Request):
        user, _ = await form(request)
        PriceWizardError, _, _ = errors()
        try:
            rows = await run_in_threadpool(service().create_from_templates, user.id, "maihong")
        except PriceWizardError as error:
            return page_error(request, str(error))
        return RedirectResponse(step_url(rows[0]["code"], 2, notice="template"), 303)

    @app.get("/prices/{code}/step/1", response_class=HTMLResponse)
    def step1(request: Request, code: str):
        user = guard(request)
        svc, o = generic(code)
        return render(request, "price_new.html", user, title=o["profile"].title, brands=svc.store.brands(),
                      selected=o["row"]["brand_id"], step=1, profile=o["profile"], code=code, o=o, suggestion="")

    @app.post("/prices/{code}/step/1")
    async def step1_save(request: Request, code: str):
        user, values = await form(request)
        PriceWizardError, _, _ = errors()
        title = values.get("title", "").strip()
        try:
            await run_in_threadpool(lambda: service().update_generic(code, user.id, "мастер: шаг 1, название", title=title))
        except PriceWizardError as error:
            return page_error(request, str(error))
        return RedirectResponse(step_url(code, 2), 303)

    # ------------------------------------------------------------------ step 2: source and format
    @app.get("/prices/{code}/step/2", response_class=HTMLResponse)
    def step2(request: Request, code: str):
        user = guard(request)
        svc, o = generic(code)
        latest = o["source_run"]
        return render(request, "price_step2.html", user, title=o["profile"].title, step=2, code=code, o=o, p=o["profile"],
                      source_run=latest, run_files=svc.store.run_files(latest["id"]) if latest else {})

    @app.post("/prices/{code}/step/2")
    async def step2_save(request: Request, code: str):
        user, values = await form(request)
        PriceWizardError, _, _ = errors()
        words = lambda text: [w.strip() for w in text.replace(";", ",").split(",") if w.strip()]
        header_row = values.get("header_row", "").strip()
        try:
            svc, o = generic(code)
            profile = o["profile"]
            kind = values.get("source_kind", "manual")
            reader = {"type": "table"}
            for name in ("delimiter", "encoding", "item_path"):
                if values.get(name, "").strip():
                    reader[name] = values[name].strip()
            source = {**profile.source, "file_words": words(values.get("file_words", "")), "exclude_words": words(values.get("exclude_words", "")),
                      "sheet": values.get("sheet", "").strip() or None, "header_row": int(header_row) if _num(header_row) else None,
                      "reader": reader}
            svc._check_source(kind, values.get("source_ref", "").strip())     # both parts are validated before anything is saved
            await run_in_threadpool(lambda: svc.update_generic(code, user.id, "мастер: шаг 2, источник", source=source,
                                                                schedule_enabled=values.get("schedule_enabled") == "on" and kind != "manual"))
            await run_in_threadpool(lambda: svc.set_source(code, user.id, kind, values.get("source_ref", "")))
        except PriceWizardError as error:
            return page_error(request, str(error))
        return RedirectResponse(step_url(code, 2, notice="saved"), 303)

    # ------------------------------------------------------------------ step 3: columns and rules
    @app.get("/prices/{code}/step/3", response_class=HTMLResponse)
    def step3(request: Request, code: str):
        user = guard(request)
        svc, o = generic(code)
        recipes = o["recipes"]
        draft = recipes["draft"]
        schema_text = json.dumps(RECIPE_JSON_SCHEMA, ensure_ascii=False, indent=1)
        recipe_text = json.dumps((draft or recipes["active"] or {}).get("body") or o["profile"].parse, ensure_ascii=False, indent=1)
        tested = svc.store.run(draft["tested_run_id"]) if draft and draft.get("tested_run_id") else None
        return render(request, "price_step3.html", user, title=o["profile"].title, step=3, code=code, o=o, p=o["profile"],
                      columns=o["profile"].report_columns(), custom=bool(o["profile"].columns), recipes=recipes, recipe_text=recipe_text,
                      schema_text=schema_text, tested=tested, ai_task=svc.ai_task(code), test_summary=request.query_params.get("tested", ""),
                      preview=(o["latest"] or {}).get("summary", {}).get("preview", []) if o["latest"] else [])

    @app.post("/prices/{code}/step/3")
    async def step3_save(request: Request, code: str):
        user, values = await form(request)
        PriceWizardError, _, _ = errors()
        svc, o = generic(code)
        profile = o["profile"]
        if values.get("custom_columns") != "on" or values.get("action") == "reset":
            columns = None
        else:
            current = [c["key"] for c in profile.report_columns()]
            order = sorted(current, key=lambda key: (int(values.get(f"pos_{key}", "") or 0) if _num(values.get(f"pos_{key}", "").strip())
                                                      else current.index(key) + 1, current.index(key)))
            action = values.get("action", "")
            verb, _, key = action.partition(":")
            if verb in ("up", "down") and key in order:
                i = order.index(key)
                j = i - 1 if verb == "up" else i + 1
                if 0 <= j < len(order):
                    order[i], order[j] = order[j], order[i]
            fields = profile.parse["fields"]
            columns = {"order": [{"key": k, "label": values.get(f"label_{k}", "").strip() or fields[k]["label"],
                                  "hidden": values.get(f"hide_{k}") == "on"} for k in order]}
        try:
            await run_in_threadpool(lambda: svc.update_generic(code, user.id, "мастер: шаг 3, порядок колонок", columns=columns))
        except PriceWizardError as error:
            return page_error(request, str(error))
        if values.get("action", "").startswith(("up:", "down:")) or values.get("action") == "reset":
            return RedirectResponse(step_url(code, 3, notice="saved") + "#columns", 303)
        return RedirectResponse(step_url(code, 4 if values.get("action") == "next" else 3, notice="saved"), 303)

    @app.post("/prices/{code}/recipe/{action}")
    async def recipe_action(request: Request, code: str, action: str):
        user, values = await form(request)
        PriceWizardError, _, ProfileBusy = errors()
        svc = service()
        try:
            if action == "save":
                await run_in_threadpool(svc.save_recipe_draft, code, user.id, values.get("recipe", ""))
                notice = "recipe_saved"
            elif action == "test":
                if values.get("recipe", "").strip():
                    await run_in_threadpool(svc.save_recipe_draft, code, user.id, values["recipe"])
                run = await run_in_threadpool(svc.test_recipe, code, user.id, None)
                return RedirectResponse(step_url(code, 3, notice="recipe_tested", tested=run["id"]) + "#rules", 303)
            elif action == "apply":
                await run_in_threadpool(svc.apply_recipe, code, user.id, (int(values["recipe_id"]) if _num(values.get("recipe_id", "")) else 0))
                notice = "recipe_applied"
            elif action == "rollback":
                await run_in_threadpool(svc.apply_recipe, code, user.id, (int(values["recipe_id"]) if _num(values.get("recipe_id", "")) else 0))
                notice = "recipe_rolled_back"
            elif action == "disable":
                await run_in_threadpool(svc.disable_recipe, code, user.id)
                notice = "recipe_disabled"
            else:
                raise HTTPException(404, "Неизвестное действие")
        except PriceWizardError as error:
            return page_error(request, str(error))
        except ProfileBusy:
            return RedirectResponse(step_url(code, 3, notice="busy") + "#rules", 303)
        return RedirectResponse(step_url(code, 3, notice=notice) + "#rules", 303)

    # ------------------------------------------------------------------ step 4: matching with the site
    @app.get("/prices/{code}/step/4", response_class=HTMLResponse)
    def step4(request: Request, code: str):
        user = guard(request)
        svc, o = generic(code)
        profile = o["profile"]
        info = svc.snapshot_info(profile)
        snapshot = info["snapshot"]
        meta = snapshot.meta if snapshot else None
        product_props = sorted((p for p in (meta.properties if meta else []) if p["iblock"] == 48 and p["active"]), key=lambda p: p["name"].lower())
        offer_props = sorted((p for p in (meta.properties if meta else []) if p["iblock"] == 80 and p["active"]), key=lambda p: p["name"].lower())
        return render(request, "price_step4.html", user, title=profile.title, step=4, code=code, o=o, p=profile, meta=meta,
                      product_props=product_props, offer_props=offer_props, fields=profile.parse["fields"], max_conditions=MAX_CONDITIONS,
                      brands=(meta.brands if meta else []), snapshot=snapshot, snapshot_age=info["age_minutes"], snapshot_covers=info["covers"])

    @app.post("/prices/{code}/step/4")
    async def step4_save(request: Request, code: str):
        user, values = await form(request)
        PriceWizardError, _, _ = errors()
        svc, o = generic(code)
        profile = o["profile"]
        snapshot = svc.snapshot_info(profile)["snapshot"]
        meta = snapshot.meta if snapshot else None

        def prop(spec: str):
            iblock, _, number = spec.partition(":")
            if not (iblock in ("48", "80") and _num(number)):
                return None
            found = meta.property(int(number), int(iblock)) if meta else None
            return {"iblock": int(iblock), "property_id": int(number), "property_code": found["code"] if found else "",
                    "label": found["name"] if found else ""}

        conditions = []
        for i in range(1, MAX_CONDITIONS + 1):
            spec = values.get(f"cond_prop_{i}", "").strip() or ""
            manual = values.get(f"cond_manual_{i}", "").strip()
            if not spec and _num(manual):
                spec = f"{values.get(f'cond_iblock_{i}', '48')}:{manual}"
            field_key = values.get(f"cond_field_{i}", "")
            found = prop(spec) if spec else None
            if found and field_key:
                conditions.append({"field": field_key, **found})
        control = None
        control_prop = prop(values.get("control_prop", "").strip()) if values.get("control_prop", "").strip() else None
        if control_prop and values.get("control_field"):
            control = {"field": values["control_field"], "property_id": control_prop["property_id"],
                       "property_code": control_prop["property_code"], "iblock": control_prop["iblock"]}
        brand = None
        brand_value = values.get("brand_value", "").strip()
        brand_prop = values.get("brand_property_id", "").strip()
        if brand_value and _num(brand_prop):
            label = next((b["name"] for b in (meta.brands if meta else []) if str(b["id"]) == brand_value), values.get("brand_label", "").strip())
            found = meta.property(int(brand_prop), 48) if meta else None
            brand = {"property_id": int(brand_prop), "property_code": found["code"] if found else "BRAND", "value": brand_value, "label": label}
        group = values.get("price_group", "1").strip()
        price = {**profile.price, "catalog_group_id": int(group) if _num(group) else 0,
                 "currency": values.get("currency", profile.price["currency"])}
        export = {"fields": [f for f in ("price", "currency", "id") if f == "price" or values.get(f"export_{f}") == "on"]}
        changes = {"match": {"scope": values.get("scope", "product"), "brand": brand, "conditions": conditions, "control": control},
                   "price": price, "export": export}
        ratio = values.get("min_change_ratio", "").strip().replace(",", ".")
        if ratio:
            changes["min_change_ratio"] = ratio
        try:
            await run_in_threadpool(lambda: svc.update_generic(code, user.id, "мастер: шаг 4, сверка с Битриксом", **changes))
        except PriceWizardError as error:
            return page_error(request, str(error))
        return RedirectResponse(step_url(code, 4, notice="saved"), 303)

    @app.post("/prices/catalog/refresh")
    async def catalog_refresh(request: Request):
        user, values = await form(request)
        PriceWizardError, _, _ = errors()
        code = values.get("code", "").strip() or None
        try:
            await run_in_threadpool(service().refresh_catalog, user.id, code)
        except PriceWizardError as error:
            return page_error(request, str(error))
        except Exception as error:  # noqa: BLE001 - SiteReadError and friends: show the code, never the webhook
            return page_error(request, f"Снимок каталога не прочитан: {getattr(error, 'code', type(error).__name__)}")
        return RedirectResponse(step_url(code, 4, notice="snapshot") if code else "/prices", 303)

    @app.post("/prices/{code}/test")
    async def price_test(request: Request, code: str):
        user, _ = await form(request)
        PriceWizardError, _, ProfileBusy = errors()
        try:
            run = await run_in_threadpool(service().test_run, code, user.id)
        except ProfileBusy:
            return RedirectResponse(step_url(code, 5, notice="busy"), 303)
        except PriceWizardError as error:
            return page_error(request, str(error))
        return RedirectResponse(step_url(code, 5, run=run["id"]), 303)

    # ------------------------------------------------------------------ step 5: result
    @app.get("/prices/{code}/step/5", response_class=HTMLResponse)
    def step5(request: Request, code: str):
        user = guard(request)
        svc, o = generic(code)
        run_id = request.query_params.get("run", "")
        run = svc.store.run(int(run_id)) if _num(run_id) else o["latest"]
        if run and run["profile_id"] != o["row"]["id"]:
            raise HTTPException(404, "Запуск не найден")
        return render(request, "price_generic_run.html", user, title=o["profile"].title, step=5, code=code, o=o, p=o["profile"], wizard=True,
                      **run_view_for(svc, o, run, request))

    @app.post("/prices/{code}/links")
    async def link_save(request: Request, code: str):
        user, values = await form(request)
        PriceWizardError, _, _ = errors()
        target_id = values.get("target_id", "").strip()
        if not _num(target_id):
            return page_error(request, "Укажите ID карточки на сайте числом")
        try:
            await run_in_threadpool(lambda: service().save_link(code, user.id, values.get("key", ""), values.get("kind", "product"), int(target_id)))
        except PriceWizardError as error:
            return page_error(request, str(error))
        return RedirectResponse(step_url(code, 5, notice="link_saved"), 303)

    @app.get("/prices/{code}/links", response_class=HTMLResponse)
    def links_page(request: Request, code: str):
        """Rows of a run that wait for a link, each with the hint by model; one form confirms the chosen ones."""
        user = guard(request)
        svc, o = generic(code)
        if not o["profile"].link_mode:
            raise HTTPException(404, "У этого профиля нет связей кодов")
        run_id = request.query_params.get("run", "")
        data = svc.link_requests(code, int(run_id) if _num(run_id) else None)
        return render(request, "price_links.html", user, title=o["profile"].title, step=5, code=code, o=o, p=o["profile"], wizard=True,
                      saved_count=request.query_params.get("saved", ""), skipped=request.query_params.get("skipped", ""),
                      removed=request.query_params.get("removed", ""), **data)

    @app.post("/prices/{code}/links/confirm")
    async def links_confirm(request: Request, code: str):
        user, values = await form(request)
        PriceWizardError, _, _ = errors()
        run_id = values.get("run_id", "")
        if not _num(run_id):
            return page_error(request, "Не указан запуск")
        keys = [value for name, value in values.items() if name.startswith("pick_")]
        try:
            result = await run_in_threadpool(lambda: service().confirm_hints(code, user.id, int(run_id), keys))
        except PriceWizardError as error:
            return page_error(request, str(error))
        return RedirectResponse(f"/prices/{quote(code)}/links?run={int(run_id)}&saved={result['saved']}&skipped={len(result['skipped'])}", 303)

    @app.post("/prices/{code}/links/remove")
    async def links_remove(request: Request, code: str):
        user, values = await form(request)
        PriceWizardError, _, _ = errors()
        try:
            await run_in_threadpool(lambda: service().remove_link(code, user.id, values.get("key", "")))
        except PriceWizardError as error:
            return page_error(request, str(error))
        return RedirectResponse(f"/prices/{quote(code)}/links?removed=1", 303)

    @app.post("/prices/{code}/confirm")
    async def confirm_profile(request: Request, code: str):
        user, values = await form(request)
        PriceWizardError, _, _ = errors()
        changes = {"draft": values.get("draft") == "on", "kda_profiles_confirmed": values.get("kda_profiles_confirmed") == "on"}
        for name in ("kda_product_profile_id", "kda_offer_profile_id"):
            raw = values.get(name, "").strip()
            changes[name] = int(raw) if _num(raw) else None
        try:
            await run_in_threadpool(lambda: service().update_generic(code, user.id, values.get("reason", "").strip() or "мастер: шаг 5, подтверждение", **changes))
        except PriceWizardError as error:
            return page_error(request, str(error))
        return RedirectResponse(step_url(code, 5, notice="saved"), 303)

    @app.post("/prices/{code}/duplicate")
    async def duplicate(request: Request, code: str):
        user, values = await form(request)
        PriceWizardError, _, _ = errors()
        try:
            row = await run_in_threadpool(lambda: service().duplicate_profile(user.id, code, values.get("title", "")))
        except PriceWizardError as error:
            return page_error(request, str(error))
        return RedirectResponse(step_url(row["code"], 2, notice="duplicated"), 303)

    # ------------------------------------------------------------------ brand-level actions
    @app.post("/prices/brands/{brand_id}/fetch")
    async def brand_fetch(request: Request, brand_id: int):
        user, _ = await form(request)
        PriceWizardError, PriceListError, _ = errors()
        try:
            runs = await run_in_threadpool(service().fetch_brand, brand_id, user.id)
        except (PriceWizardError, PriceListError) as error:
            return page_error(request, str(error))
        bad = [r for r in runs if r.get("status") in ("FETCH_FAILED", "FAILED", "BUSY")]
        return RedirectResponse("/prices?notice=" + ("fetch_problem" if bad or not runs else "fetched"), 303)

    @app.post("/prices/brands/{brand_id}/upload")
    async def brand_upload(request: Request, brand_id: int):
        """One or two files at once; each goes to the profile of the brand that its name fits."""
        user = guard(request)
        require_trusted_origin(request)
        from .prices import multipart_files
        values, files = await multipart_files(request)
        check_csrf(request, values)
        PriceWizardError, PriceListError, _ = errors()
        if not files:
            return page_error(request, "Выберите файл")
        try:
            results = await run_in_threadpool(service().assign_files, user.id, brand_id, files)
        except (PriceWizardError, PriceListError) as error:
            return page_error(request, str(error))
        problems = [f"«{r['filename']}»: {r['error']}" for r in results if r.get("error")]
        if problems:
            return page_error(request, "Не все файлы обработаны. " + " ".join(problems))
        return RedirectResponse("/prices?notice=uploaded", 303)
