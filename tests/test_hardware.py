"""Hardware choice for Frigate (Unifi/hardware.py, Web/hardware_api.py): fake devices and runtimes only."""
import json
import os
from types import SimpleNamespace

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from Unifi import frigate_config as FC
from Unifi import hardware as hw
from Web.frigate_bridge import FrigateBridge
from Web.hardware_api import HardwareManager, build_router

FULL = {"dri": ["/dev/dri/renderD128"], "accel": ["/dev/accel/accel0"], "nvidia": ["/dev/nvidia0"],
        "openvino": ["CPU", "GPU", "NPU"], "onnx": ["CUDAExecutionProvider", "CPUExecutionProvider"],
        "model_ready": True}


def ids(devices, key="available"):
    return {d["id"]: d[key] for d in devices}


def test_everything_available():
    devs = hw.build_devices(FULL)
    assert [d["id"] for d in devs] == ["igpu", "npu", "nvidia", "cpu"]
    assert all(d["available"] and d["missing"] is None for d in devs)
    assert devs[1]["decode"] is None  # the NPU does not decode


def test_nothing_but_cpu_says_what_is_missing():
    devs = {d["id"]: d for d in hw.build_devices({"model_ready": False})}
    assert ids(devs.values()) == {"igpu": False, "npu": False, "nvidia": False, "cpu": True}
    assert "/dev/dri" in devs["igpu"]["missing"]
    assert "/dev/accel/accel0" in devs["npu"]["missing"]
    assert "NVIDIA image" in devs["nvidia"]["missing"]
    assert devs["cpu"]["missing"] is None


def test_device_present_but_runtime_does_not_list_it():
    facts = {**FULL, "openvino": ["CPU"], "onnx": ["CPUExecutionProvider"], "model_ready": False}
    devs = {d["id"]: d for d in hw.build_devices(facts)}
    assert not devs["igpu"]["available"] and "OpenVINO does not list the GPU" in devs["igpu"]["missing"]
    assert devs["igpu"]["decode"]["available"]  # decoding only needs the render node
    assert not devs["npu"]["available"] and "NPU user-space driver" in devs["npu"]["missing"]
    assert not devs["nvidia"]["available"] and "CUDA" in devs["nvidia"]["missing"]
    assert devs["nvidia"]["decode"]["available"]


def test_nvidia_detection_needs_the_onnx_model():
    devs = {d["id"]: d for d in hw.build_devices({**FULL, "model_ready": False})}
    assert not devs["nvidia"]["available"] and hw.YOLOV9_FILE in devs["nvidia"]["missing"]


def test_runtimes_not_asked_device_nodes_decide():
    devs = hw.build_devices({"dri": ["x"], "accel": [], "nvidia": [], "openvino": None, "onnx": None})
    assert ids(devs) == {"igpu": True, "npu": False, "nvidia": False, "cpu": True}


def test_gpu_dot_names_count():
    devs = hw.build_devices({**FULL, "openvino": ["CPU", "GPU.0"]})
    assert devs[0]["available"]


def test_automatic_order():
    devs = hw.build_devices(FULL)
    assert hw.resolve("auto", devs, "detection") == ("igpu", False)
    assert hw.resolve("auto", devs, "decoding") == ("igpu", False)
    no_igpu = hw.build_devices({**FULL, "dri": []})
    assert hw.resolve("auto", no_igpu, "detection") == ("npu", False)
    assert hw.resolve("auto", no_igpu, "decoding") == ("nvidia", False)
    only_nvidia = hw.build_devices({**FULL, "dri": [], "accel": []})
    assert hw.resolve("auto", only_nvidia, "detection") == ("nvidia", False)
    assert hw.resolve("auto", hw.build_devices({}), "detection") == ("cpu", False)
    assert hw.resolve("auto", hw.build_devices({}), "decoding") == ("cpu", False)


def test_choice_falls_back_when_gone():
    devs = hw.build_devices({"model_ready": False})
    assert hw.resolve("nvidia", devs, "detection") == ("cpu", True)
    assert hw.resolve("garbage", devs, "detection") == ("cpu", False)
    assert not hw.is_available("npu", devs, "decoding")


def test_frigate_sections():
    assert hw.detectors_for("igpu") == FC.DETECTOR
    assert hw.detectors_for("npu") == {"ov": {"type": "openvino", "device": "NPU"}}
    assert hw.detectors_for("cpu") == {"ov": {"type": "openvino", "device": "CPU"}}
    assert hw.detectors_for("nvidia") == {"onnx": {"type": "onnx", "device": "CUDA"}}
    assert [hw.hwaccel_for(d) for d in ("igpu", "nvidia", "cpu")] == ["preset-vaapi", "preset-nvidia", None]


def test_build_config_defaults_unchanged_and_choice_applied():
    base = FC.build_config({}, {})
    assert base["detectors"] == FC.DETECTOR and base["ffmpeg"]["hwaccel_args"] == "preset-vaapi"
    cpu = FC.build_config(base, {}, detectors=hw.detectors_for("cpu"), hwaccel=None)
    assert "hwaccel_args" not in cpu["ffmpeg"] and cpu["detectors"]["ov"]["device"] == "CPU"
    assert FC.plan_changes(base, cpu)["restart"] is True
    nv = FC.build_config(cpu, {}, FC.detector_model(True), detectors=hw.detectors_for("nvidia"), hwaccel="preset-nvidia")
    assert nv["ffmpeg"]["hwaccel_args"] == "preset-nvidia" and "onnx" in nv["detectors"]
    # Other ffmpeg settings are kept.
    kept = FC.build_config({"ffmpeg": {"retry_interval": 10}}, {}, hwaccel=None)
    assert kept["ffmpeg"] == {"retry_interval": 10}


def make(tmp_path, facts=None, **kw):
    facts = FULL if facts is None else facts
    nodes = {k: facts.get(k, []) for k in ("dri", "accel", "nvidia")}
    runtimes = {"openvino": facts.get("openvino"), "onnx": facts.get("onnx"),
                "names": {"GPU": "Test iGPU", "NPU": "Test NPU", "CPU": "Test CPU"}}
    model = tmp_path / "yolo.onnx"
    if facts.get("model_ready"):
        model.write_bytes(b"x" * 1_000_001)
    calls = SimpleNamespace(nodes=0, runtimes=0, bench=[])

    def count_nodes():
        calls.nodes += 1
        return nodes

    def count_runtimes():
        calls.runtimes += 1
        return runtimes

    def bench(kind, path):
        calls.bench.append((kind, path))
        return {"igpu": 8.0, "npu": 12.0, "nvidia": 3.5, "cpu": 40.0}[kind]

    mgr = HardwareManager(tmp_path / "hardware.json", model, nodes=count_nodes, runtimes=count_runtimes,
                          gpu_name=lambda: "Test NVIDIA", bench=bench, **kw)
    mgr.calls = calls
    return mgr


def test_no_file_means_automatic(tmp_path):
    mgr = make(tmp_path)
    assert mgr.load() == {"detection": "auto", "decoding": "auto"}
    state = mgr.state()
    assert state["detection"] == {"choice": "auto", "using": "igpu", "detectMs": None, "fellBack": False}
    assert state["decoding"]["using"] == "igpu"
    assert {d["id"]: d["name"] for d in state["devices"]} == {
        "igpu": "Test iGPU", "npu": "Test NPU", "nvidia": "Test NVIDIA", "cpu": "Test CPU"}
    plan = mgr.plan()  # today's behaviour on an iGPU box: nothing changes after a deploy
    assert plan["detectors"] == FC.DETECTOR and plan["hwaccel"] == "preset-vaapi" and not plan["needsYolov9"]


def test_corrupt_file_is_automatic(tmp_path):
    mgr = make(tmp_path)
    (tmp_path / "hardware.json").write_text("{nope")
    assert mgr.load() == {"detection": "auto", "decoding": "auto"}
    (tmp_path / "hardware.json").write_text(json.dumps({"detection": "tpu", "decoding": "cpu"}))
    assert mgr.load() == {"detection": "auto", "decoding": "cpu"}


def test_save_is_private_and_atomic(tmp_path):
    mgr = make(tmp_path)
    mgr.save({"detection": "cpu", "decoding": "auto"})
    path = tmp_path / "hardware.json"
    assert oct(os.stat(path).st_mode & 0o777) == "0o600" and not (tmp_path / "hardware.json.tmp").exists()
    assert mgr.load() == {"detection": "cpu", "decoding": "auto"}


def test_plan_for_each_choice(tmp_path):
    mgr = make(tmp_path)
    mgr.save({"detection": "nvidia", "decoding": "nvidia"})
    plan = mgr.plan()
    assert plan["detectors"] == {"onnx": {"type": "onnx", "device": "CUDA"}} and plan["needsYolov9"]
    assert plan["hwaccel"] == "preset-nvidia"
    mgr.save({"detection": "cpu", "decoding": "cpu"})
    plan = mgr.plan()
    assert plan["detectors"]["ov"]["device"] == "CPU" and plan["hwaccel"] is None


def test_plan_falls_back_when_the_choice_is_gone(tmp_path):
    mgr = make(tmp_path, {"model_ready": False})
    mgr.save({"detection": "npu", "decoding": "igpu"})
    plan = mgr.plan()
    assert (plan["detection"], plan["decoding"]) == ("cpu", "cpu")
    assert mgr.state()["detection"]["fellBack"] is True


def test_facts_are_cached(tmp_path):
    now = [0.0]
    mgr = make(tmp_path, clock=lambda: now[0])
    mgr.plan()
    mgr.plan()
    assert mgr.calls.runtimes == 1
    now[0] = 1000.0
    mgr.plan()
    assert mgr.calls.runtimes == 2
    mgr.state(refresh=True)
    assert mgr.calls.runtimes == 3


def test_detection_failure_means_cpu_not_a_crash(tmp_path):
    def boom():
        raise RuntimeError("no")
    mgr = HardwareManager(tmp_path / "h.json", tmp_path / "m.onnx", nodes=boom)
    assert mgr.plan()["detection"] == "cpu"


# --- API -----------------------------------------------------------------------
class FakeFrigate:
    def __init__(self, restart=False):
        self.restarts, self.syncs, self._restart = 0, 0, restart

    def sync_once(self):
        self.syncs += 1
        if self._restart:
            self.restarts += 1
        return True


def client(mgr, frigate=None):
    app = FastAPI()
    app.include_router(build_router(mgr, frigate))
    return TestClient(app)


def test_get_hardware_shape(tmp_path):
    body = client(make(tmp_path)).get("/api/hardware").json()
    assert set(body) == {"devices", "detection", "decoding"}
    dev = body["devices"][0]
    assert {"id", "name", "kind", "available", "missing", "detectMs", "busy"} <= set(dev)
    assert body["detection"]["choice"] == "auto" and body["detection"]["using"] == "igpu"


def test_post_saves_and_applies(tmp_path):
    mgr, fr = make(tmp_path), FakeFrigate(restart=True)
    r = client(mgr, fr).post("/api/hardware", json={"detection": "npu", "decoding": "cpu"})
    assert r.status_code == 200
    body = r.json()
    assert mgr.load() == {"detection": "npu", "decoding": "cpu"}
    assert fr.syncs == 1 and body["applied"] and body["restarted"]
    assert body["detection"] == {"choice": "npu", "using": "npu", "detectMs": None, "fellBack": False}
    assert body["decoding"]["using"] == "cpu"


def test_post_one_role_keeps_the_other(tmp_path):
    mgr = make(tmp_path)
    mgr.save({"detection": "cpu", "decoding": "igpu"})
    assert client(mgr).post("/api/hardware", json={"decoding": "auto"}).status_code == 200
    assert mgr.load() == {"detection": "cpu", "decoding": "auto"}


def test_post_unavailable_is_409_and_saves_nothing(tmp_path):
    mgr, fr = make(tmp_path, {"dri": ["x"], "openvino": ["GPU"], "onnx": [], "model_ready": False}), FakeFrigate()
    c = client(mgr, fr)
    r = c.post("/api/hardware", json={"detection": "npu"})
    assert r.status_code == 409 and "/dev/accel/accel0" in r.json()["detail"]
    assert c.post("/api/hardware", json={"decoding": "npu"}).status_code == 409  # the NPU cannot decode
    assert c.post("/api/hardware", json={"detection": "auto", "decoding": "nvidia"}).status_code == 409
    assert not (tmp_path / "hardware.json").exists() and fr.syncs == 0


def test_post_bad_body_is_400(tmp_path):
    c = client(make(tmp_path))
    assert c.post("/api/hardware", json={}).status_code == 400
    assert c.post("/api/hardware", json={"detection": "tpu"}).status_code == 400


def test_post_without_frigate_only_saves(tmp_path):
    mgr = make(tmp_path)
    body = client(mgr).post("/api/hardware", json={"detection": "cpu"}).json()
    assert body["applied"] is False and mgr.load()["detection"] == "cpu"


def test_post_sync_failure_keeps_the_choice(tmp_path):
    class Broken(FakeFrigate):
        def sync_once(self):
            raise RuntimeError("disk full")
    mgr = make(tmp_path)
    r = client(mgr, Broken()).post("/api/hardware", json={"detection": "cpu"})
    assert r.status_code == 200 and not r.json()["applied"] and "disk full" in r.json()["error"]
    assert mgr.load()["detection"] == "cpu"


def test_speed_test(tmp_path):
    mgr = make(tmp_path, {**FULL, "accel": []})
    body = client(mgr).post("/api/hardware/test").json()
    assert [k for k, _ in mgr.calls.bench] == ["igpu", "nvidia", "cpu"]  # the unavailable NPU is skipped
    assert dict(mgr.calls.bench)["igpu"].endswith("ssdlite_mobilenet_v2.xml")
    assert dict(mgr.calls.bench)["nvidia"].endswith("yolo.onnx")
    ms = {d["id"]: d["detectMs"] for d in body["devices"]}
    assert ms == {"igpu": 8.0, "npu": None, "nvidia": 3.5, "cpu": 40.0}
    assert body["detection"]["detectMs"] == 8.0  # what Automatic uses


# --- the Frigate config sync -------------------------------------------------------
def bridge(tmp_path, mgr):
    camdir = tmp_path / "cams"
    camdir.mkdir(exist_ok=True)
    cfg = tmp_path / "frigate.yml"
    fb = FrigateBridge(SimpleNamespace(), camdir, frigate_config=cfg, restart=lambda: True,
                       live_update=lambda t: True, frigate_up=lambda: True,
                       model_file=tmp_path / "no-model.onnx", hardware=mgr)
    return fb, cfg


def test_sync_writes_the_chosen_hardware(tmp_path):
    mgr = make(tmp_path)
    fb, cfg = bridge(tmp_path, mgr)
    assert fb.sync_once() is True
    written = yaml.safe_load(cfg.read_text())
    assert written["detectors"] == FC.DETECTOR and written["ffmpeg"]["hwaccel_args"] == "preset-vaapi"
    assert fb.sync_once() is False  # nothing changed: no restart
    before = fb.restarts
    mgr.save({"detection": "cpu", "decoding": "cpu"})
    assert fb.sync_once() is True and fb.restarts == before + 1
    written = yaml.safe_load(cfg.read_text())
    assert written["detectors"]["ov"]["device"] == "CPU" and "hwaccel_args" not in written["ffmpeg"]
    assert written["model"]["path"].endswith("ssdlite_mobilenet_v2.xml")


def test_sync_nvidia_forces_the_onnx_model(tmp_path):
    mgr = make(tmp_path)
    mgr.save({"detection": "nvidia", "decoding": "nvidia"})
    fb, cfg = bridge(tmp_path, mgr)
    fb.sync_once()
    written = yaml.safe_load(cfg.read_text())
    assert written["detectors"] == {"onnx": {"type": "onnx", "device": "CUDA"}}
    assert written["model"]["model_type"] == "yolo-generic" and fb.model == "yolov9"
    assert written["ffmpeg"]["hwaccel_args"] == "preset-nvidia"


def test_sync_survives_a_failing_hardware_manager(tmp_path):
    class Broken:
        applied = {}

        def plan(self):
            raise RuntimeError("boom")
    fb, cfg = bridge(tmp_path, Broken())
    assert fb.sync_once() is True
    assert yaml.safe_load(cfg.read_text())["detectors"] == FC.DETECTOR


def test_status_reports_the_hardware(tmp_path):
    mgr = make(tmp_path)
    fb, _ = bridge(tmp_path, mgr)
    fb.sync_once()
    assert fb.status()["hardware"] == {"detection": "igpu", "decoding": "igpu"}
