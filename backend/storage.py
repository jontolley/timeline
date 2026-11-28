import os
from contextlib import asynccontextmanager

import aioboto3
import botocore.session
from botocore.exceptions import ClientError

R2_ACCOUNT_ID = os.getenv("R2_ACCOUNT_ID")
R2_ACCESS_KEY_ID = os.getenv("R2_ACCESS_KEY_ID")
R2_SECRET_ACCESS_KEY = os.getenv("R2_SECRET_ACCESS_KEY")
R2_BUCKET = os.getenv("R2_BUCKET")

R2_ENDPOINT = (
    f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com" if R2_ACCOUNT_ID else None
)

ALLOWED_IMAGE_TYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
}

ALLOWED_VIDEO_TYPES = {
    "video/mp4",
    "video/quicktime",  # .mov
}

ALLOWED_AUDIO_TYPES = {
    "audio/mpeg",  # .mp3
    "audio/mp4",   # .m4a
}

ALLOWED_DOCUMENT_TYPES = {
    "application/pdf",
}

ALLOWED_MEDIA_TYPES = (
    ALLOWED_IMAGE_TYPES
    | ALLOWED_VIDEO_TYPES
    | ALLOWED_AUDIO_TYPES
    | ALLOWED_DOCUMENT_TYPES
)

EXT_FOR_TYPE = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "video/mp4": "mp4",
    "video/quicktime": "mov",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
    "application/pdf": "pdf",
}

# Maps MIME type → MediaKind value (kept here so frontend/backend agree).
KIND_FOR_TYPE = {
    **{t: "photo" for t in ALLOWED_IMAGE_TYPES},
    **{t: "video" for t in ALLOWED_VIDEO_TYPES},
    **{t: "audio" for t in ALLOWED_AUDIO_TYPES},
    **{t: "pdf" for t in ALLOWED_DOCUMENT_TYPES},
}

_session = aioboto3.Session()


def is_configured() -> bool:
    return all([R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET])


@asynccontextmanager
async def _client():
    if not is_configured():
        raise RuntimeError("R2 storage is not configured (missing R2_* env vars)")
    async with _session.client(
        "s3",
        endpoint_url=R2_ENDPOINT,
        aws_access_key_id=R2_ACCESS_KEY_ID,
        aws_secret_access_key=R2_SECRET_ACCESS_KEY,
        region_name="auto",
    ) as client:
        yield client


_signer = None


def _signing_client():
    """One long-lived client for presigning. Signing is a local HMAC with no
    network I/O, but building a client is not — creating one per URL made
    serializing a page of events (two URLs per media item) cost ~25x more
    than the signing itself."""
    global _signer
    if _signer is None:
        if not is_configured():
            raise RuntimeError("R2 storage is not configured (missing R2_* env vars)")
        _signer = botocore.session.get_session().create_client(
            "s3",
            endpoint_url=R2_ENDPOINT,
            aws_access_key_id=R2_ACCESS_KEY_ID,
            aws_secret_access_key=R2_SECRET_ACCESS_KEY,
            region_name="auto",
        )
    return _signer


async def presign_put(key: str, content_type: str, expires: int = 300) -> str:
    return _signing_client().generate_presigned_url(
        "put_object",
        Params={"Bucket": R2_BUCKET, "Key": key, "ContentType": content_type},
        ExpiresIn=expires,
    )


async def presign_get(key: str, expires: int = 3600) -> str:
    return _signing_client().generate_presigned_url(
        "get_object",
        Params={"Bucket": R2_BUCKET, "Key": key},
        ExpiresIn=expires,
    )


async def object_exists(key: str) -> bool:
    async with _client() as c:
        try:
            await c.head_object(Bucket=R2_BUCKET, Key=key)
            return True
        except ClientError:
            return False


async def get_object(key: str) -> bytes:
    async with _client() as c:
        resp = await c.get_object(Bucket=R2_BUCKET, Key=key)
        async with resp["Body"] as body:
            return await body.read()


async def delete_object(key: str) -> None:
    async with _client() as c:
        await c.delete_object(Bucket=R2_BUCKET, Key=key)
