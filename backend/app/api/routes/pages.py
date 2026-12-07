"""Serve the built React workbench and legacy entry links."""

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, RedirectResponse

FRONTEND = Path(__file__).resolve().parents[4] / "frontend"
FRONTEND_BUILD = FRONTEND / "dist"
router = APIRouter()


@router.get("/", include_in_schema=False)
async def home():
    return FileResponse(FRONTEND_BUILD / "index.html")


@router.get("/copilot", include_in_schema=False)
@router.get("/copilot/", include_in_schema=False)
async def copilot(request: Request):
    query = "?" + request.url.query if request.url.query else ""
    return RedirectResponse("/" + query, status_code=307)
