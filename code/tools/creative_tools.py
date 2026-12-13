"""Multimodal creative inspection tools with PyAV video frame extraction and SHA-256 disk caching."""

from __future__ import annotations

import hashlib
import io
import json
import re
from pathlib import Path
from typing import Any

from config import CACHE_DIR, DATASET_DIR


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def get_video_metadata(video_path: Path) -> dict[str, Any]:
    """Read exact duration, resolution, and stream metadata from a local MP4 using PyAV."""
    import av

    with av.open(str(video_path)) as container:
        vstream = next((s for s in container.streams if s.type == "video"), None)
        astream = next((s for s in container.streams if s.type == "audio"), None)
        duration_s = float(container.duration / av.time_base) if container.duration else 0.0
        return {
            "duration_seconds": round(duration_s, 2),
            "width": vstream.width if vstream else None,
            "height": vstream.height if vstream else None,
            "has_audio": astream is not None,
        }


def extract_video_frames_jpeg(
    video_path: Path,
    target_timestamps_s: list[float] | None = None,
    max_frames: int = 6,
) -> list[tuple[float, bytes]]:
    """Extract representative JPEG keyframes at specific timestamps using PyAV (no external ffmpeg binary)."""
    import av

    frames_out: list[tuple[float, bytes]] = []
    with av.open(str(video_path)) as container:
        vstream = next((s for s in container.streams if s.type == "video"), None)
        if vstream is None:
            return []
        duration_s = float(container.duration / av.time_base) if container.duration else 0.0
        if not target_timestamps_s:
            if duration_s <= 0:
                target_timestamps_s = [0.0]
            else:
                step = duration_s / max(1, max_frames)
                target_timestamps_s = [round(min(duration_s - 0.1, i * step + 0.2), 2) for i in range(max_frames)]
                if 0.0 not in target_timestamps_s:
                    target_timestamps_s[0] = 0.0

        targets = sorted({max(0.0, t) for t in target_timestamps_s})[: max_frames + 4]
        target_idx = 0
        for frame in container.decode(vstream):
            if target_idx >= len(targets):
                break
            ts = float(frame.pts * vstream.time_base) if frame.pts is not None and vstream.time_base else 0.0
            if ts + 0.05 >= targets[target_idx]:
                jpg_bytes = _encode_av_frame_jpeg(frame)
                if jpg_bytes:
                    frames_out.append((round(ts, 2), jpg_bytes))
                while target_idx < len(targets) and ts + 0.05 >= targets[target_idx]:
                    target_idx += 1

    return frames_out


def _encode_av_frame_jpeg(frame: Any) -> bytes:
    """Encode a PyAV VideoFrame to JPEG bytes using PyAV's built-in mjpeg codec (no Pillow required)."""
    import av

    buf = io.BytesIO()
    with av.open(buf, mode="w", format="image2pipe") as out_c:
        stream = out_c.add_stream("mjpeg")
        # Cap width to 768px to keep vision token usage low while keeping on-screen text legible
        w, h = frame.width, frame.height
        if w > 768:
            scale = 768 / w
            w = 768
            h = max(2, int(round(h * scale / 2)) * 2)
        stream.width = w
        stream.height = h
        stream.pix_fmt = "yuvj420p"
        reformatted = frame.reformat(width=w, height=h, format="yuvj420p")
        for packet in stream.encode(reformatted):
            out_c.mux(packet)
        for packet in stream.encode(None):
            out_c.mux(packet)
    return buf.getvalue()


class MediaCache:
    """Content-addressed disk cache mapping SHA-256 of media assets -> structured multimodal analysis."""

    def __init__(self, cache_dir: Path = CACHE_DIR) -> None:
        self.cache_dir = Path(cache_dir) / "media_analysis"
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _entry_path(self, content_hash: str, extra_key: str = "default") -> Path:
        safe_extra = hashlib.sha256(extra_key.encode("utf-8")).hexdigest()[:12]
        return self.cache_dir / f"{content_hash}_{safe_extra}.json"

    def get(self, media_rel_path: str, dataset_dir: Path = DATASET_DIR, extra_key: str = "default") -> dict[str, Any] | None:
        full_path = dataset_dir / media_rel_path
        if not full_path.exists():
            return None
        digest = sha256_file(full_path)
        p = self._entry_path(digest, extra_key)
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
        return None

    def put(
        self,
        media_rel_path: str,
        analysis: dict[str, Any],
        dataset_dir: Path = DATASET_DIR,
        extra_key: str = "default",
    ) -> None:
        full_path = dataset_dir / media_rel_path
        if not full_path.exists():
            return
        digest = sha256_file(full_path)
        p = self._entry_path(digest, extra_key)
        payload = {"media_path": media_rel_path, "sha256": digest, **analysis}
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


_VISUAL_RE = re.compile(
    r"\b("
    r"image|images|photo|photos|photograph|product still|still image|still to use|"
    r"opening shot|opening scene|opening edit|opening-shot|video opening|video cut|"
    r"timestamp|timestamps|on-screen|overlay|background|framing|single-cup|two-cup|cup count|"
    r"crop|cropped|render|artwork|storefront|visual|visuals|scene|scenes|footage|hero|profile|"
    r"trafficking handoff|placement handoff|placement sign-off|inventory note|inventory requirement|"
    r"peer creative|peer ad|new creative|creative brief|watch the video|video shows|media as served"
    r")\b",
    re.I,
)


def should_inspect_media(
    question: str,
    has_video_segments: bool,
    has_ab_test: bool,
    limit_reasons: list[str] | None = None,
) -> bool:
    """Determine whether visual/video creative inspection could materially affect this request."""
    if has_video_segments:
        return True
    combined = question + " " + " ".join(limit_reasons or [])
    if _VISUAL_RE.search(combined):
        return True
    if has_ab_test and re.search(r"\b(video|image|still|framing|attachment|visual|crop|render)\b", combined, re.I):
        return True
    return False
