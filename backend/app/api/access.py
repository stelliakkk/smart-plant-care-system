"""Authenticate API, images and WebSockets at their shared ASGI boundary."""
import hashlib
import hmac
import time
from starlette.datastructures import MutableHeaders

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse

from app.core.access import credentials
from app.config import settings

router = APIRouter()
COOKIE = "plant_session"
LIFETIME = 8 * 3600

def token_role(token):
    for role in ("operator", "viewer"):
        if hmac.compare_digest(token.encode(), credentials()[role].encode()):
            return role
    return None

def signature(role, expires):
    return hmac.new(credentials()[role].encode(), f"session:{role}:{expires}".encode(),
                    hashlib.sha256).hexdigest()

def session_role(cookie):
    parts = cookie.split(".")
    if len(parts) != 3:
        return None
    role, expires, mac = parts
    if role not in ("operator", "viewer") or not expires.isascii() or not expires.isdigit() or len(expires) > 12:
        return None
    if int(expires) > time.time() and hmac.compare_digest(mac.encode(), signature(role, expires).encode()):
        return role
    return None

class Login(BaseModel):
    token: str = Field(min_length=1, max_length=256)

@router.post("/api/session")
def login(body: Login, request: Request, response: Response):
    role = token_role(body.token)
    if not role:
        raise HTTPException(401, "访问密钥无效")
    expires = str(int(time.time()) + LIFETIME)
    response.set_cookie(COOKIE, f"{role}.{expires}.{signature(role, expires)}", max_age=LIFETIME,
                        httponly=True, samesite="strict", secure=request.url.scheme == "https")
    response.headers["Cache-Control"] = "no-store"
    return {"role": role}

@router.get("/api/session")
def current_session(request: Request):
    return {"role": request.state.role}

@router.delete("/api/session")
def logout(response: Response):
    response.delete_cookie(COOKIE, path="/", samesite="strict")
    return {"logged_out": True}


class AccessMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        conn = HTTPConnection(scope)
        method = scope.get("method", "GET")
        login_request = method == "POST" and scope["path"] == "/api/session"
        auth = conn.headers.get("authorization", "")
        bearer = auth.startswith("Bearer ")
        role = token_role(auth[7:]) if bearer else session_role(conn.cookies.get(COOKIE, ""))
        write = method not in ("GET", "HEAD", "OPTIONS")
        origin = conn.headers.get("origin")
        trusted_origins = settings.cors_origin_list if kind == "websocket" else ()
        if kind == "websocket" and origin and origin not in trusted_origins and origin not in (
                "https://" + conn.headers.get("host", ""), "http://" + conn.headers.get("host", "")):
            status = 403
        elif write and not bearer and conn.headers.get("x-plant-request") != "1":
            status = 403
        elif login_request:
            status = 0
        elif not role:
            status = 401
        elif write and role != "operator" and not (method == "DELETE" and scope["path"] == "/api/session"):
            status = 403
        else:
            status = 0
        if status:
            if kind == "websocket":
                return await send({"type":"websocket.close", "code":1008})
            return await JSONResponse({"detail":"请登录" if status == 401 else "权限不足"},
                                      status_code=status, headers={"Cache-Control":"no-store"})(scope, receive, send)
        scope.setdefault("state", {})["role"] = role
        async def private_response(event):
            if event["type"] == "http.response.start":
                MutableHeaders(scope=event)["Cache-Control"] = "private, no-store"
            await send(event)
        await self.app(scope, receive, private_response)
