"""Local upload demo. Run from backend with the project's Python environment."""

import io
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from PIL import Image, ImageOps, UnidentifiedImageError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.config import settings
from app.services.vision_service import analyze_image

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
MAX_BYTES = 8 * 1024 * 1024


@app.get("/")
def index():
    return FileResponse(Path(__file__).with_name("vision_demo.html"))


@app.get("/config")
def config():
    return {"model": settings.deepseek_model, "configured": bool(settings.deepseek_api_key.strip())}


def analyze_upload(content: bytes):
    try:
        with Image.open(io.BytesIO(content), formats=("JPEG", "PNG", "WEBP")) as image:
            if image.width * image.height > 24_000_000:
                raise ValueError("图片尺寸超过 2400 万像素")
            image = ImageOps.exif_transpose(image).convert("RGB")
            image.thumbnail((2048, 2048))
            jpeg = io.BytesIO()
            image.save(jpeg, format="JPEG", quality=94)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise HTTPException(400, "请选择有效的 JPEG、PNG 或 WebP 图片，且不超过 2400 万像素") from exc

    with TemporaryDirectory(prefix="plant-vision-demo-") as folder:
        path = Path(folder) / "upload.jpg"
        path.write_bytes(jpeg.getvalue())
        try:
            return analyze_image(path, retry_format=True)
        except httpx.TimeoutException as exc:
            raise HTTPException(504, "DeepSeek 响应超时，请稍后重试") from exc
        except httpx.RequestError as exc:
            raise HTTPException(502, "无法连接 DeepSeek，请检查网络") from exc
        except RuntimeError as exc:
            raise HTTPException(502, str(exc)) from exc


@app.post("/analyze")
async def analyze(request: Request):
    if request.headers.get("X-Plant-Demo") != "1":
        raise HTTPException(403, "请从本地测试页上传")
    if not settings.deepseek_api_key.strip():
        raise HTTPException(503, "请在 backend/.env 配置 DeepSeek API Key")
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > MAX_BYTES:
            raise HTTPException(413, "图片超过 8 MB")
        content.extend(chunk)
    result = await run_in_threadpool(analyze_upload, bytes(content))
    return {"model": settings.deepseek_model, "result": result.model_dump()}
