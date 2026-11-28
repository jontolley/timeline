"""Automatic focus points for cover-cropped photos (and video posters).

For each photo / video-poster media item we store:

  focus: {x, y, source, aspect}   where a cover crop should aim, 0–1
                          fractions of width / height. source ∈ {"face",
                          "saliency", "none"}; aspect = displayed width / height
  faces: [{x, y, w, h, score}]   every detected face, top-left + size as 0–1
                          fractions. Kept for future face recognition.

Detection runs entirely on the backend (no paid AI service):

  * Faces — OpenCV's YuNet detector (models_cv/face_detection_yunet_2023mar.onnx,
    from opencv_zoo, MIT). The focus point is the centre of the box around all
    the prominent faces (clients centre that point in the crop).
  * No faces — spectral-residual saliency (Hou & Zhang 2007), implemented with
    numpy so we don't need opencv-contrib. Focus = weighted centroid of the
    most salient region.

`run_worker()` is a background loop (started from main.py's background
startup) that fills in every photo / video item missing `focus`. That single
sweep is both the one-off backfill for old photos and the path for new
uploads: create / attach / import call `wake()` so new items are picked up
within a second or two. Idempotent — items with a focus are skipped, and an
unreadable image is stored as source "none" so it isn't retried forever.
"""

import asyncio
import io
import os
import time

import cv2
import numpy as np
from PIL import Image, ImageOps

try:  # HEIC / HEIF support for Pillow (already a dependency)
    from pillow_heif import register_heif_opener

    register_heif_opener()
except Exception:  # pragma: no cover
    pass

_MODEL_PATH = os.path.join(os.path.dirname(__file__), "models_cv", "face_detection_yunet_2023mar.onnx")

# Detection works on a downscaled copy (sizes below). Sizing by the shorter
# side keeps very tall / wide photos from shrinking their faces below what
# the detector can see.
# Detection size. YuNet's memory scales with its input: measured +121 MB at a
# 1024px short side vs +51 MB at 640, and the 512 MB Fly machine was being
# OOM-killed with the detector resident. 640 still resolves the smallest
# faces we keep (_MIN_FACE_FRAC of 640 ≈ 13px), and focus is stored as
# fractions, so results don't depend on it.
_SHORT_DIM = 640
_LONG_DIM = 1280
_SCORE_THRESHOLD = 0.75
_MIN_FACE_FRAC = 0.02       # ignore faces narrower than this fraction of the shorter side
_PROMINENT_FRAC = 0.35      # faces < 35% of the largest face's width don't steer focus

DEFAULT_FOCUS = {"x": 0.5, "y": 0.25}

# The backfill must stay a background trickle: prod runs on one shared Fly
# CPU, which Fly throttles when it's kept busy, slowing every request. So:
# one OpenCV thread, cheap reduced-size JPEG decoding, and a pause after each
# item so the worker uses at most ~1/(1+_IDLE_RATIO) of the CPU.
cv2.setNumThreads(1)
_IDLE_RATIO = 3.0
_MIN_PAUSE = 0.25

_detector = None


def _get_detector(w: int, h: int):
    global _detector
    if _detector is None:
        _detector = cv2.FaceDetectorYN.create(_MODEL_PATH, "", (w, h), _SCORE_THRESHOLD, 0.3, 50)
    _detector.setInputSize((w, h))
    return _detector


def _release_detector() -> None:
    """Drop the face model between sweeps and hand its buffers back to the
    OS, so an idle worker doesn't hold ~50 MB on the 512 MB machine."""
    global _detector
    if _detector is None:
        return
    _detector = None
    import gc
    gc.collect()
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


def _clamp(v: float) -> float:
    return max(0.0, min(1.0, float(v)))


def _load_rgb(data: bytes) -> np.ndarray:
    """Decode, apply EXIF orientation (browsers + expo-image display the
    rotated image, so the focus must be in that frame), downscale, → RGB."""
    img = Image.open(io.BytesIO(data))
    # JPEG: let the decoder skip straight to a reduced size (≥ what we need),
    # several times cheaper than decoding full-size and shrinking.
    w0, h0 = img.size
    s0 = min(1.0, _SHORT_DIM / min(w0, h0), _LONG_DIM / max(w0, h0))
    if s0 < 1.0:
        img.draft("RGB", (max(1, int(w0 * s0)), max(1, int(h0 * s0))))
    img = ImageOps.exif_transpose(img)
    img = img.convert("RGB")
    w, h = img.size
    scale = min(1.0, _SHORT_DIM / min(w, h), _LONG_DIM / max(w, h))
    if scale < 1.0:
        img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.BILINEAR)
    return np.asarray(img)


def detect_faces(rgb: np.ndarray) -> list[dict]:
    h, w = rgb.shape[:2]
    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    _, raw = _get_detector(w, h).detect(bgr)
    if raw is None:
        return []
    shorter = min(w, h)
    faces = []
    for row in raw:
        fx, fy, fw, fh = (float(v) for v in row[:4])
        score = float(row[14])
        if fw < _MIN_FACE_FRAC * shorter:
            continue
        # YuNet boxes can poke past the frame edge; clip before normalising.
        x0, y0 = max(0.0, fx), max(0.0, fy)
        x1, y1 = min(float(w), fx + fw), min(float(h), fy + fh)
        if x1 <= x0 or y1 <= y0:
            continue
        faces.append({
            "x": round(x0 / w, 4),
            "y": round(y0 / h, 4),
            "w": round((x1 - x0) / w, 4),
            "h": round((y1 - y0) / h, 4),
            "score": round(score, 3),
        })
    faces.sort(key=lambda f: f["w"] * f["h"], reverse=True)
    return faces


def _focus_from_faces(faces: list[dict]) -> dict:
    largest = max(f["w"] for f in faces)
    prominent = [f for f in faces if f["w"] >= _PROMINENT_FRAC * largest]
    x0 = min(f["x"] for f in prominent)
    y0 = min(f["y"] for f in prominent)
    x1 = max(f["x"] + f["w"] for f in prominent)
    y1 = max(f["y"] + f["h"] for f in prominent)
    cx = (x0 + x1) / 2
    cy = (y0 + y1) / 2
    return {"x": round(_clamp(cx), 4), "y": round(_clamp(cy), 4), "source": "face"}


def _focus_from_saliency(rgb: np.ndarray) -> dict:
    """Spectral-residual saliency on a 64px-wide grey copy."""
    h, w = rgb.shape[:2]
    sw = 64
    sh = max(8, round(64 * h / w))
    grey = cv2.resize(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY), (sw, sh), interpolation=cv2.INTER_AREA).astype(np.float32)
    spectrum = np.fft.fft2(grey)
    log_amp = np.log(np.abs(spectrum) + 1e-8)
    phase = np.angle(spectrum)
    residual = log_amp - cv2.blur(log_amp, (3, 3))
    sal = np.abs(np.fft.ifft2(np.exp(residual + 1j * phase))) ** 2
    sal = cv2.GaussianBlur(sal.astype(np.float32), (0, 0), sigmaX=max(1.0, sw / 24))
    # Weight only the most salient fifth so a busy background doesn't drag
    # the centroid back to the middle.
    thresh = np.percentile(sal, 80)
    weights = np.clip(sal - thresh, 0, None)
    total = float(weights.sum())
    if total <= 0:
        return {**DEFAULT_FOCUS, "source": "saliency"}
    ys, xs = np.mgrid[0:sh, 0:sw]
    cx = float((weights * (xs + 0.5)).sum() / total) / sw
    cy = float((weights * (ys + 0.5)).sum() / total) / sh
    return {"x": round(_clamp(cx), 4), "y": round(_clamp(cy), 4), "source": "saliency"}


def compute_focus(data: bytes) -> tuple[dict, list[dict]]:
    """→ (focus, faces). Never raises: an unreadable image returns the
    default focus with source "none" and no faces."""
    try:
        rgb = _load_rgb(data)
    except Exception as exc:
        print(f"[focus] could not decode image: {exc}", flush=True)
        return {**DEFAULT_FOCUS, "source": "none"}, []
    try:
        faces = detect_faces(rgb)
    except Exception as exc:
        print(f"[focus] face detection failed: {exc}", flush=True)
        faces = []
    # Width / height of the photo as displayed (after EXIF rotation), so
    # clients can work out exactly how a cover crop overflows and centre the
    # focus point in the frame.
    aspect = round(rgb.shape[1] / rgb.shape[0], 4)
    if faces:
        return {**_focus_from_faces(faces), "aspect": aspect}, faces
    try:
        return {**_focus_from_saliency(rgb), "aspect": aspect}, []
    except Exception as exc:
        print(f"[focus] saliency failed: {exc}", flush=True)
        return {**DEFAULT_FOCUS, "source": "none"}, []


# ---------------------------------------------------------------------------
# Background worker
# ---------------------------------------------------------------------------

_FOCUS_KINDS = ["photo", "video"]
# `focus: null` matches both a missing field and an explicit null (create
# stores MediaRef defaults as null).
PENDING_QUERY = {"media": {"$elemMatch": {"kind": {"$in": _FOCUS_KINDS}, "focus": None}}}
_SWEEP_INTERVAL = 15 * 60

_wake_event: asyncio.Event | None = None

# What the worker is decoding right now — read by main.py's memory watchdog
# so an OOM in the logs can be pinned to a specific image.
CURRENT: dict = {}


def _peek(data: bytes) -> str:
    """Format + pixel size without decoding the pixels."""
    try:
        img = Image.open(io.BytesIO(data))
        return f"{img.format} {img.size[0]}x{img.size[1]}"
    except Exception as exc:
        return f"unreadable ({exc.__class__.__name__})"


def wake() -> None:
    """Ask the worker to sweep now (called after media is added)."""
    if _wake_event is not None:
        _wake_event.set()


def _source_key(item: dict) -> str | None:
    if item.get("kind", "photo") == "photo":
        return item.get("key")
    return item.get("thumb_key")  # video → its poster frame


async def process_item(events_collection, storage, event_id, item: dict) -> bool:
    """Compute + store focus/faces for one media item. Returns False on a
    transient failure (download) so the caller can retry on a later sweep."""
    src = _source_key(item)
    if not src:
        focus, faces = {**DEFAULT_FOCUS, "source": "none"}, []
    else:
        try:
            data = await storage.get_object(src)
        except Exception as exc:
            print(f"[focus] download failed for {src}: {exc}", flush=True)
            return False
        CURRENT.update({"key": src, "bytes": len(data), "info": _peek(data)})
        try:
            focus, faces = await asyncio.to_thread(compute_focus, data)
        finally:
            CURRENT.clear()
    await events_collection.update_one(
        {"_id": event_id},
        {"$set": {"media.$[m].focus": focus, "media.$[m].faces": faces}},
        array_filters=[{"m.key": item.get("key"), "m.focus": None}],
    )
    return True


async def sweep(events_collection, storage, skip: set | None = None) -> int:
    """Fill in every pending item once. `skip` holds keys that failed to
    download this run so one broken object can't spin the loop."""
    skip = skip if skip is not None else set()
    done = 0
    while True:
        progressed = False
        query = PENDING_QUERY
        if skip:
            query = {"media": {"$elemMatch": {**PENDING_QUERY["media"]["$elemMatch"], "key": {"$nin": list(skip)}}}}
        cursor = events_collection.find(query, projection={"_id": 1, "media": 1}).limit(50)
        async for doc in cursor:
            for item in doc.get("media") or []:
                if item.get("kind", "photo") not in _FOCUS_KINDS or item.get("focus") is not None:
                    continue
                if item.get("key") in skip:
                    continue
                started = time.monotonic()
                if await process_item(events_collection, storage, doc["_id"], item):
                    done += 1
                    progressed = True
                else:
                    skip.add(item.get("key"))
                # Pace the work so requests keep the CPU (see _IDLE_RATIO).
                await asyncio.sleep(max(_MIN_PAUSE, (time.monotonic() - started) * _IDLE_RATIO))
        if not progressed:
            return done


async def run_worker(events_collection, storage) -> None:
    global _wake_event
    _wake_event = asyncio.Event()
    if not storage.is_configured():
        print("[focus] R2 not configured — focus worker disabled", flush=True)
        return
    while True:
        try:
            n = await sweep(events_collection, storage)
            if n:
                print(f"[focus] computed focus for {n} media item(s)", flush=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[focus] sweep error: {exc}", flush=True)
        _release_detector()
        try:
            await asyncio.wait_for(_wake_event.wait(), timeout=_SWEEP_INTERVAL)
        except asyncio.TimeoutError:
            pass
        _wake_event.clear()
        await asyncio.sleep(0.5)  # let a burst of attaches land before sweeping
