"""Hardware choice for Frigate's detection and video decoding (docs/frigate.md, "Hardware").

- Detects the devices (Unifi/hardware.py): device nodes in the container, plus what OpenVINO and ONNX
  Runtime list. The runtimes are asked in Frigate's own Python (`python3`): the Bridge's venv has only the
  CPU build of onnxruntime and no OpenVINO. When they cannot be asked, the device nodes alone decide.
- The choice (detection and decoding, each auto|igpu|npu|nvidia|cpu) is stored in Web/data/hardware.json
  (on /data in Docker), written like esphome_devices.json and protect_alarms.json. No file: Automatic.
- FrigateBridge asks `plan()` for the detector and hwaccel_args when it writes Frigate's config.
- API: GET /api/hardware, POST /api/hardware (409 when a choice is not available; saves, rewrites
  Frigate's config and restarts Frigate), POST /api/hardware/test (times the model on each device).
"""
from __future__ import annotations

import glob
import json
import logging
import os
import statistics
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException

from Unifi import hardware as hw

log = logging.getLogger("hardware")

HARDWARE_FILE = Path(__file__).resolve().parent / "data" / "hardware.json"
FRIGATE_PYTHON = os.environ.get("FRIGATE_PYTHON", "python3")
OPENVINO_MODEL = "/openvino-model/ssdlite_mobilenet_v2.xml"
FACTS_TTL_S = 60.0
PROBE_TIMEOUT_S = 30
BENCH_TIMEOUT_S = 90
BENCH_RUNS = 10

# Run in Frigate's Python. Prints one JSON line: what OpenVINO and ONNX Runtime list.
PROBE_SCRIPT = r"""
import json
out = {"openvino": None, "onnx": None, "names": {}}
try:
    try:
        from openvino import Core
    except ImportError:
        from openvino.runtime import Core
    core = Core()
    out["openvino"] = list(core.available_devices)
    for dev in out["openvino"]:
        try:
            out["names"][dev] = str(core.get_property(dev, "FULL_DEVICE_NAME"))
        except Exception:
            pass
except Exception:
    pass
try:
    import onnxruntime
    out["onnx"] = list(onnxruntime.get_available_providers())
except Exception:
    pass
print(json.dumps(out))
"""

# Run in Frigate's Python: argv = kind, model path, runs. Prints the median milliseconds of one inference.
BENCH_SCRIPT = r"""
import statistics, sys, time
import numpy as np
kind, path, runs = sys.argv[1], sys.argv[2], int(sys.argv[3])
def dims(shape):
    return [d if isinstance(d, int) and d > 0 else 1 for d in shape]
if kind == "nvidia":
    import onnxruntime
    sess = onnxruntime.InferenceSession(path, providers=["CUDAExecutionProvider"])
    if "CUDAExecutionProvider" not in sess.get_providers():
        raise SystemExit("CUDA provider not active")
    inp = sess.get_inputs()[0]
    data = np.zeros(dims(inp.shape), dtype=np.float32)
    run = lambda: sess.run(None, {inp.name: data})
else:
    try:
        from openvino import Core
    except ImportError:
        from openvino.runtime import Core
    device = {"igpu": "GPU", "npu": "NPU", "cpu": "CPU"}[kind]
    core = Core()
    compiled = core.compile_model(core.read_model(path), device)
    shape = dims([d.get_length() if d.is_static else 1 for d in compiled.input(0).partial_shape])
    data = np.zeros(shape, dtype=np.float32)
    run = lambda: compiled([data])
run()
times = []
for _ in range(runs):
    t = time.perf_counter()
    run()
    times.append((time.perf_counter() - t) * 1000.0)
print(round(statistics.median(times), 1))
"""


def list_nodes() -> Dict[str, List[str]]:
    """Device nodes in the container: Intel render nodes, NPU nodes, NVIDIA nodes."""
    return {"dri": sorted(glob.glob("/dev/dri/renderD*")),
            "accel": sorted(glob.glob("/dev/accel/accel*")),
            "nvidia": sorted(p for p in glob.glob("/dev/nvidia*") if p != "/dev/nvidia-caps")}


def nvidia_name() -> Optional[str]:
    """The GPU's model name from the driver's proc entry, when the container sees it."""
    for path in sorted(glob.glob("/proc/driver/nvidia/gpus/*/information")):
        try:
            for line in Path(path).read_text().splitlines():
                if line.startswith("Model:"):
                    return line.split(":", 1)[1].strip() or None
        except OSError:
            continue
    return None


def probe_runtimes() -> Dict[str, Any]:
    """{"openvino": [devices] | None, "onnx": [providers] | None, "names": {...}} from Frigate's Python."""
    try:
        done = subprocess.run([FRIGATE_PYTHON, "-c", PROBE_SCRIPT], capture_output=True, text=True,
                              timeout=PROBE_TIMEOUT_S, check=True)
        data = json.loads(done.stdout.strip().splitlines()[-1])
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        log.warning("Could not ask OpenVINO / ONNX Runtime for devices: %s", exc)
        return {}


def run_bench(kind: str, model: str) -> Optional[float]:
    """Milliseconds per detection on a device, in Frigate's Python (None: it failed)."""
    try:
        done = subprocess.run([FRIGATE_PYTHON, "-c", BENCH_SCRIPT, kind, model, str(BENCH_RUNS)],
                              capture_output=True, text=True, timeout=BENCH_TIMEOUT_S, check=True)
        return float(done.stdout.strip().splitlines()[-1])
    except Exception as exc:
        log.warning("Speed test on %s failed: %s", kind, str(exc)[:200])
        return None


class HardwareManager:
    """The owner's choice, the detected devices, and the plan FrigateBridge writes into Frigate's config."""

    def __init__(self, path: Path = HARDWARE_FILE, model_file: Path = Path("/config/model_cache") / hw.YOLOV9_FILE,
                 nodes: Callable[[], Dict[str, List[str]]] = list_nodes,
                 runtimes: Callable[[], Dict[str, Any]] = probe_runtimes,
                 gpu_name: Callable[[], Optional[str]] = nvidia_name,
                 bench: Callable[[str, str], Optional[float]] = run_bench,
                 model_ready: Optional[Callable[[Path], bool]] = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.path = Path(path)
        self.model_file = Path(model_file)
        self._nodes, self._runtimes, self._gpu_name, self._bench = nodes, runtimes, gpu_name, bench
        self._model_ready = model_ready or _default_model_ready
        self._clock = clock
        self._lock = threading.RLock()  # facts and the file
        self._facts: Optional[Dict[str, Any]] = None
        self._facts_at = 0.0
        self.tested: Dict[str, Optional[float]] = {}  # device id -> ms per detection (last test)
        self.applied: Dict[str, Any] = {}  # what the last plan() chose, for the status

    # --- the choice (file) -----------------------------------------------------
    def load(self) -> Dict[str, str]:
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError):
            log.error("Cannot read %s: using Automatic", self.path)
            data = {}
        data = data if isinstance(data, dict) else {}
        return {"detection": hw.normalise_choice(data.get("detection")),
                "decoding": hw.normalise_choice(data.get("decoding"))}

    def save(self, choice: Dict[str, str]) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(choice, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            finally:
                if tmp.exists():
                    tmp.unlink()

    # --- devices ---------------------------------------------------------------
    def facts(self, refresh: bool = False) -> Dict[str, Any]:
        """The detected facts, cached for FACTS_TTL_S. The first call probes (a few seconds), so the
        first config write already knows the hardware instead of falling back to the CPU."""
        with self._lock:
            if refresh or self._facts is None or self._clock() - self._facts_at > FACTS_TTL_S:
                facts: Dict[str, Any] = {}
                try:
                    facts.update(self._nodes())
                    runtimes = self._runtimes() or {}
                    facts.update({k: runtimes.get(k) for k in ("openvino", "onnx")})
                    facts["runtimeNames"] = runtimes.get("names") or {}
                except Exception:
                    log.exception("Hardware detection failed: using the CPU only")
                self._facts, self._facts_at = facts, self._clock()
            return dict(self._facts)

    def devices(self, refresh: bool = False) -> List[Dict[str, Any]]:
        facts = self.facts(refresh)
        facts["model_ready"] = self._model_ready(self.model_file)
        facts["names"] = self._names(facts)
        devices = hw.build_devices(facts)
        for dev in devices:
            dev["detectMs"] = self.tested.get(dev["id"])
        return devices

    def _names(self, facts: Dict[str, Any]) -> Dict[str, str]:
        names: Dict[str, str] = {}
        listed = facts.get("runtimeNames") if isinstance(facts.get("runtimeNames"), dict) else {}
        for dev, ov in (("igpu", "GPU"), ("npu", "NPU"), ("cpu", "CPU")):
            for key in sorted(listed):
                if key.split(".")[0] == ov and listed[key]:
                    names.setdefault(dev, str(listed[key]))
        gpu = self._gpu_name() if facts.get("nvidia") else None
        if gpu:
            names["nvidia"] = gpu
        return names

    # --- plan for the Frigate config ------------------------------------------
    def plan(self) -> Dict[str, Any]:
        """What FrigateBridge writes: detectors, hwaccel_args, whether the model must be YOLOv9, and the
        devices in use. A chosen device that is not available now falls back to Automatic."""
        choice = self.load()
        devices = self.devices()
        det, det_fell = hw.resolve(choice["detection"], devices, "detection")
        dec, dec_fell = hw.resolve(choice["decoding"], devices, "decoding")
        self.applied = {"detection": det, "decoding": dec}
        if det_fell or dec_fell:
            log.warning("Chosen hardware is not available (%s): using %s for detection, %s for decoding",
                        choice, det, dec)
        return {"detectors": hw.detectors_for(det), "hwaccel": hw.hwaccel_for(dec), "needsYolov9": det == "nvidia",
                "detection": det, "decoding": dec}

    # --- API -------------------------------------------------------------------
    def state(self, refresh: bool = False) -> Dict[str, Any]:
        choice = self.load()
        devices = self.devices(refresh)
        det, det_fell = hw.resolve(choice["detection"], devices, "detection")
        dec, dec_fell = hw.resolve(choice["decoding"], devices, "decoding")
        return {"devices": devices,
                "detection": {"choice": choice["detection"], "using": det,
                              "detectMs": self.tested.get(det), "fellBack": det_fell},
                "decoding": {"choice": choice["decoding"], "using": dec, "fellBack": dec_fell}}

    def check(self, body: Dict[str, Any]) -> Dict[str, str]:
        """The new choice from a POST body (a missing key keeps the stored one). ValueError: bad value;
        LookupError: not available (409)."""
        if not isinstance(body, dict) or not ({"detection", "decoding"} & set(body)):
            raise ValueError('send {"detection": ..., "decoding": ...}')
        new = self.load()
        devices = self.devices(refresh=True)
        for role in ("detection", "decoding"):
            if role not in body:
                continue
            value = body[role]
            if value not in hw.CHOICES:
                raise ValueError(f"{role}: one of {', '.join(hw.CHOICES)}")
            if not hw.is_available(value, devices, role):
                raise LookupError(f"{role}: {hw.missing_text(value, devices, role)}")
            new[role] = value
        return new

    def test(self) -> Dict[str, Optional[float]]:
        """Time the model on each available device (OpenVINO's SSDLite; the YOLOv9 ONNX on NVIDIA)."""
        results: Dict[str, Optional[float]] = {}
        for dev in self.devices(refresh=True):
            if not dev["available"]:
                continue
            model = str(self.model_file) if dev["id"] == "nvidia" else OPENVINO_MODEL
            results[dev["id"]] = self._bench(dev["id"], model)
        self.tested = results
        return results


def _default_model_ready(path: Path) -> bool:
    try:
        return Path(path).stat().st_size >= 1_000_000
    except OSError:
        return False


def build_router(manager: HardwareManager, frigate: Any = None) -> APIRouter:
    router = APIRouter()

    @router.get("/api/hardware")
    def get_hardware():
        try:
            return manager.state(refresh=True)
        except Exception as exc:
            log.exception("GET /api/hardware failed")
            raise HTTPException(500, f"hardware detection failed: {exc}")

    @router.post("/api/hardware")
    def set_hardware(body: Dict[str, Any] = Body(...)):
        try:
            new = manager.check(body)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except LookupError as exc:
            raise HTTPException(409, str(exc))
        manager.save(new)
        out: Dict[str, Any] = {"applied": False, "restarted": False}
        if frigate is not None:
            before = frigate.restarts
            try:
                frigate.sync_once()
                out["applied"] = True
                out["restarted"] = frigate.restarts > before
            except Exception as exc:
                # The choice is saved; the config sync retries every few seconds.
                log.exception("Applying the hardware choice failed")
                out["error"] = f"saved, but Frigate's config was not written yet: {exc}"
        return {**manager.state(), **out}

    @router.post("/api/hardware/test")
    def test_hardware():
        manager.test()
        return manager.state()

    return router
