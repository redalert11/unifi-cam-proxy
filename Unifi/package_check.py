"""Package check (B2): find a parcel left in a package zone after a person leaves (docs/package.md).

Flow per camera with `package.enabled` and at least one Protect zone set to package:

  Frigate person event ends  ->  wait SETTLE_S  ->  look (OWLv2)  ->  new parcel boxes in a package zone?
                                 ->  wait DWELL_S  ->  look again  ->  still there  ->  one "packageDetected"

- A parcel counts once: confirmed boxes are remembered; a later look that no longer finds a remembered
  box forgets it (logged as gone; Protect has no "package removed" event).
- Detector: OWLv2 B/16 (google/owlv2-base-patch16-ensemble, Apache-2.0) as the public ONNX export
  Xenova/owlv2-base-patch16-ensemble, on the CPU with onnxruntime. The weights are downloaded once
  into the data volume (MODEL_DIR), never into the image or the repo. Without onnxruntime /
  tokenizers / the model the check is off and says why in its status.
- Offline probe on three real deliveries (2026-11-30, 22 frames): parcels 0.35-0.68 on every frame
  after the drop, empty doormat <= 0.12, a few unstable side boxes 0.25-0.26, so THRESHOLD 0.30.
  About 1.4 s per 1080p frame on 8 CPU threads.
"""
from __future__ import annotations

import io
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from Unifi.frigate_config import zone_coords

log = logging.getLogger("package_check")

MODEL_REPO = "https://huggingface.co/Xenova/owlv2-base-patch16-ensemble/resolve/main"
MODEL_FILES = ("onnx/model.onnx", "tokenizer.json")
MODEL_DIR = Path(os.environ.get("PACKAGE_MODEL_DIR", "/data/models/owlv2-base-patch16-ensemble"))
PROMPTS = ("a cardboard box", "a package", "a parcel", "a paper bag")
THRESHOLD = 0.30
SETTLE_S = 6.0      # after the person event ends, before the first look
DWELL_S = 15.0      # between the first look and the confirming look
MIN_SIDE = 8        # smallest box side on the 0..1000 scale (drops specks)
MAX_SIDE = 600      # largest (drops "the whole porch")
SAME_IOU = 0.4      # two looks / a remembered box: same parcel at or above this overlap
# A box mostly inside another (overlap / smaller box) is the same place too: OWLv2 sometimes also boxes
# the parcel with its surroundings (live 2026-12-01: parcel 0.44 and a 3x larger box around it 0.34).
SAME_CONTAINED = 0.6
INPUT = 960
MEAN = (0.48145466, 0.4578275, 0.40821073)
STD = (0.26862954, 0.26130258, 0.27577711)

Box = List[int]  # [x, y, w, h] on Protect's 0..1000 scale


# --- geometry (pure) --------------------------------------------------------------------------
def iou(a: Box, b: Box) -> float:
    ax2, ay2, bx2, by2 = a[0] + a[2], a[1] + a[3], b[0] + b[2], b[1] + b[3]
    iw = max(0, min(ax2, bx2) - max(a[0], b[0]))
    ih = max(0, min(ay2, by2) - max(a[1], b[1]))
    inter = iw * ih
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.0


def same_place(a: Box, b: Box) -> bool:
    """Same parcel: boxes overlap enough, or the smaller one lies mostly inside the larger."""
    if iou(a, b) >= SAME_IOU:
        return True
    iw = max(0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    ih = max(0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    small = min(a[2] * a[3], b[2] * b[3])
    return small > 0 and iw * ih / small >= SAME_CONTAINED


def zone_polygons(settings: Any) -> Dict[int, List[Tuple[float, float]]]:
    """Protect zones set to package: id -> polygon on the 0..1000 scale (from the flat `coord` list
    of lastReceived.ChangeSmartDetectSettings, turned back when flip / mirror is on)."""
    lr = (settings.get("lastReceived") if settings is not None else None) or {}
    smart = lr.get("ChangeSmartDetectSettings") if isinstance(lr, dict) else None
    zones = (smart or {}).get("zones") if isinstance(smart, dict) else None
    out: Dict[int, List[Tuple[float, float]]] = {}
    for zid, z in (zones.items() if isinstance(zones, dict) else []):
        if not isinstance(z, dict) or "package" not in (z.get("objectTypes") or []):
            continue
        c = zone_coords(z.get("coord"), settings) or []
        pts = [(float(c[i]), float(c[i + 1])) for i in range(0, len(c) - 1, 2)]
        try:
            zid = int(zid)
        except (TypeError, ValueError):
            continue
        out[zid] = pts if len(pts) >= 3 else [(0, 0), (1000, 0), (1000, 1000), (0, 1000)]
    return out


def inside(pt: Tuple[float, float], poly: Sequence[Tuple[float, float]]) -> bool:
    x, y = pt
    hit = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-9) + xi:
            hit = not hit
        j = i
    return hit


def zone_of(box: Box, polys: Dict[int, List[Tuple[float, float]]]) -> Optional[int]:
    """The package zone holding the box's bottom centre (where a parcel touches the ground)."""
    foot = (box[0] + box[2] / 2, box[1] + box[3])
    for zid, poly in sorted(polys.items()):
        if inside(foot, poly):
            return zid
    return None


def candidates(dets: List[Tuple[float, Box]], polys: Dict[int, List[Tuple[float, float]]],
               known: List[Box], threshold: float = THRESHOLD) -> List[Tuple[float, Box, int]]:
    """Detections that may be a new parcel: score, size, inside a package zone, not a remembered one,
    one per place (the best scoring of overlapping boxes)."""
    out: List[Tuple[float, Box, int]] = []
    for score, box in sorted(dets, key=lambda d: -d[0]):
        if score < threshold or not (MIN_SIDE <= box[2] <= MAX_SIDE and MIN_SIDE <= box[3] <= MAX_SIDE):
            continue
        zid = zone_of(box, polys)
        if zid is None or any(same_place(box, k) for k in known):
            continue
        if any(same_place(box, o[1]) for o in out):
            continue
        out.append((score, box, zid))
    return out


# --- detector ---------------------------------------------------------------------------------
class OwlDetector:
    """OWLv2 on the CPU. detect(jpeg) -> [(score, box)] with one best box per anchor over all prompts."""

    def __init__(self, model_dir: Path = MODEL_DIR, threads: int = 8, download: bool = True) -> None:
        self.model_dir = Path(model_dir)
        self.threads = threads
        self.download = download
        self._sess = None
        self._ids = self._mask = None
        self._lock = threading.Lock()
        self.error = ""

    def _fetch(self) -> None:
        import requests

        for rel in MODEL_FILES:
            dest = self.model_dir / rel
            if dest.is_file() and dest.stat().st_size > 0:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(dest.suffix + ".part")
            log.info("downloading %s/%s", MODEL_REPO, rel)
            with requests.get(f"{MODEL_REPO}/{rel}", stream=True, timeout=60) as r:
                r.raise_for_status()
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        f.write(chunk)
            tmp.replace(dest)

    def ready(self) -> bool:
        with self._lock:
            if self._sess is not None:
                return True
            try:
                import numpy as np
                import onnxruntime as ort
                from tokenizers import Tokenizer
            except Exception as exc:
                self.error = f"package check needs onnxruntime and tokenizers: {exc}"
                return False
            try:
                if self.download:
                    self._fetch()
                tok = Tokenizer.from_file(str(self.model_dir / "tokenizer.json"))
                tok.enable_padding(length=16, pad_id=0)
                tok.enable_truncation(16)
                enc = tok.encode_batch(list(PROMPTS))
                self._ids = np.array([e.ids for e in enc], dtype=np.int64)
                self._mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
                so = ort.SessionOptions()
                so.intra_op_num_threads = self.threads
                self._sess = ort.InferenceSession(str(self.model_dir / "onnx/model.onnx"), so,
                                                  providers=["CPUExecutionProvider"])
                self.error = ""
                return True
            except Exception as exc:
                self.error = f"package model not loaded: {exc}"
                log.warning(self.error)
                return False

    def detect(self, jpeg: bytes) -> List[Tuple[float, Box]]:
        import numpy as np
        from PIL import Image

        if not self.ready():
            raise RuntimeError(self.error)
        im = Image.open(io.BytesIO(jpeg)).convert("RGB")
        w, h = im.size
        s = max(w, h)
        canvas = Image.new("RGB", (s, s), (128, 128, 128))  # OWLv2 pads bottom / right
        canvas.paste(im, (0, 0))
        x = np.asarray(canvas.resize((INPUT, INPUT), Image.BILINEAR), dtype=np.float32) / 255.0
        x = ((x - np.array(MEAN, dtype=np.float32)) / np.array(STD, dtype=np.float32)).transpose(2, 0, 1)[None]
        names = {i.name for i in self._sess.get_inputs()}
        feed = {k: v for k, v in {"input_ids": self._ids, "pixel_values": x, "attention_mask": self._mask}.items()
                if k in names}
        outs = dict(zip([o.name for o in self._sess.get_outputs()], self._sess.run(None, feed)))
        scores = 1 / (1 + np.exp(-outs["logits"][0]))     # [anchors, prompts]
        best = scores.max(axis=1)
        keep = np.nonzero(best >= 0.1)[0]
        dets: List[Tuple[float, Box]] = []
        for i in keep:
            cx, cy, bw, bh = (outs["pred_boxes"][0][i] * s).tolist()
            x0, y0 = max(0.0, cx - bw / 2), max(0.0, cy - bh / 2)
            x1, y1 = min(float(w), cx + bw / 2), min(float(h), cy + bh / 2)
            if x1 <= x0 or y1 <= y0:
                continue
            box = [int(x0 * 1000 / w), int(y0 * 1000 / h), max(1, int((x1 - x0) * 1000 / w)),
                   max(1, int((y1 - y0) * 1000 / h))]
            dets.append((float(best[i]), box))
        return dets


# --- watcher ----------------------------------------------------------------------------------
class PackageWatcher:
    """One camera's package check. trigger() is cheap; the looks run in a worker thread, one at a time.

    grab() -> full-view JPEG or None; settings() -> the camera's settings (zones);
    report(box, score, zone, jpeg) sends the packageDetected (and files its thumbnails)."""

    def __init__(self, name: str, detector: Any, grab: Callable[[], Optional[bytes]],
                 settings: Callable[[], Any], report: Callable[[Box, float, int, bytes], None],
                 settle: float = SETTLE_S, dwell: float = DWELL_S, threshold: float = THRESHOLD,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.name = name
        self.detector = detector
        self.grab = grab
        self.settings = settings
        self.report = report
        self.settle, self.dwell, self.threshold = settle, dwell, threshold
        self.sleep = sleep
        self.known: List[Box] = []
        self._lock = threading.Lock()
        self._running = False
        self._again = False
        self.stats = {"triggers": 0, "looks": 0, "reported": 0, "gone": 0, "errors": 0}
        self.last: Dict[str, Any] = {}

    def trigger(self, start_thread: bool = True) -> None:
        with self._lock:
            self.stats["triggers"] += 1
            if self._running:
                self._again = True
                return
            self._running = True
        if start_thread:
            threading.Thread(target=self._run, name=f"Package-{self.name}", daemon=True).start()
        else:
            self._run()

    def _look(self) -> Tuple[List[Tuple[float, Box]], Optional[bytes]]:
        jpeg = self.grab()
        if not jpeg:
            raise RuntimeError("no frame")
        self.stats["looks"] += 1
        return self.detector.detect(jpeg), jpeg

    def _forget_gone(self, dets: List[Tuple[float, Box]]) -> None:
        seen = [b for s, b in dets if s >= self.threshold * 0.8]
        keep = [k for k in self.known if any(same_place(k, b) for b in seen)]
        gone = len(self.known) - len(keep)
        if gone:
            self.stats["gone"] += gone
            log.info("%s: %d remembered package(s) no longer seen", self.name, gone)
        self.known = keep

    def check_once(self) -> List[Tuple[float, Box, int]]:
        """Two looks; returns (and reports) the parcels confirmed."""
        polys = zone_polygons(self.settings())
        if not polys:
            self.last = {"at": time.time(), "result": "no package zone"}
            return []
        self.sleep(self.settle)
        dets, _ = self._look()
        self._forget_gone(dets)
        first = candidates(dets, polys, self.known, self.threshold)
        if not first:
            self.last = {"at": time.time(), "result": "nothing new", "best": max((s for s, _ in dets), default=0.0)}
            return []
        self.sleep(self.dwell)
        dets2, jpeg = self._look()
        second = candidates(dets2, polys, self.known, self.threshold)
        confirmed = []
        for score, box, zid in first:
            match = max(second, key=lambda c: iou(c[1], box), default=None)
            if match is None or iou(match[1], box) < SAME_IOU:
                continue
            s2, b2, z2 = match
            confirmed.append((min(score, s2), b2, z2))
        for score, box, zid in confirmed:
            self.known.append(box)
            self.stats["reported"] += 1
            log.info("%s: package confirmed zone=%s score=%.2f box=%s", self.name, zid, score, box)
            self.report(box, score, zid, jpeg)
        self.last = {"at": time.time(), "result": f"{len(confirmed)} reported, {len(first)} first-look candidate(s)"}
        return confirmed

    def _run(self) -> None:
        while True:
            try:
                self.check_once()
            except Exception as exc:
                self.stats["errors"] += 1
                self.last = {"at": time.time(), "result": f"error: {exc}"}
                log.warning("%s: package check failed: %s", self.name, exc)
            with self._lock:
                if not self._again:
                    self._running = False
                    return
                self._again = False

    def status(self) -> Dict[str, Any]:
        return {"known": list(self.known), "running": self._running, **self.stats, "last": self.last}
