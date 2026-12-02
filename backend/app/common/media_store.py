"""媒体存储抽象：本地磁盘 / 对象存储（S3 兼容）。

**为什么要抽象**

海报与视频目前落 `data/media/`（本地盘），带来两个问题：

1. **多实例读不到**：请求落到 B 机器，图片在 A 机器的磁盘上 → 404；
2. **容器重启即失**：除非挂持久卷，否则重建容器素材全没。

所以把「存哪」抽出来：业务代码只说「把这个文件发布出去，给我一个可访问 URL」，
具体是本地 `/media/...` 还是对象存储的预签名 URL，由 `MEDIA_BACKEND` 决定。

**两个后端**

- `local`（默认）：文件留在 `data/media/`，返回 `/media/<key>`；行为与改造前完全一致，
  所以默认部署不受影响。
- `s3`（S3 兼容：AWS S3 / 阿里云 OSS / MinIO）：上传到桶，返回**预签名 URL**（默认 1 小时）。
  用预签名而不是公共读，是因为素材属于商家资产，不该公开可猜。

**为什么用 boto3 而不是各云 SDK**

OSS/MinIO 都兼容 S3 协议，一套 `boto3` 覆盖三种部署；换成具体云 SDK 会把代码绑死。

**边界**：不做 CDN 刷新、不做分片上传（素材最大几十 MB）、不做生命周期管理 ——
这些属于基础设施层，写在这里只会变成半成品。
"""
from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import Any, Optional, Protocol

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parents[3]


def _media_root() -> Path:
    """媒体根目录。

    **必须与生成器/静态托管用同一个根**：`image_generator.OUTPUT_DIR` 写的是
    相对路径 `data/media/images`，运行目录是 `backend/`，所以文件实际落在
    `backend/data/media/`；`app.mount("/media", StaticFiles("data/media"))` 同理。
    如果这里固定成仓库根下的 `data/media`，本地后端会把文件"发布"到另一个目录，
    于是 URL 404（踩过）。
    """
    rel = Path("data") / "media"
    return rel if rel.parent.exists() else _ROOT / "data" / "media"


MEDIA_DIR = _media_root()


class MediaStore(Protocol):
    """媒体存储接口。`key` 形如 `images/xxx.png`（相对 media 根）。"""

    name: str

    def publish(self, local_path: str | Path, key: str) -> str: ...

    def url_for(self, key: str) -> str: ...

    def exists(self, key: str) -> bool: ...

    def delete(self, key: str) -> bool: ...


class LocalMediaStore:
    """本地磁盘（默认）。返回 `/media/<key>`，由 FastAPI 的 StaticFiles 托管。"""

    name = "local"

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root or MEDIA_DIR)

    def publish(self, local_path: str | Path, key: str) -> str:
        src = Path(local_path)
        dst = self.root / key
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.resolve() != dst.resolve():
            shutil.copyfile(src, dst)
        return self.url_for(key)

    def url_for(self, key: str) -> str:
        return f"/media/{key.lstrip('/')}"

    def exists(self, key: str) -> bool:
        return (self.root / key).exists()

    def delete(self, key: str) -> bool:
        p = self.root / key
        if not p.exists():
            return False
        p.unlink()
        return True


class S3MediaStore:
    """S3 兼容对象存储（AWS S3 / 阿里云 OSS / MinIO）。

    `client` 可注入：测试用假 client 验证「上传参数与预签名调用」，
    不必真的连对象存储 —— 这类适配层的 bug 基本都在参数上（ContentType、
    ACL、Key 前缀），用假 client 就能测到位。
    """

    name = "s3"

    def __init__(self, bucket: str, prefix: str = "", client: Optional[Any] = None,
                 expires: int = 3600, endpoint: str = "", region: str = "") -> None:
        if not bucket:
            raise ValueError("MEDIA_S3_BUCKET 不能为空")
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.expires = int(expires)
        self._client = client
        self._endpoint = endpoint
        self._region = region

    @property
    def client(self):
        if self._client is None:
            import boto3

            kwargs: dict[str, Any] = {}
            if self._endpoint:
                kwargs["endpoint_url"] = self._endpoint      # MinIO / OSS 自定义域名
            if self._region:
                kwargs["region_name"] = self._region
            self._client = boto3.client("s3", **kwargs)
        return self._client

    def _full_key(self, key: str) -> str:
        key = key.lstrip("/")
        return f"{self.prefix}/{key}" if self.prefix else key

    def publish(self, local_path: str | Path, key: str) -> str:
        src = Path(local_path)
        if not src.exists():
            raise FileNotFoundError(f"待上传文件不存在：{src}")
        full = self._full_key(key)
        content_type = _guess_content_type(full)
        with open(src, "rb") as f:
            self.client.put_object(
                Bucket=self.bucket, Key=full, Body=f.read(), ContentType=content_type,
            )
        logger.info("媒体已上传：s3://%s/%s（%s）", self.bucket, full, content_type)
        return self.url_for(key)

    def url_for(self, key: str) -> str:
        return self.client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": self._full_key(key)},
            ExpiresIn=self.expires,
        )

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=self._full_key(key))
            return True
        except Exception:  # noqa: BLE001
            return False

    def delete(self, key: str) -> bool:
        try:
            self.client.delete_object(Bucket=self.bucket, Key=self._full_key(key))
            return True
        except Exception:  # noqa: BLE001
            return False


_MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif",
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
}


def _guess_content_type(key: str) -> str:
    return _MIME.get(Path(key).suffix.lower(), "application/octet-stream")


_STORE: Optional[MediaStore] = None


def backend_name() -> str:
    return (os.getenv("MEDIA_BACKEND", "local") or "local").strip().lower()


def get_media_store(force: bool = False) -> MediaStore:
    """取当前媒体存储（进程内缓存）。"""
    global _STORE
    if _STORE is not None and not force:
        return _STORE

    name = backend_name()
    if name in ("s3", "oss", "minio"):
        _STORE = S3MediaStore(
            bucket=os.getenv("MEDIA_S3_BUCKET", ""),
            prefix=os.getenv("MEDIA_S3_PREFIX", ""),
            expires=int(os.getenv("MEDIA_S3_EXPIRES", "3600")),
            endpoint=os.getenv("MEDIA_S3_ENDPOINT", ""),
            region=os.getenv("MEDIA_S3_REGION", ""),
        )
    else:
        if name not in ("local", ""):
            logger.warning("未知的 MEDIA_BACKEND=%s，回退 local", name)
        _STORE = LocalMediaStore()
    logger.info("媒体存储后端：%s", _STORE.name)
    return _STORE


def reset_store(store: Optional[MediaStore] = None) -> None:
    """替换/清空单例（测试用）。"""
    global _STORE
    _STORE = store


def describe() -> dict[str, Any]:
    """当前媒体存储配置（健康检查/系统中心展示用，不含密钥）。"""
    name = backend_name()
    if name in ("s3", "oss", "minio"):
        return {
            "backend": "s3",
            "bucket": os.getenv("MEDIA_S3_BUCKET", ""),
            "prefix": os.getenv("MEDIA_S3_PREFIX", ""),
            "endpoint": os.getenv("MEDIA_S3_ENDPOINT", "") or "aws",
            "presign_seconds": int(os.getenv("MEDIA_S3_EXPIRES", "3600")),
        }
    # MEDIA_DIR 可能是相对路径（运行目录是 backend/ 时），直接 relative_to 会抛
    # ValueError；这里只在能相对化时相对化，否则原样给出
    try:
        root = str(MEDIA_DIR.relative_to(_ROOT))
    except ValueError:
        root = str(MEDIA_DIR)
    return {"backend": "local", "root": root}


__all__ = [
    "MediaStore", "LocalMediaStore", "S3MediaStore",
    "get_media_store", "reset_store", "backend_name", "describe", "MEDIA_DIR",
]
