"""Operator panel routes: User administration under /settings/users.

Moved unchanged from web.create_app; registered there in a fixed order.
"""
from __future__ import annotations

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from ..security import hash_password, verify_password
from ..web import form_values, require_trusted_origin


def register(app, ctx) -> None:
    admin_store = ctx.admin_store
    check_csrf = ctx.check_csrf
    guard = ctx.guard
    login_throttle = ctx.login_throttle
    page_error = ctx.page_error

    @app.post("/settings/users")
    async def create_user_route(request: Request):
        user = guard(request, {"ADMIN"}); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        # Same re-authentication as POST /users: a live admin session alone must
        # not be enough to create another persistent account (review 2026-11-26 B3).
        reauth_key = ("reauth:" + user.username, request.client.host if request.client else "")
        if login_throttle.locked(reauth_key):
            raise HTTPException(429, "Слишком много попыток подтверждения пароля")
        found = admin_store.user_by_username(user.username)
        if not found or found[0].id != user.id or not verify_password(values.get("current_password", ""), found[1]):
            login_throttle.failure(reauth_key)
            raise HTTPException(403, "Текущий пароль неверен")
        login_throttle.reset(reauth_key)
        from ..access_policy import validate_new_password
        try: validate_new_password(values.get("password",""),values.get("password",""))
        except ValueError as error: return page_error(request,str(error))
        try: admin_store.create_user(values.get("username", ""), values.get("display_name", ""), hash_password(values.get("password", "")), values.get("role", "VIEWER"), actor_id=user.id, must_change_password=True)
        except (ValueError, KeyError) as error: return page_error(request, str(error))
        return RedirectResponse("/settings?user_saved=1", 303)

    @app.post("/settings/users/{user_id}/active")
    async def user_active(request: Request, user_id: int):
        user = guard(request, {"ADMIN"}); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        try: admin_store.set_user_active(user_id, values.get("active") == "true", user.id)
        except (ValueError, KeyError) as error: return page_error(request, str(error))
        return RedirectResponse("/settings", 303)

    @app.post("/settings/users/{user_id}/revoke-sessions")
    async def user_revoke_sessions(request: Request, user_id: int):
        user = guard(request, {"ADMIN"}); require_trusted_origin(request); values = await form_values(request); check_csrf(request, values)
        try: admin_store.revoke_sessions(user_id, user.id, "admin")
        except (ValueError, KeyError) as error: return page_error(request, str(error))
        return RedirectResponse("/login" if user_id == user.id else "/settings", 303)
