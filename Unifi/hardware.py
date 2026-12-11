"""Hardware for Frigate's detection and video decoding (docs/frigate.md, "Hardware").

Pure functions, no I/O: Web/hardware_api.py collects the facts (device nodes in the container, what
OpenVINO and ONNX Runtime list) and the owner's choice; this module turns them into devices (available
or not, and what is missing), resolves "auto" and builds the Frigate sections:

  detection  igpu / npu / cpu -> OpenVINO detector, device GPU / NPU / CPU
             nvidia           -> Frigate's ONNX detector, device CUDA (needs the YOLOv9 ONNX file)
  decoding   igpu -> ffmpeg hwaccel_args preset-vaapi, nvidia -> preset-nvidia, cpu -> none

"Available" means usable now, not only present: the device is in the container and the runtime lists it.
Automatic picks, in order: Intel iGPU, Intel NPU, NVIDIA GPU, CPU (the NPU does not decode).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

CHOICES = ("auto", "igpu", "npu", "nvidia", "cpu")
DEVICE_ORDER = ("igpu", "npu", "nvidia", "cpu")
DECODERS = ("igpu", "nvidia", "cpu")  # the NPU only detects
DEFAULT_NAMES = {"igpu": "Intel iGPU", "npu": "Intel NPU", "nvidia": "NVIDIA GPU", "cpu": "CPU"}
OPENVINO_DEVICE = {"igpu": "GPU", "npu": "NPU", "cpu": "CPU"}
ONNX_PROVIDERS = ("CUDAExecutionProvider", "TensorrtExecutionProvider")
HWACCEL = {"igpu": "preset-vaapi", "nvidia": "preset-nvidia", "cpu": None}
YOLOV9_FILE = "yolov9-s-320.onnx"


def normalise_choice(value: Any, default: str = "auto") -> str:
    return value if value in CHOICES else default


def _openvino_has(facts: Dict[str, Any], prefix: str) -> Optional[bool]:
    """Whether OpenVINO lists a device starting with prefix (GPU, GPU.0, NPU); None: it could not be asked."""
    listed = facts.get("openvino")
    if not isinstance(listed, list):
        return None
    return any(isinstance(d, str) and d.split(".")[0] == prefix for d in listed)


def _onnx_has_cuda(facts: Dict[str, Any]) -> Optional[bool]:
    listed = facts.get("onnx")
    if not isinstance(listed, list):
        return None
    return any(p in listed for p in ONNX_PROVIDERS)


def _status(available: bool, missing: Optional[str]) -> Dict[str, Any]:
    return {"available": available, "missing": None if available else missing}


def _igpu(facts: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    if not facts.get("dri"):
        no_node = "add /dev/dri to the container's devices"
        return _status(False, no_node), _status(False, no_node)
    decode = _status(True, None)
    if _openvino_has(facts, "GPU") is False:
        return _status(False, "OpenVINO does not list the GPU: check the Intel compute runtime in the image"), decode
    return _status(True, None), decode


def _npu(facts: Dict[str, Any]) -> Dict[str, Any]:
    if not facts.get("accel"):
        return _status(False, "add /dev/accel/accel0 to the container's devices")
    if _openvino_has(facts, "NPU") is False:
        return _status(False, "OpenVINO does not list the NPU: add Intel's NPU user-space driver to the image")
    return _status(True, None)


def _nvidia(facts: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    if not facts.get("nvidia"):
        no_gpu = "pass the NVIDIA GPU to the container and use the NVIDIA image"
        return _status(False, no_gpu), _status(False, no_gpu)
    decode = _status(True, None)
    if _onnx_has_cuda(facts) is False:
        return _status(False, "ONNX Runtime has no CUDA provider: use the NVIDIA image"), decode
    if not facts.get("model_ready"):
        return _status(False, f"put {YOLOV9_FILE} in Frigate's model_cache folder (docs/frigate.md)"), decode
    return _status(True, None), decode


def build_devices(facts: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The four devices with what is available. facts: dri / accel / nvidia (device nodes found, lists),
    openvino / onnx (what the runtimes list, None when they could not be asked: then the device nodes
    alone decide), names (id -> model name), model_ready (the YOLOv9 ONNX file is usable).

    Each device: id, name, kind, available / missing (for detection), decode (available / missing, null
    when the device cannot decode), detectMs and busy (null here; the caller fills them in)."""
    igpu_det, igpu_dec = _igpu(facts)
    nv_det, nv_dec = _nvidia(facts)
    status = {"igpu": (igpu_det, igpu_dec), "npu": (_npu(facts), None),
              "nvidia": (nv_det, nv_dec), "cpu": (_status(True, None), _status(True, None))}
    names = facts.get("names") if isinstance(facts.get("names"), dict) else {}
    out = []
    for dev in DEVICE_ORDER:
        det, dec = status[dev]
        out.append({"id": dev, "name": str(names.get(dev) or DEFAULT_NAMES[dev]), "kind": dev,
                    "available": det["available"], "missing": det["missing"], "decode": dec,
                    "detectMs": None, "busy": None})
    return out


def is_available(choice: str, devices: List[Dict[str, Any]], role: str) -> bool:
    """Whether the choice can be used for role ("detection" or "decoding"). Automatic always can."""
    if choice == "auto":
        return True
    dev = next((d for d in devices if d["id"] == choice), None)
    if dev is None:
        return False
    if role == "decoding":
        return bool(dev.get("decode") and dev["decode"]["available"])
    return bool(dev["available"])


def missing_text(choice: str, devices: List[Dict[str, Any]], role: str) -> str:
    dev = next((d for d in devices if d["id"] == choice), None)
    if dev is None:
        return "unknown device"
    if role == "decoding":
        return (dev.get("decode") or {}).get("missing") or f"{dev['name']} cannot decode video"
    return dev.get("missing") or ""


def resolve(choice: str, devices: List[Dict[str, Any]], role: str) -> Tuple[str, bool]:
    """(device id in use, fell back). Automatic takes the first available device in the order above;
    a chosen device that is not available now (a container started without it) falls back to Automatic
    instead of leaving Frigate without a detector."""
    choice = normalise_choice(choice)
    if choice != "auto" and is_available(choice, devices, role):
        return choice, False
    order = DEVICE_ORDER if role == "detection" else DECODERS
    for dev in order:
        if is_available(dev, devices, role):
            return dev, choice != "auto"
    return "cpu", choice != "auto"


def detectors_for(device: str) -> Dict[str, Any]:
    """Frigate's `detectors` section for a device id."""
    if device == "nvidia":
        return {"onnx": {"type": "onnx", "device": "CUDA"}}
    return {"ov": {"type": "openvino", "device": OPENVINO_DEVICE.get(device, "CPU")}}


def hwaccel_for(device: str) -> Optional[str]:
    """ffmpeg `hwaccel_args` for a decoding device id (None: decode on the CPU)."""
    return HWACCEL.get(device)
