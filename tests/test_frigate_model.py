"""Frigate detector model: YOLOv9-s when its file is in Frigate's config volume, else the bundled SSDLite."""
import json
import os
import time
from types import SimpleNamespace

import yaml

from Unifi import frigate_config as FC
from Web.frigate_bridge import FrigateBridge, model_file_ready


def settings():
    return {"device": {"mac": "00:00:5E:00:53:02"}, "frigate": {"enabled": True},
            "streams": {"stream1": {"go2rtcChannel": "PTZ_sub", "width": 1280, "height": 720}}}


def test_detector_models():
    ssd = FC.detector_model(False)
    assert ssd == FC.MODEL and ssd["path"] == "/openvino-model/ssdlite_mobilenet_v2.xml"
    yolo = FC.detector_model(True)
    assert yolo == {"model_type": "yolo-generic", "width": 320, "height": 320, "input_tensor": "nchw",
                    "input_dtype": "float", "path": "/config/model_cache/yolov9-s-320.onnx",
                    "labelmap_path": "/labelmap/coco-80.txt", "labelmap": {5: "bus", 7: "truck"}}
    yolo["labelmap"][5] = "x"  # a copy: the constant is untouched
    assert FC.YOLOV9_MODEL["labelmap"][5] == "bus"
    # Every label the Bridge tracks is in the YOLOv9 labelmap (bus and truck through the override).
    assert {"bus", "truck"} <= set(FC.detector_model(True)["labelmap"].values())


def test_build_config_model_and_restart_plan():
    cams = {"ucp_a": {"detect": {"fps": 5}}}
    ssd = FC.build_config({}, cams)
    assert ssd["model"] == FC.MODEL and ssd["detectors"] == FC.DETECTOR
    yolo = FC.build_config(ssd, cams, FC.detector_model(True))
    assert yolo["model"]["model_type"] == "yolo-generic" and yolo["cameras"] == ssd["cameras"]
    assert FC.plan_changes(ssd, yolo) == {"restart": True, "topics": []}
    # Written as YAML and read back (int labelmap keys) it is the same: no second restart.
    assert FC.plan_changes(yaml.safe_load(yaml.safe_dump(yolo, sort_keys=False)), FC.build_config(yolo, cams, FC.detector_model(True))) == \
        {"restart": False, "topics": []}


def _model(path, age_s=120.0, size=1_000_001):
    with open(path, "wb") as f:
        f.truncate(size)
    t = time.time() - age_s
    os.utime(path, (t, t))
    return path


def test_model_file_ready(tmp_path):
    assert model_file_ready(tmp_path / "missing.onnx") is False
    assert model_file_ready(_model(tmp_path / "small.onnx", size=1000)) is False
    fresh = _model(tmp_path / "fresh.onnx", age_s=0)
    assert model_file_ready(fresh) is False and model_file_ready(fresh, settle=0) is True
    assert model_file_ready(_model(tmp_path / "ok.onnx")) is True


def test_bridge_switches_model_once(tmp_path):
    camdir = tmp_path / "cams"
    camdir.mkdir()
    (camdir / "00005E005302_Settings.json").write_text(json.dumps(settings()))
    cfg_file = tmp_path / "config.yml"
    model = tmp_path / "yolov9-s-320.onnx"
    restarts = []
    fb = FrigateBridge(SimpleNamespace(runtimes={}), camdir, frigate_config=cfg_file,
                       restart=lambda: restarts.append(1) or True, live_update=lambda t: True,
                       frigate_up=lambda: True, model_file=model)
    assert fb.sync_once() is True and fb.status()["model"] == "ssdlite" and len(restarts) == 1
    assert fb.sync_once() is False

    _model(model, age_s=0)  # still being copied: no switch yet
    assert fb.sync_once() is False and len(restarts) == 1
    _model(model)  # settled: switch, one restart
    assert fb.sync_once() is True and len(restarts) == 2 and fb.status()["model"] == "yolov9"
    written = yaml.safe_load(cfg_file.read_text())
    assert written["model"]["path"] == FC.YOLOV9_PATH and written["model"]["labelmap"] == {5: "bus", 7: "truck"}
    # After the restart (a new Bridge process) nothing changes, even if the file looks fresh.
    _model(model, age_s=0)
    fb2 = FrigateBridge(SimpleNamespace(runtimes={}), camdir, frigate_config=cfg_file,
                        restart=lambda: restarts.append(1) or True, live_update=lambda t: True,
                        frigate_up=lambda: True, model_file=model)
    assert fb2.sync_once() is False and fb.sync_once() is False and len(restarts) == 2

    model.unlink()  # model removed: back to SSDLite (one restart)
    assert fb.sync_once() is True and len(restarts) == 3 and yaml.safe_load(cfg_file.read_text())["model"] == FC.MODEL


def test_first_sync_after_a_deploy_picks_yolov9_directly(tmp_path):
    """A redeploy starts a new Bridge with the model file long in place: the first sync writes
    YOLOv9 straight away (file age from its mtime, no 30 s watch), never SSDLite first."""
    camdir = tmp_path / "cams"
    camdir.mkdir()
    (camdir / "00005E005302_Settings.json").write_text(json.dumps(settings()))
    cfg_file = tmp_path / "config.yml"
    model = _model(tmp_path / "yolov9-s-320.onnx", age_s=3600)
    fb = FrigateBridge(SimpleNamespace(runtimes={}), camdir, frigate_config=cfg_file,
                       restart=lambda: True, live_update=lambda t: True, frigate_up=lambda: False,
                       model_file=model)
    assert fb.sync_once() is True and fb.status()["model"] == "yolov9"  # one write, YOLOv9
    assert yaml.safe_load(cfg_file.read_text())["model"]["path"] == FC.YOLOV9_PATH
    # Same for a config Frigate already ran with SSDLite (e.g. the model was added while it was down):
    # one switch, at the first sync.
    cfg_file.write_text(yaml.safe_dump(FC.build_config({}, {}, FC.detector_model(False))))
    restarts = []
    fb = FrigateBridge(SimpleNamespace(runtimes={}), camdir, frigate_config=cfg_file,
                       restart=lambda: restarts.append(1) or True, live_update=lambda t: True,
                       frigate_up=lambda: True, model_file=model)
    assert fb.sync_once() is True and len(restarts) == 1
    assert yaml.safe_load(cfg_file.read_text())["model"]["path"] == FC.YOLOV9_PATH
    assert fb.sync_once() is False and len(restarts) == 1
