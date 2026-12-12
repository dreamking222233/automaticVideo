from __future__ import annotations

import mimetypes
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field

from .. import store
from ..providers import cos_store
from .errors import ServiceException
from .service import IMAGE_LIMIT, MEDIA_LIMIT, MIN_FREE, service

router = APIRouter(prefix="/api/tools", tags=["工具集"])


class LinkInput(BaseModel):
    text: str = Field(min_length=1, max_length=5000)


@router.get("/capabilities")
def capabilities():
    return service.capabilities()


@router.get("/tasks")
def tasks():
    return service.list()


@router.get("/tasks/{task_id}")
def detail(task_id: str):
    return service.view(service.get(task_id))


@router.post("/links", status_code=201)
def submit_link(body: LinkInput):
    return service.submit_link(body.text)


@router.post("/uploads", status_code=201)
async def upload(request: Request, kind: str, filename: str, action: str = "transcribe"):
    # 原始文件流避免 multipart 在应用限量前将完整大文件写入临时目录。
    task = await run_in_threadpool(service.reserve, kind, action, filename)
    size = 0
    limit = IMAGE_LIMIT if kind == "image" else MEDIA_LIMIT
    try:
        length = request.headers.get("content-length", "")
        if length.isdigit() and int(length) > limit:
            raise ServiceException("文件超过上传体积上限", 413)
        path = service.directory(task["id"]) / task["source_name"]
        with path.open("wb") as output:
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    raise ServiceException("文件超过上传体积上限", 413)
                if store.disk_free() < MIN_FREE:
                    raise ServiceException("服务器可用空间不足", 507)
                await run_in_threadpool(output.write, chunk)
        return await run_in_threadpool(service.finish_upload, task, size)
    except BaseException:
        service.abort_upload(task["id"])
        raise


@router.post("/tasks/{task_id}/retry")
def retry(task_id: str):
    return service.retry(task_id)


@router.delete("/tasks/{task_id}")
def delete(task_id: str):
    service.delete(task_id)
    return {"ok": True}


class LeasedFileResponse(FileResponse):
    def __init__(self, task_id: str, *args, **kwargs):
        self.task_id = task_id
        super().__init__(*args, **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            service.release_file(self.task_id)


@router.get("/tasks/{task_id}/files/{kind}")
def file(task_id: str, kind: str, download: bool = False):
    path, name = service.acquire_file(task_id, kind)
    media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    if cos_store.enabled():
        try:
            key = cos_store.has_file(path.parent, path.name)
            ttl = cos_store.remaining(path.parent, path.name, 3600)
            if not key or not ttl:
                raise ServiceException("文件已过期", 410)
            disposition = "attachment" if download else "inline"
            params = {"response-content-type": media_type,
                      "response-content-disposition": f"{disposition}; filename*=UTF-8''{quote(name, safe='')}"}
            url = cos_store.presign_url("GET", key, params, expires=ttl, custom_host=cos_store.browser_download_host())
            return RedirectResponse(url, status_code=302, headers={"Cache-Control": "private, no-store"})
        finally:
            service.release_file(task_id)
    return LeasedFileResponse(task_id, path, media_type=media_type,
                              filename=name, content_disposition_type="attachment" if download else "inline")
