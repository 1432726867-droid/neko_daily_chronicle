"""章节图片的纯逻辑层：目录、缩略图、base64、推送 part。

从插件入口 ``__init__.py`` 拆出来的图片层，全部是「给路径/给根目录就能算」的函数：
不持有插件状态、不依赖宿主 SDK。档案相关的目录选择由调用方算好根目录再传进来
（``images_root`` 只负责拼路径并建目录）。

入口模块保留同名薄壳方法（``_image_items`` / ``_ensure_thumb`` …），``routers/images.py``
里的 ``self.main_plugin._image_xxx`` 调用点因此一行都不用改。
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import os
import re
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from . import archive as archive_mod

#: 章节图片：存在插件可写静态目录的 images/<日期>/ 下，
#: 由宿主静态服务按 /plugin/<id>/ui/images/... 直接返回，浏览页不用走 base64。
IMAGE_DIR_NAME = "images"
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
#: 单张图片上限（解码后字节数）。再大就走 /runs 传参不划算。
IMAGE_MAX_BYTES = 25 * 1024 * 1024
#: 浏览页「相册合集」一次最多返回多少张（只回元信息，不回图片本体）。
IMAGE_LIST_LIMIT = 1000
#: 图片记忆最多允许的字数。
IMAGE_MEMORY_MAX_CHARS = 2000
#: 推送给猫娘时，单张图直接走 base64 的上限；超过就改发缩略图，避免消息过大。
#: 宿主的 push_message 对 inline 图片有硬上限（2026-12-19 实测 524061B payload，
#: base64 约 1.33 倍 → 原图最多 ~390KB）；以前写 6MB 时 3~4MB 的 PNG 会被宿主
#: 以 payload_too_large 拒收。这里留余量按 260KB 算，超过就走缩略图/压缩。
PUSH_IMAGE_MAX_BYTES = 260 * 1024
#: 相册预览用的缩略图：放在 ``images/<日期>/thumbs/``，长边不超过 480px。
THUMB_DIR_NAME = "thumbs"
THUMB_MAX_SIDE = 480
THUMB_QUALITY = 82
#: Pillow 惰性导入 + 失败缓存（宿主没装也不影响原图浏览）。
_PIL_CACHE: dict[str, Any] = {"checked": False}


def pil_modules() -> tuple[Any, Any]:
    """惰性导入 Pillow；失败后缓存结果，避免反复 import。"""

    if not _PIL_CACHE["checked"]:
        _PIL_CACHE["checked"] = True
        try:
            from PIL import Image, ImageOps

            _PIL_CACHE.update(ok=True, image=Image, ops=ImageOps)
        except Exception as exc:  # noqa: BLE001 - 没装 Pillow 也要能浏览原图
            _PIL_CACHE.update(ok=False, error=str(exc))
    if _PIL_CACHE.get("ok"):
        return _PIL_CACHE["image"], _PIL_CACHE["ops"]
    return None, None


def images_root(static_ui_dir: Path, archive: str = "", default_archive: str = "") -> Path:
    """算出**某个档案**的图片目录并确保存在。

    默认档案沿用旧的 ``static_ui/images/``（历史图片零迁移），其它角色落在
    ``static_ui/images/characters/<安全名>/``，各看各的相册。
    """

    root = Path(static_ui_dir) / IMAGE_DIR_NAME
    if archive and archive != default_archive:
        root = root / archive_mod.ARCHIVE_DIR_NAME / archive_mod.safe_name(archive)
    root.mkdir(parents=True, exist_ok=True)
    return root


def image_ext(filename: str, mime: str = "") -> str:
    """从文件名/MIME 里认出图片扩展名；不支持时返回空串。"""

    ext = Path(str(filename or "")).suffix.lower()
    if ext == ".jpe":
        ext = ".jpg"
    if ext in IMAGE_EXTS:
        return ext
    mime = str(mime or "").lower()
    mapping = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "image/bmp": ".bmp",
    }
    return mapping.get(mime, "")


def decode_image_payload(data: str) -> tuple[bytes, str]:
    """把 data URL 或纯 base64 解成 ``(字节, MIME)``；失败返回 ``(b"", "")``。"""

    raw = str(data or "").strip()
    if not raw:
        return b"", ""
    mime = ""
    if raw.startswith("data:"):
        header, _, raw = raw.partition(",")
        match = re.match(r"data:([^;,]+)", header)
        if match:
            mime = match.group(1).strip().lower()
    try:
        binary = base64.b64decode(raw, validate=False)
    except (ValueError, binascii.Error):
        return b"", ""
    return binary, mime


def atomic_write_bytes(path: Path, binary: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with open(temp, "wb") as handle:
        handle.write(binary)
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except OSError:
            pass
    os.replace(temp, path)


def thumb_path(image_path: Path) -> Path:
    return image_path.parent / THUMB_DIR_NAME / (image_path.stem + ".jpg")


def thumb_url(plugin_id: str, day: str, thumb: Path) -> str:
    return (
        f"/plugin/{plugin_id}/ui/{IMAGE_DIR_NAME}/{day}/"
        f"{THUMB_DIR_NAME}/{thumb.name}"
    )


def ensure_thumb(image_path: Path, *, logger: Any = None) -> Path | None:
    """生成（或复用）预览缩略图；Pillow 不可用或图片损坏时返回 ``None``。"""

    try:
        thumb = thumb_path(image_path)
        if thumb.is_file() and thumb.stat().st_mtime >= image_path.stat().st_mtime:
            return thumb
    except OSError:
        return None
    image_module, ops_module = pil_modules()
    if image_module is None:
        return None
    try:
        with image_module.open(image_path) as source:
            frame = ops_module.exif_transpose(source)
            if frame.mode == "L":
                frame = frame.convert("RGB")
            elif frame.mode not in ("RGB",):
                rgba = frame.convert("RGBA")
                backdrop = image_module.new("RGB", rgba.size, (255, 255, 255))
                backdrop.paste(rgba, mask=rgba.split()[-1])
                frame = backdrop
            frame.thumbnail((THUMB_MAX_SIDE, THUMB_MAX_SIDE))
            thumb.parent.mkdir(parents=True, exist_ok=True)
            temp = thumb.with_name(thumb.name + ".tmp")
            frame.save(
                temp,
                format="JPEG",
                quality=THUMB_QUALITY,
                optimize=True,
                progressive=True,
            )
        os.replace(temp, thumb)
        return thumb
    except Exception as exc:  # noqa: BLE001 - 缩略图失败就回退到原图
        if logger is not None:
            logger.warning("生成缩略图失败：{}（{}）", image_path.name, exc)
        return None


def list_images(
    root: Path | None, day: str = "", *, limit: int = 0, plugin_id: str = ""
) -> list[dict]:
    """列出某天（``day`` 为空则全部日期）的图片元信息，按时间倒序。"""

    if root is None or not root.is_dir():
        return []
    if day:
        directories = [root / day]
    else:
        try:
            directories = sorted(
                (path for path in root.iterdir() if path.is_dir()),
                key=lambda path: path.name,
                reverse=True,
            )
        except OSError:
            return []
    items: list[dict] = []
    for directory in directories:
        if not directory.is_dir():
            continue
        try:
            files = list(directory.iterdir())
        except OSError:
            continue
        for path in files:
            if not path.is_file() or path.suffix.lower() not in IMAGE_EXTS:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            items.append(
                {
                    "date": directory.name,
                    "filename": path.name,
                    "url": f"/plugin/{plugin_id}/ui/{IMAGE_DIR_NAME}/{directory.name}/{path.name}",
                    "size": stat.st_size,
                    "created_at": stat.st_mtime,
                }
            )
    items.sort(key=lambda item: (item["date"], item["created_at"]), reverse=True)
    # 同一天内的序号（1 起）：按列表顺序编号，与此列表的展示顺序、叙白「第 N 张」口径一致。
    counters: dict[str, int] = {}
    for item in items:
        date_key = item["date"]
        counters[date_key] = counters.get(date_key, 0) + 1
        item["index"] = counters[date_key]
    if limit and limit > 0:
        items = items[: int(limit)]
    # 列表只回元信息：缩略图由前端按"是否进入视口"逐张调用 get_image_thumb 懒加载，
    # 避免一次把上百张 base64 塞进 /runs/export 的响应里。
    for item in items:
        path = root / item["date"] / item["filename"]
        item["thumb_url"] = ""  # 由前端懒加载后填到 <img>
        item["url"] = ""  # 原图走 get_image_data entry 按需拉取
        item["memory"] = read_image_memory(path)
    return items


def path_to_data_url(path: Path | None) -> str:
    """把本地图片文件读成 ``data:image/...;base64,...``；失败返回空串。"""

    if path is None:
        return ""
    try:
        if not path.is_file():
            return ""
        raw = path.read_bytes()
    except OSError:
        return ""
    if not raw:
        return ""
    suffix = path.suffix.lower().lstrip(".")
    if suffix == "jpg":
        suffix = "jpeg"
    if suffix not in ("png", "jpeg", "gif", "webp", "bmp"):
        suffix = "jpeg"
    try:
        encoded = base64.b64encode(raw).decode("ascii")
    except Exception:  # noqa: BLE001
        return ""
    return f"data:image/{suffix};base64,{encoded}"


def count_images(
    root: Path | None, day: str, cache: OrderedDict | None = None, *, cache_limit: int = 256
) -> int:
    """某天保存的图片数量（没有就是 0）；按目录 mtime 缓存。"""

    if root is None or not day:
        return 0
    directory = root / day
    if not directory.is_dir():
        return 0
    key = str(directory)
    try:
        stamp = directory.stat().st_mtime_ns
    except OSError:
        return 0
    if cache is not None:
        hit = cache.get(key)
        if hit is not None and hit[0] == stamp:
            cache.move_to_end(key)
            return hit[1]
    try:
        count = sum(
            1
            for path in directory.iterdir()
            if path.is_file() and path.suffix.lower() in IMAGE_EXTS
        )
    except OSError:
        return 0
    if cache is not None:
        cache[key] = (stamp, count)
        while len(cache) > cache_limit:
            cache.popitem(last=False)
    return count


def resolve_image_file(root: Path | None, day: str, filename: str) -> Path | None:
    """把「日期 + 文件名」安全地解析成图片路径；非法或不存在返回 ``None``。"""

    raw_name = str(filename or "")
    name = Path(raw_name).name
    if (
        root is None
        or not day
        or not name
        or name != raw_name
        or name.startswith(".")
        or Path(name).suffix.lower() not in IMAGE_EXTS
    ):
        return None
    try:
        path = root / day / name
        if root.resolve() not in path.resolve().parents:
            return None
    except OSError:
        return None
    return path if path.is_file() else None


def image_memory_path(image_path: Path) -> Path:
    return image_path.with_name(image_path.name + ".memory.json")


def read_image_memory(image_path: Path) -> str:
    """读图片旁边的记忆文字；没有或损坏返回 ``""``。"""

    sidecar = image_memory_path(image_path)
    try:
        data = json.loads(sidecar.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return ""
    if isinstance(data, dict):
        return str(data.get("text") or "").strip()
    return ""


def write_image_memory(image_path: Path, text: str) -> None:
    """写/清除图片记忆（空文本即删除记忆文件）。"""

    sidecar = image_memory_path(image_path)
    if not text:
        try:
            sidecar.unlink(missing_ok=True)
        except OSError:
            pass
        return
    payload = json.dumps(
        {"text": text, "updated_at": int(time.time())}, ensure_ascii=False
    )
    temp = sidecar.with_name(sidecar.name + ".tmp")
    temp.write_text(payload, encoding="utf-8")
    os.replace(temp, sidecar)


def delete_image_files(image_path: Path) -> None:
    """删除原图、缩略图和图片记忆。"""

    for target in (
        image_path,
        thumb_path(image_path),
        image_memory_path(image_path),
    ):
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass


def image_push_part(image_path: Path, *, logger: Any = None) -> dict | None:
    """把图片读成 push_message 的 image part；太大时改发缩略图（仍太大就再压小）。"""

    target = image_path
    try:
        if image_path.stat().st_size > PUSH_IMAGE_MAX_BYTES:
            thumb = ensure_thumb(image_path, logger=logger)
            if thumb is not None:
                target = thumb
        data = target.read_bytes()
    except OSError:
        return None
    mime = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".bmp": "image/bmp",
    }.get(target.suffix.lower(), "image/jpeg")
    if len(data) > PUSH_IMAGE_MAX_BYTES:
        shrunk = shrink_image_bytes(target, logger=logger)
        if shrunk is not None:
            return {"type": "image", "data": shrunk, "mime": "image/jpeg"}
        if logger is not None:
            logger.warning(
                "图片 {} 超过推送上限（{} 字节 > {}），宿主可能拒收",
                target.name, len(data), PUSH_IMAGE_MAX_BYTES,
            )
    return {"type": "image", "data": data, "mime": mime}


def shrink_image_bytes(path: Path, *, logger: Any = None) -> bytes | None:
    """用 Pillow 把图片压成足够小的 JPEG 字节（宿主 inline 上限内）；失败返回 ``None``。"""

    image_module, ops_module = pil_modules()
    if image_module is None:
        return None
    try:
        with image_module.open(path) as source:
            frame = ops_module.exif_transpose(source)
            if frame.mode != "RGB":
                frame = frame.convert("RGB")
            for side, quality in ((360, 72), (240, 60), (160, 50)):
                copy = frame.copy()
                copy.thumbnail((side, side))
                buffer = io.BytesIO()
                copy.save(buffer, format="JPEG", quality=quality, optimize=True)
                data = buffer.getvalue()
                if len(data) <= PUSH_IMAGE_MAX_BYTES:
                    return data
    except Exception as exc:  # noqa: BLE001 - 压缩失败就退回原图字节
        if logger is not None:
            logger.warning("压缩图片失败：{}（{}）", path.name, exc)
    return None


def compress_to_jpeg_data_url(path: Path, max_side: int = 1920, quality: int = 85) -> str:
    """用 Pillow 把图片转成 JPEG data URL（最长边 max_side）；失败返回空串。"""

    try:
        from PIL import Image  # type: ignore
    except Exception:
        return ""
    try:
        with Image.open(path) as img:
            # EXIF 方向
            try:
                from PIL import ImageOps  # type: ignore
                img = ImageOps.exif_transpose(img)
            except Exception:
                pass
            # 缩放到最长边 max_side
            w, h = img.size
            scale = min(1.0, max_side / max(w, h))
            if scale < 1.0:
                img = img.resize((int(w * scale), int(h * scale)))
            # RGBA → RGB 白底
            if img.mode in ("RGBA", "P", "LA"):
                img = img.convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            raw = buf.getvalue()
    except Exception:
        return ""
    if not raw:
        return ""
    encoded = base64.b64encode(raw).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"
