"""Serve the explicitly configured Amap browser SDK through a fixed upstream."""

from urllib.parse import quote

import httpx2
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

router = APIRouter()


@router.get("/_AMapService/{path:path}", include_in_schema=False)
async def amap_js_service(path: str, request: Request):
    settings = request.app.state.sessions.settings
    if not settings.amap_js_key or not settings.amap_js_security_code:
        raise HTTPException(404, "高德 JS 安全代理未配置。")
    parts = path.split("/")
    if len(parts) < 2 or parts[0] not in ("v3", "v4", "v5") or any(part in ("", ".", "..") for part in parts):
        raise HTTPException(404, "该地址不是受支持的高德服务路径。")
    provided_key = request.query_params.get("key")
    if provided_key is not None and provided_key != settings.amap_js_key:
        raise HTTPException(403, "高德 JS Key 与当前应用不匹配。")
    upstream = "https://webapi.amap.com" if path == "v4/map/styles" else "https://restapi.amap.com"
    params = [(name, value) for name, value in request.query_params.multi_items()
              if name not in ("key", "jscode")]
    params.extend((("key", settings.amap_js_key), ("jscode", settings.amap_js_security_code)))
    try:
        async with httpx2.AsyncClient(trust_env=not settings.direct, follow_redirects=False, timeout=10) as client:
            response = await client.get(upstream + "/" + quote(path, safe="/"), params=params)
    except httpx2.HTTPError:
        raise HTTPException(502, "高德底图代理暂不可用。") from None
    if response.is_redirect or settings.amap_js_security_code.encode() in response.content:
        raise HTTPException(502, "高德返回了无法使用的响应。")
    return Response(response.content, status_code=response.status_code,
                    media_type=response.headers.get("content-type"), headers={"Cache-Control": "no-store"})
