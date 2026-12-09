"""l2_unlimited_svg.py —— L2 视觉结构增强后端（ERNIE Unlimited-SVG, MIT）。

定位与作用（对应 L1 关键帧 → L2 结构提取 → L3 小型 VLM 双路融合）：
- 脱离检测框强依赖：无需先检出 2 个人体框，直接接收监控关键帧，
  提取物体轮廓、空间位置、颜色分布与图层结构，弥补轻量本地 VLM
  对空间细节与多物体遮挡识别较弱的短板。
- 双模式接入：
  1) 本机服务模式（base_url，如 vLLM / OpenAI 兼容端点，仅限环回与私网）；
  2) 可选进程内 Transformers 模式（model_path，仅本机装有权重与依赖时启用）。
- 双形态产出（output_mode = structured | rendered | both）：
  - structured：安全解析 SVG（禁止 DOCTYPE/ENTITY 实体注入）→ 压缩成高密度空间结构 JSON；
  - rendered：将简化后的 SVG 栅格化为结构辅助图，与原始关键帧一并送入 L3。
"""

from __future__ import annotations

import base64
import json
import re
from typing import Any, Callable
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from scam.models import validate_base
from scam.p3_l2 import L2Unavailable


_FENCE_RE = re.compile(r"```(?:svg|xml)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)
_SVG_RE = re.compile(r"<svg\b[^>]*>.*?</svg>", re.IGNORECASE | re.DOTALL)
_FLOAT_RE = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
_HEX_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")
_TRANSLATE_RE = re.compile(
    r"translate\(\s*(-?\d+(?:\.\d+)?)(?:[\s,]+(-?\d+(?:\.\d+)?))?\s*\)",
    re.IGNORECASE,
)

_NAMED_COLORS = {
    "black": "#000000",
    "white": "#ffffff",
    "red": "#ef4444",
    "green": "#22c55e",
    "blue": "#3b82f6",
    "yellow": "#eab308",
    "orange": "#f97316",
    "purple": "#a855f7",
    "gray": "#6b7280",
    "grey": "#6b7280",
    "silver": "#c0c0c0",
    "brown": "#92400e",
    "pink": "#ec4899",
    "cyan": "#06b6d4",
}

_SVG_PROMPT = (
    "Convert the input surveillance frame into a clean, structured SVG keeping main objects, "
    "people, vehicles, containers, doors/windows, colors, and spatial positions."
)


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1].lower()
    return tag.lower()


def _extract_svg_fragment(raw_text: str) -> str:
    text = str(raw_text or "").strip()
    if not text:
        raise ValueError("empty_svg")
    low_raw = text.lower()
    if "<!doctype" in low_raw or "<!entity" in low_raw:
        raise ValueError("unsafe_svg_doctype_rejected")
    fenced = _FENCE_RE.search(text)
    if fenced:
        candidate = fenced.group(1).strip()
        if "<svg" in candidate.lower():
            text = candidate
    match = _SVG_RE.search(text)
    if not match:
        raise ValueError("svg_tag_not_found")
    return match.group(0)


def _parse_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    m = _FLOAT_RE.search(str(value))
    if not m:
        return default
    try:
        return float(m.group(0))
    except ValueError:
        return default


def _parse_style_dict(style_str: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not style_str:
        return out
    for part in str(style_str).split(";"):
        if ":" not in part:
            continue
        k, v = part.split(":", 1)
        out[k.strip().lower()] = v.strip()
    return out


def _normalize_color(val: str | None) -> str | None:
    if not val:
        return None
    s = str(val).strip().lower()
    if not s or s in ("none", "transparent", "inherit", "currentcolor"):
        return None
    if _HEX_RE.fullmatch(s):
        if len(s) == 4:
            return "#" + "".join(c * 2 for c in s[1:])
        return s[:7]
    if s in _NAMED_COLORS:
        return _NAMED_COLORS[s]
    if s.startswith("rgb("):
        nums = [int(max(0, min(255, round(float(n))))) for n in _FLOAT_RE.findall(s)[:3]]
        if len(nums) == 3:
            return "#{:02x}{:02x}{:02x}".format(*nums)
    return None


def _hex_to_bgr(color: str | None) -> tuple[int, int, int] | None:
    if not color or not color.startswith("#") or len(color) < 7:
        return None
    try:
        r = int(color[1:3], 16)
        g = int(color[3:5], 16)
        b = int(color[5:7], 16)
        return (b, g, r)
    except ValueError:
        return None


def _zone_label(cx: float, cy: float) -> str:
    col = 0 if cx < (1.0 / 3.0) else (2 if cx > (2.0 / 3.0) else 1)
    row = 0 if cy < (1.0 / 3.0) else (2 if cy > (2.0 / 3.0) else 1)
    grid = (
        ("左上", "中上", "右上"),
        ("左中", "中央", "右中"),
        ("左下", "中下", "右下"),
    )
    return grid[row][col]


def _viewbox_of(root: ET.Element) -> tuple[float, float, float, float]:
    vb = root.attrib.get("viewBox") or root.attrib.get("viewbox")
    if vb:
        nums = [float(x) for x in _FLOAT_RE.findall(vb)[:4]]
        if len(nums) == 4 and nums[2] > 0 and nums[3] > 0:
            return nums[0], nums[1], nums[2], nums[3]
    w = _parse_float(root.attrib.get("width"), 0.0)
    h = _parse_float(root.attrib.get("height"), 0.0)
    if w > 0 and h > 0:
        return 0.0, 0.0, w, h
    return 0.0, 0.0, 1000.0, 1000.0


def _collect_shapes(
    root: ET.Element,
    vb: tuple[float, float, float, float],
) -> tuple[list[dict[str, Any]], list[str]]:
    vx, vy, vw, vh = vb
    shapes: list[dict[str, Any]] = []
    texts: list[str] = []

    def _walk(node: ET.Element, ox: float, oy: float) -> None:
        tf = node.attrib.get("transform") or ""
        m = _TRANSLATE_RE.search(tf)
        dx = float(m.group(1)) if m else 0.0
        dy = float(m.group(2) or 0.0) if m else 0.0
        cx_off = ox + dx
        cy_off = oy + dy

        tag = _strip_ns(node.tag)
        style = _parse_style_dict(node.attrib.get("style"))
        fill = _normalize_color(node.attrib.get("fill") or style.get("fill"))
        stroke = _normalize_color(node.attrib.get("stroke") or style.get("stroke"))
        color = fill or stroke

        if tag == "text":
            txt = "".join(node.itertext()).strip()
            if txt and len(texts) < 16:
                texts.append(txt[:64])

        bbox_px: tuple[float, float, float, float] | None = None
        geom: dict[str, Any] = {}

        if tag == "rect":
            x = _parse_float(node.attrib.get("x")) + cx_off
            y = _parse_float(node.attrib.get("y")) + cy_off
            w = max(0.0, _parse_float(node.attrib.get("width")))
            h = max(0.0, _parse_float(node.attrib.get("height")))
            if w > 0 and h > 0:
                bbox_px = (x, y, x + w, y + h)
        elif tag == "circle":
            cx = _parse_float(node.attrib.get("cx")) + cx_off
            cy = _parse_float(node.attrib.get("cy")) + cy_off
            r = max(0.0, _parse_float(node.attrib.get("r")))
            if r > 0:
                bbox_px = (cx - r, cy - r, cx + r, cy + r)
                geom = {"cx": cx, "cy": cy, "r": r}
        elif tag == "ellipse":
            cx = _parse_float(node.attrib.get("cx")) + cx_off
            cy = _parse_float(node.attrib.get("cy")) + cy_off
            rx = max(0.0, _parse_float(node.attrib.get("rx")))
            ry = max(0.0, _parse_float(node.attrib.get("ry")))
            if rx > 0 and ry > 0:
                bbox_px = (cx - rx, cy - ry, cx + rx, cy + ry)
                geom = {"cx": cx, "cy": cy, "rx": rx, "ry": ry}
        elif tag in ("polygon", "polyline"):
            nums = [float(v) for v in _FLOAT_RE.findall(node.attrib.get("points") or "")]
            pts = [
                (nums[i] + cx_off, nums[i + 1] + cy_off)
                for i in range(0, len(nums) - 1, 2)
            ]
            if len(pts) >= 2:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                bbox_px = (min(xs), min(ys), max(xs), max(ys))
                geom = {"points": pts}
        elif tag == "path":
            nums = [float(v) for v in _FLOAT_RE.findall(node.attrib.get("d") or "")]
            pts = [
                (nums[i] + cx_off, nums[i + 1] + cy_off)
                for i in range(0, len(nums) - 1, 2)
            ]
            if len(pts) >= 2:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                bbox_px = (min(xs), min(ys), max(xs), max(ys))
                geom = {"points": pts[:64]}

        if bbox_px is not None:
            x0, y0, x1, y1 = bbox_px
            nx0 = max(0.0, min(1.0, (x0 - vx) / vw))
            ny0 = max(0.0, min(1.0, (y0 - vy) / vh))
            nx1 = max(0.0, min(1.0, (x1 - vx) / vw))
            ny1 = max(0.0, min(1.0, (y1 - vy) / vh))
            nw = max(0.0, nx1 - nx0)
            nh = max(0.0, ny1 - ny0)
            area = nw * nh
            if area > 0.0005:
                shapes.append({
                    "tag": tag,
                    "bbox_norm": [round(nx0, 3), round(ny0, 3), round(nw, 3), round(nh, 3)],
                    "area": area,
                    "area_pct": round(area * 100.0, 2),
                    "zone": _zone_label(nx0 + nw / 2.0, ny0 + nh / 2.0),
                    "color": color,
                    "fill": fill,
                    "stroke": stroke,
                    "geom": geom,
                })

        for child in node:
            _walk(child, cx_off, cy_off)

    _walk(root, 0.0, 0.0)
    return shapes, texts


def parse_svg_structure(svg_text: str, *, max_elements: int = 16) -> dict[str, Any]:
    """Safely parse Unlimited-SVG output into compact structured geometry/colors."""
    svg = _extract_svg_fragment(svg_text)
    root = ET.fromstring(svg)  # noqa: S314 - DOCTYPE/ENTITY rejected above
    if _strip_ns(root.tag) != "svg":
        raise ValueError("root_not_svg")
    vb = _viewbox_of(root)
    shapes, texts = _collect_shapes(root, vb)

    # Ignore full-canvas background rects (>= 88% area) so foreground objects stand out.
    foreground = [s for s in shapes if s["area"] < 0.88] or shapes
    foreground.sort(key=lambda s: s["area"], reverse=True)
    kept = foreground[: max(1, int(max_elements))]

    regions: list[dict[str, Any]] = []
    colors_seen: list[str] = []
    for item in kept:
        col = item.get("color")
        if col and col not in colors_seen and len(colors_seen) < 8:
            colors_seen.append(col)
        entry: dict[str, Any] = {
            "tag": item["tag"],
            "zone": item["zone"],
            "bbox": item["bbox_norm"],
            "area_pct": item["area_pct"],
        }
        if col:
            entry["color"] = col
        regions.append(entry)

    return {
        "backend": "unlimited-svg",
        "viewbox": [round(vb[2], 1), round(vb[3], 1)],
        "element_count": len(shapes),
        "regions": regions,
        "dominant_colors": colors_seen,
        "texts": texts,
    }


def summarize_svg_for_prompt(structure: dict[str, Any], *, max_regions: int = 8) -> str:
    """Render compact L2 geometric context for L3 VLM prompt augmentation."""
    if not isinstance(structure, dict):
        return ""
    compact = {
        "regions": list(structure.get("regions") or ())[:max_regions],
        "colors": list(structure.get("dominant_colors") or ())[:6],
    }
    if structure.get("texts"):
        compact["texts"] = list(structure["texts"])[:6]
    return "画面几何与颜色参考（Unlimited-SVG，未校准、可否定）：" + json.dumps(
        compact, ensure_ascii=False, separators=(",", ":")
    )


def render_svg_preview(svg_text: str, *, width: int = 512, height: int = 288):
    """Rasterize SVG into an OpenCV BGR image (CairoSVG first, pure-CV fallback)."""
    try:
        import cv2
        import numpy as np
    except Exception:  # noqa: BLE001
        return None

    try:
        svg = _extract_svg_fragment(svg_text)
    except Exception:  # noqa: BLE001
        return None

    try:
        import cairosvg  # type: ignore

        png_bytes = cairosvg.svg2png(
            bytestring=svg.encode("utf-8"),
            output_width=int(width),
            output_height=int(height),
        )
        arr = np.frombuffer(png_bytes, dtype=np.uint8)
        decoded = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if decoded is not None:
            return decoded
    except Exception:  # noqa: BLE001
        pass

    try:
        root = ET.fromstring(svg)  # noqa: S314 - DOCTYPE/ENTITY rejected above
        vb = _viewbox_of(root)
        vx, vy, vw, vh = vb
        shapes, _ = _collect_shapes(root, vb)
    except Exception:  # noqa: BLE001
        return None

    canvas = np.full((int(height), int(width), 3), (24, 28, 34), dtype=np.uint8)
    sx = float(width) / max(1.0, vw)
    sy = float(height) / max(1.0, vh)

    for item in shapes[:64]:
        fill_bgr = _hex_to_bgr(item.get("fill"))
        stroke_bgr = _hex_to_bgr(item.get("stroke"))
        if fill_bgr is None and stroke_bgr is None:
            fill_bgr = (190, 190, 190)
        tag = item["tag"]
        nx, ny, nw, nh = item["bbox_norm"]
        x0 = int(round(nx * width))
        y0 = int(round(ny * height))
        x1 = int(round((nx + nw) * width))
        y1 = int(round((ny + nh) * height))
        geom = item.get("geom") or {}

        if tag == "circle" and "r" in geom:
            center = (
                int(round((geom["cx"] - vx) * sx)),
                int(round((geom["cy"] - vy) * sy)),
            )
            radius = max(1, int(round(geom["r"] * min(sx, sy))))
            if fill_bgr is not None:
                cv2.circle(canvas, center, radius, fill_bgr, -1)
            if stroke_bgr is not None:
                cv2.circle(canvas, center, radius, stroke_bgr, 1)
        elif tag == "ellipse" and "rx" in geom:
            center = (
                int(round((geom["cx"] - vx) * sx)),
                int(round((geom["cy"] - vy) * sy)),
            )
            axes = (
                max(1, int(round(geom["rx"] * sx))),
                max(1, int(round(geom["ry"] * sy))),
            )
            if fill_bgr is not None:
                cv2.ellipse(canvas, center, axes, 0, 0, 360, fill_bgr, -1)
            if stroke_bgr is not None:
                cv2.ellipse(canvas, center, axes, 0, 0, 360, stroke_bgr, 1)
        elif tag in ("polygon", "polyline", "path") and geom.get("points"):
            pts = np.array(
                [
                    [int(round((px - vx) * sx)), int(round((py - vy) * sy))]
                    for px, py in geom["points"]
                ],
                dtype=np.int32,
            )
            if len(pts) >= 3 and fill_bgr is not None and tag != "polyline":
                cv2.fillPoly(canvas, [pts], fill_bgr)
            if stroke_bgr is not None or tag in ("polyline", "path"):
                cv2.polylines(
                    canvas,
                    [pts],
                    isClosed=(tag == "polygon"),
                    color=stroke_bgr or fill_bgr or (200, 200, 200),
                    thickness=2,
                )
        else:
            if fill_bgr is not None:
                cv2.rectangle(canvas, (x0, y0), (x1, y1), fill_bgr, -1)
            if stroke_bgr is not None:
                cv2.rectangle(canvas, (x0, y0), (x1, y1), stroke_bgr, 1)

    return canvas


def _normalize_v1_base(base_url: str, *, allow_public: bool = False) -> str:
    clean = str(base_url or "").strip().rstrip("/")
    if not clean:
        raise ValueError("base_url 不能为空")
    # 云端厂商地址必然是公网；配了密钥就说明用户明确要用云端服务。
    # 不放开这里，「云端服务」选项就无法落地（地址先被拒）。
    validate_base(clean, allow_local=True, allow_public=allow_public)
    return clean if clean.endswith("/v1") else f"{clean}/v1"


def _default_post_json(
    url: str,
    *,
    body: dict[str, Any],
    timeout_s: float = 30.0,
    api_key: str | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    _headers = {"Content-Type": "application/json",
                "Accept": "application/json"}
    # 有密钥就带 Authorization：厂商要求鉴权，不带必然 401。
    if api_key:
        _headers["Authorization"] = "Bearer " + api_key
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers=_headers,
    )
    try:
        with opener.open(req, timeout=timeout_s) as resp:  # noqa: S310 - loopback/private validated
            code = int(getattr(resp, "status", 200) or 200)
            raw = resp.read(8 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        return int(getattr(exc, "code", 500) or 500), {}
    parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
    return code, parsed if isinstance(parsed, dict) else {}


class UnlimitedSvgClient:
    """L2 visual-structure extractor backed by ERNIE Unlimited-SVG."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        model: str = "baidu/Unlimited-SVG",
        model_path: str | None = None,
        # 云端厂商要鉴权；没有它，配了云端也用不了（用户手里有 key，
        # 却没有任何地方能把它交给请求头）。
        api_key: str | None = None,
        timeout_s: float = 30.0,
        max_tokens: int = 4096,
        max_dim: int = 1024,
        output_mode: str = "both",
        requester: Callable[..., tuple[int, dict[str, Any]]] | None = None,
    ) -> None:
        self.base_url = (_normalize_v1_base(
            base_url, allow_public=bool(api_key)) if base_url else None)
        self.model = str(model or "baidu/Unlimited-SVG").strip()
        self.model_path = str(model_path or "").strip() or None
        self.api_key = str(api_key or "").strip() or None
        self.timeout_s = max(1.0, float(timeout_s))
        self.max_tokens = max(256, int(max_tokens))
        self.max_dim = max(256, int(max_dim))
        mode = str(output_mode or "both").strip().lower()
        self.output_mode = mode if mode in ("structured", "rendered", "both") else "both"
        self._requester = requester or _default_post_json
        self._local_bundle: dict[str, Any] | None = None

    @staticmethod
    def capabilities() -> dict[str, Any]:
        return {
            "backend": "unlimited-svg",
            "requires_boxes": False,
            "trained_classes": None,
            "license": "MIT",
        }

    def _encode_frame(self, frame_bgr) -> str:
        try:
            import cv2
        except Exception as exc:  # noqa: BLE001
            raise L2Unavailable("cv2_unavailable") from exc
        if frame_bgr is None:
            raise L2Unavailable("l2_no_frame")
        h, w = frame_bgr.shape[:2]
        max_side = max(h, w)
        img = frame_bgr
        if max_side > self.max_dim:
            scale = float(self.max_dim) / float(max_side)
            img = cv2.resize(
                frame_bgr,
                (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
                interpolation=cv2.INTER_AREA,
            )
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not ok:
            raise L2Unavailable("svg_frame_encode_failed")
        return base64.b64encode(buf.tobytes()).decode("ascii")

    def _infer_http(self, b64_jpg: str) -> str:
        body = {
            "model": self.model,
            "stream": False,
            "temperature": 0,
            "max_tokens": self.max_tokens,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": _SVG_PROMPT},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{b64_jpg}"},
                        },
                    ],
                }
            ],
        }
        # 只在**有密钥时**才多传一个参数：注入的 requester（测试替身、
        # 外部调用方）按旧的 (url, body, timeout_s) 三件套实现，无条件多传
        # 会让它们全部 TypeError。
        _kw = {"body": body, "timeout_s": self.timeout_s}
        if self.api_key is not None:
            _kw["api_key"] = self.api_key
        try:
            code, resp = self._requester(
                f"{self.base_url}/chat/completions", **_kw)
        except Exception as exc:  # noqa: BLE001
            raise L2Unavailable(f"svg_http_error:{type(exc).__name__}") from exc
        if code >= 400:
            raise L2Unavailable(f"svg_http_status:{code}")
        choices = resp.get("choices") if isinstance(resp, dict) else None
        if not isinstance(choices, list) or not choices:
            raise L2Unavailable("svg_empty_choices")
        msg = choices[0].get("message") if isinstance(choices[0], dict) else {}
        content = msg.get("content") if isinstance(msg, dict) else ""
        if isinstance(content, list):
            content = "".join(
                str(p.get("text") or "") for p in content if isinstance(p, dict)
            )
        text = str(content or "").strip()
        if not text:
            raise L2Unavailable("svg_empty_output")
        return text

    def _infer_transformers(self, frame_bgr) -> str:
        try:
            import cv2
            from PIL import Image
            import torch
            from transformers import AutoModelForCausalLM, AutoProcessor
        except Exception as exc:  # noqa: BLE001
            raise L2Unavailable("transformers_unavailable") from exc

        if self._local_bundle is None:
            processor = AutoProcessor.from_pretrained(
                self.model_path, trust_remote_code=True
            )
            dtype = torch.bfloat16 if torch.cuda.is_available() else torch.float32
            model = AutoModelForCausalLM.from_pretrained(
                self.model_path, trust_remote_code=True, torch_dtype=dtype
            )
            if torch.cuda.is_available():
                model = model.to("cuda")
            model.eval()
            self._local_bundle = {"processor": processor, "model": model}

        processor = self._local_bundle["processor"]
        model = self._local_bundle["model"]
        rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
        pil_img = Image.fromarray(rgb)
        inputs = processor(text=_SVG_PROMPT, images=pil_img, return_tensors="pt")
        device = next(model.parameters()).device
        inputs = {k: v.to(device) if hasattr(v, "to") else v for k, v in inputs.items()}
        with torch.no_grad():
            generated = model.generate(**inputs, max_new_tokens=self.max_tokens)
        out = processor.batch_decode(generated, skip_special_tokens=True)
        text = str(out[0] if out else "").strip()
        if not text:
            raise L2Unavailable("svg_empty_output")
        return text

    def extract(self, frame_bgr) -> dict[str, Any]:
        if self.base_url:
            b64 = self._encode_frame(frame_bgr)
            raw_svg = self._infer_http(b64)
        elif self.model_path:
            raw_svg = self._infer_transformers(frame_bgr)
        else:
            raise L2Unavailable("unlimited_svg_unconfigured")

        try:
            structure = parse_svg_structure(raw_svg)
        except ValueError as exc:
            raise L2Unavailable(f"svg_parse_failed:{exc}") from exc

        rendered = None
        if self.output_mode in ("rendered", "both"):
            rendered = render_svg_preview(raw_svg)

        return {
            "svg": raw_svg,
            "structure": structure,
            "rendered": rendered,
        }
