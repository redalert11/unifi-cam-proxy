"""Protect crossing lines and loiter zones on Frigate detections (Unifi/frigate_lines.py).

Payload shapes are Protect 7.3.74's: ChangeSmartDetectSettings lines / loiterZones from the zone probe
(a live zone probe), EventSmartDetect linesStatus / loiterZonesStatus
as Protect accepts them (docs/frigate.md, "Crossing lines and loiter zones")."""
import json
import math
from types import SimpleNamespace

import pytest
import yaml

from Unifi import frigate_config as FC
from Unifi import frigate_lines as FL
from Unifi import snapshot_crops as SC
from Unifi.frigate_lines import FrigateLineLoiterTranslator, Line, LineSpec, LoiterSpec
from Web.frigate_bridge import FrigateBridge

# 16:9 like Driveway's Tapo sub stream, 4:3 like the Front Door camera's sub stream, and an odd size.
SIZES = [(1280, 720), (640, 480), (1001, 333)]
FULL = [0, 0, 1000, 0, 1000, 1000, 0, 1000]


def protect_line(x1, y1, x2, y2):
    """Protect's wire coord for a line: the two points and point A (midpoint + (dy, -dx)), 0..1000."""
    mx, my = (x1 + x2) / 2, (y1 + y2) / 2
    return [x1, y1, x2, y2, mx + (y2 - y1), my - (x2 - x1)]


def spec(coord, direction="both", types=("person", "vehicle", "animal"), sens=50, lid=1):
    return LineSpec(lid, tuple(float(v) for v in coord), direction, tuple(types), sens)


def px(pt, size):
    """Protect 0..1000 point -> detect pixels."""
    return (pt[0] * size[0] / 1000.0, pt[1] * size[1] / 1000.0)


def box_at(pt, size, w=40, h=120):
    """A box whose bottom centre is the pixel point pt."""
    x, y = pt
    return [x - w / 2, y - h, x + w / 2, y]


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.n = 0

    def now(self):
        return self.t

    def stream(self):
        self.n += 100
        return {"clockMonotonic": self.n, "clockStream": self.n, "clockStreamRate": 1000, "clockWall": 1_800_000_000_000 + self.n}


def translator(lines=(), loiter=(), size=(1280, 720), frames=None):
    c = Clock()
    t = FrigateLineLoiterTranslator(size[0], size[1], lines, loiter, clock=c.stream, now=c.now,
                                    on_frame=(lambda *a: frames.append(a)) if frames is not None else None)
    return t, c


def ev(kind, box, fid="a", label="person", score=0.8, zones=(), fp=False):
    return {"type": kind, "after": {"id": fid, "camera": "ucp_00005e005302", "label": label, "box": [round(v, 2) for v in box],
                                    "score": score, "top_score": score, "current_zones": list(zones), "false_positive": fp}}


def walk(t, c, size, start, end, steps=6, fid="a", label="person", score=0.8, dt=0.4):
    """Move an object's bottom centre from start to end (Protect units) in Frigate updates; all payloads."""
    out = []
    for i in range(steps + 1):
        f = i / steps
        pt = px((start[0] + f * (end[0] - start[0]), start[1] + f * (end[1] - start[1])), size)
        out += t.on_event(ev("new" if i == 0 else "update", box_at(pt, size), fid=fid, label=label, score=score))
        c.t += dt
    return out


# --- geometry ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("size", SIZES)
def test_line_scaled_by_each_cameras_detect_size(size):
    ln = Line.from_spec(spec(protect_line(200, 500, 800, 550)), *size)
    assert ln.a == pytest.approx((0.2 * size[0], 0.5 * size[1])) and ln.b == pytest.approx((0.8 * size[0], 0.55 * size[1]))
    # Point A as Protect sends it (the zone probe: [200, 500, 800, 550, 550, -75]) is on side A.
    assert ln.side_distance(px((550, -75), size)) > 0 and ln.side_distance(px((450, 1100), size)) < 0
    # The distance is in true pixels: a point 0.1 of the frame height straight above a horizontal line.
    flat = Line.from_spec(spec(protect_line(0, 500, 1000, 500)), *size)
    assert flat.side_distance((size[0] / 2, 0.4 * size[1])) == pytest.approx(0.1 * size[1])


def test_side_a_without_point_a_follows_protects_rule():
    with_a = Line.from_spec(spec(protect_line(300, 200, 700, 800)), 1280, 720)
    without = Line.from_spec(spec([300, 200, 700, 800]), 1280, 720)
    assert with_a.a_sign == without.a_sign
    # A point A on the other side (a different firmware's convention) flips side A.
    flipped = Line.from_spec(spec([300, 200, 700, 800, 300, 900]), 1280, 720)
    assert flipped.a_sign == -with_a.a_sign
    assert Line.from_spec(spec([500, 500, 500.2, 500.2]), 1280, 720) is None  # under a pixel


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("angle", range(0, 360, 15))
def test_crossing_direction_at_any_angle(size, angle):
    a = math.radians(angle)
    c, r = (500, 500), 300
    x1, y1 = c[0] - r * math.cos(a), c[1] - r * math.sin(a)
    x2, y2 = c[0] + r * math.cos(a), c[1] + r * math.sin(a)
    ln = Line.from_spec(spec(protect_line(x1, y1, x2, y2)), *size)
    # Points on Protect's A side and its mirror on the B side (in 0..1000 units, so on any aspect ratio).
    nx, ny = (y2 - y1) / (2 * r), -(x2 - x1) / (2 * r)
    pa = px((c[0] + 150 * nx, c[1] + 150 * ny), size)
    pb = px((c[0] - 150 * nx, c[1] - 150 * ny), size)
    assert ln.side_distance(pa) > 0 > ln.side_distance(pb)
    assert ln.crossing(pa, pb) == "A2B" and ln.crossing(pb, pa) == "B2A"
    # Crossing the infinite line beyond an end of the drawn segment is not a crossing.
    ex, ey = c[0] + 1.4 * r * math.cos(a), c[1] + 1.4 * r * math.sin(a)
    beyond = [px((ex + 100 * nx, ey + 100 * ny), size), px((ex - 100 * nx, ey - 100 * ny), size)]
    assert ln.crossing(*beyond) is None
    assert ln.crossing(pa, pa) is None


@pytest.mark.parametrize("size", SIZES)
def test_lines_near_frame_edges(size):
    # Corner to corner and full width at 97 % of the height (bottom centres reach the frame's last row).
    diag = Line.from_spec(spec(protect_line(0, 0, 1000, 1000)), *size)
    assert diag.crossing(px((990, 960), size), px((960, 990), size)) is not None
    low = Line.from_spec(spec(protect_line(0, 970, 1000, 970)), *size)
    band = FL.dead_band([0, 0, 40, 120], *size)
    assert size[1] - low.a[1] > band  # room to be clearly past the line before the frame ends
    assert low.crossing(px((2, 900), size), px((2, 1000), size), band) == "A2B"  # at the left edge
    t, c = translator([spec(protect_line(0, 970, 1000, 970))], size=size)
    out = walk(t, c, size, (998, 850), (998, 1000))
    assert [p["edgeType"] for p in out] == ["enter"] and out[0]["linesStatus"]["1"]["person"]["crosslineA2B"] == 1


# --- crossing detection: direction, types, debounce --------------------------------------------------

@pytest.mark.parametrize("size", SIZES)
def test_crossing_both_ways_with_direction_setting(size):
    horiz = protect_line(100, 500, 900, 500)  # side A is above (Protect: midpoint + (0, -800))
    t, c = translator([spec(horiz, "A2B")], size=size)
    assert [p["edgeType"] for p in walk(t, c, size, (500, 200), (500, 800))] == ["enter"]
    c.t += 5
    assert walk(t, c, size, (400, 800), (400, 200), fid="b") == []  # B->A: not counted on an A2B line
    t, c = translator([spec(horiz, "B2A")], size=size)
    assert walk(t, c, size, (500, 200), (500, 800)) == []
    assert [p["edgeType"] for p in walk(t, c, size, (400, 800), (400, 200), fid="b")] == ["enter"]
    t, c = translator([spec(horiz, "both")], size=size)
    out = walk(t, c, size, (500, 200), (500, 800)) + walk(t, c, size, (400, 800), (400, 200), fid="b")
    assert [p["edgeType"] for p in out] == ["enter", "moving"]
    assert out[-1]["linesStatus"]["1"]["person"] == {"crosslineA2B": 1, "crosslineB2A": 1,  # the event so far
                                                      "crosslineA2BAdd": 0, "crosslineB2AAdd": 1}  # the enter counted A2B


def test_object_types_and_sensitivity():
    horiz = protect_line(100, 500, 900, 500)
    t, c = translator([spec(horiz, types=("person",))])
    assert walk(t, c, (1280, 720), (500, 200), (500, 800), label="car") == []
    assert walk(t, c, (1280, 720), (500, 200), (500, 800), fid="b", label="umbrella") == []
    t, c = translator([spec(horiz, sens=0)])  # least sensitive: needs a score of 0.85
    assert walk(t, c, (1280, 720), (500, 200), (500, 800), score=0.8) == []
    out = walk(t, c, (1280, 720), (500, 200), (500, 800), fid="b", score=0.9)
    assert out[0]["objectTypes"] == ["person"] and out[0]["descriptors"][0]["confidenceLevel"] == 90
    t, c = translator([spec(horiz)])
    vehicle = walk(t, c, (1280, 720), (500, 200), (500, 800), label="truck")
    assert list(vehicle[0]["linesStatus"]["1"]) == ["vehicle", "level", "status"]


def test_debounce_jitter_on_the_line_and_cooldown():
    size = (1280, 720)
    t, c = translator([spec(protect_line(100, 500, 900, 500))], size=size)
    y = 0.5 * size[1]
    # Wobbling inside the dead band never decides a side.
    for dy in (-3, 3, -2, 2, -3, 3):
        assert t.on_event(ev("update", box_at((640, y + dy), size))) == []
    # Clearly above, then a slow crossing through the band: one count when it is clearly below.
    assert t.on_event(ev("update", box_at((640, y - 40), size))) == []
    assert t.on_event(ev("update", box_at((640, y - 1), size))) == []
    out = t.on_event(ev("update", box_at((640, y + 40), size)))
    assert [p["edgeType"] for p in out] == ["enter"] and t.crossings == 1
    # Back and forth within the cooldown: not counted again.
    c.t += 0.5
    assert t.on_event(ev("update", box_at((640, y - 40), size))) == []
    c.t += 0.5
    assert t.on_event(ev("update", box_at((640, y + 40), size))) == [] and t.crossings == 1
    # After the cooldown a real crossing counts again (same event, still running).
    c.t += FL.CROSS_COOLDOWN_S
    t.on_event(ev("update", box_at((640, y - 40), size)))
    assert t.crossings == 2
    # A false positive's track only moves its side; it is not counted.
    c.t += FL.CROSS_COOLDOWN_S
    assert t.on_event(ev("update", box_at((640, y + 40), size), fp=True)) == [] and t.crossings == 2


def test_going_round_the_end_is_not_a_crossing():
    size = (1280, 720)
    t, c = translator([spec(protect_line(400, 500, 600, 500))], size=size)
    assert walk(t, c, size, (800, 200), (800, 800)) == []  # beside the segment
    assert t.line_event is None


# --- line event payloads -------------------------------------------------------------------------------

def test_line_event_enter_moving_leave_payloads():
    size, frames = (1280, 720), []
    lines = [spec(protect_line(100, 500, 900, 500), lid=1), spec(protect_line(100, 300, 900, 300), "A2B", lid=2)]
    t, c = translator(lines, size=size, frames=frames)
    out = walk(t, c, size, (500, 400), (500, 700))  # crosses line 1 only
    enter = out[0]
    assert enter["edgeType"] == "enter" and "zonesStatus" not in enter and "loiterZonesStatus" not in enter
    assert enter["linesStatus"] == {"1": {"person": {"crosslineA2B": 1, "crosslineB2A": 0, "crosslineA2BAdd": 1,
                                                     "crosslineB2AAdd": 0}, "level": 80, "status": "enter"}}
    d = enter["descriptors"][0]
    assert d["lines"] == [1] and d["loiterZones"] == [] and d["objectType"] == "person" and d["trackerID"] == 1
    assert frames == [("line", 1, d["coord"])]
    moving = t.tick()
    assert [p["edgeType"] for p in moving] == ["moving"] and moving[0]["linesStatus"]["1"]["status"] == "moving"
    # A second object crosses line 2: it joins the running event, line 2 reports "enter".
    out = walk(t, c, size, (300, 100), (300, 400), fid="b", label="dog")
    assert [p["edgeType"] for p in out] == ["moving"]
    st = out[0]["linesStatus"]
    assert st["2"]["status"] == "enter" and st["1"]["status"] == "moving"
    assert st["2"]["animal"]["crosslineA2B"] == 1 and st["2"]["animal"]["crosslineA2BAdd"] == 0  # leave counts it
    assert st["1"]["person"]["crosslineA2BAdd"] == 0  # counted by the enter
    assert out[0]["objectTypes"] == ["animal", "person"]
    t.on_event(ev("end", box_at((0, 0), size)))  # the person's track ends; the event goes on
    assert [d["trackerID"] for d in t.tick()[0]["descriptors"]] == [2]
    c.t += FL.LINE_HOLD_S
    leave = t.tick()[0]
    assert leave["edgeType"] == "leave" and leave["descriptors"] == [] and leave["objectTypes"] == []
    assert {k: v["status"] for k, v in leave["linesStatus"].items()} == {"1": "leave", "2": "leave"}
    # DS adds the leave's *Add values to its counter: line 1 was counted by the enter, line 2 not yet.
    assert leave["linesStatus"]["1"]["person"] == {"crosslineA2B": 1, "crosslineB2A": 0,
                                                    "crosslineA2BAdd": 0, "crosslineB2AAdd": 0}
    assert leave["linesStatus"]["2"]["animal"] == {"crosslineA2B": 1, "crosslineB2A": 0,
                                                    "crosslineA2BAdd": 1, "crosslineB2AAdd": 0}
    snaps = leave["smartDetectSnapshots"]
    assert [s["smartDetectSnapshotType"] for s in snaps] == ["person", "animal"]
    assert all(s["smartDetectSnapshot"].startswith("smartdetectsnap_line_") for s in snaps)
    assert leave["smartDetectSnapshotFullFoV"] == "smartdetectsnap_line_00000001_fullfov.jpg"
    assert leave["trackerIDAttrMap"] == {"1": {"objectType": "person", "line": [1]}, "2": {"objectType": "animal", "line": [2]}}
    assert [p["eventId"] for p in (enter, *moving)] == [1, 2] and t.tick() == [] and t.line_event is None


def ds_counter(payloads, also_line_enter=False):
    """Protect 7.3.74 DS's line counter as seen live (2026-11-29): it adds the *Add values of each `enter` and
    `leave` message and nothing from `moving`.
    also_line_enter: also add a line's *Add in a `moving` where that line's status is `enter` (not known)."""
    total = {}
    for p in payloads:
        for lid, st in (p.get("linesStatus") or {}).items():
            if p["edgeType"] == "moving" and not (also_line_enter and st["status"] == "enter"):
                continue
            for t, c in st.items():
                if isinstance(c, dict):
                    for d in ("A2B", "B2A"):
                        key = (lid, t, d)
                        total[key] = total.get(key, 0) + c[f"crossline{d}Add"]
    return {k: v for k, v in total.items() if v}


@pytest.mark.parametrize("also_line_enter", [False, True])
def test_each_crossing_reaches_protects_counter_once(also_line_enter):
    size = (1280, 720)
    lines = [spec(protect_line(100, 500, 900, 500), lid=1), spec(protect_line(100, 300, 900, 300), lid=2)]
    t, c = translator(lines, size=size)
    sent = walk(t, c, size, (500, 400), (500, 700))            # enter: line 1 A2B
    sent += t.tick()                                            # moving
    sent += walk(t, c, size, (700, 700), (700, 400), fid="b")   # during moving: line 1 B2A
    sent += t.tick()
    sent += walk(t, c, size, (300, 100), (300, 400), fid="d", label="dog")  # line 2 joins the event
    sent += t.tick()
    c.t += FL.LINE_HOLD_S
    sent += t.tick()                                            # leave
    assert [p["edgeType"] for p in sent][0] == "enter" and sent[-1]["edgeType"] == "leave" and t.line_event is None
    assert ds_counter(sent, also_line_enter) == {("1", "person", "A2B"): 1, ("1", "person", "B2A"): 1,
                                                 ("2", "animal", "A2B"): 1}
    # The cumulative fields stay the event's totals (Protect's statistics sum them per event).
    assert sent[-1]["linesStatus"]["1"]["person"]["crosslineA2B"] == 1 == sent[-1]["linesStatus"]["1"]["person"]["crosslineB2A"]
    # A second event starts from zero: its enter counts only its own crossing.
    sent2 = walk(t, c, size, (500, 400), (500, 700), fid="e")
    c.t += FL.LINE_HOLD_S
    sent2 += t.tick()
    assert ds_counter(sent2, also_line_enter) == {("1", "person", "A2B"): 1}


def test_counted_messages_never_repeat_a_crossing():
    size = (1280, 720)
    t, c = translator([spec(protect_line(100, 500, 900, 500))], size=size)
    enter = walk(t, c, size, (500, 400), (500, 700))
    assert [p["edgeType"] for p in enter] == ["enter"]
    assert enter[0]["linesStatus"]["1"]["person"]["crosslineA2BAdd"] == 1
    moving = t.tick()  # nothing new since the enter: no Add, live count = Protect's stored count
    assert moving[0]["linesStatus"]["1"]["person"]["crosslineA2BAdd"] == 0
    c.t += FL.LINE_HOLD_S
    leave = t.tick()[0]
    assert leave["edgeType"] == "leave"
    assert leave["linesStatus"]["1"]["person"] == {"crosslineA2B": 1, "crosslineB2A": 0,
                                                    "crosslineA2BAdd": 0, "crosslineB2AAdd": 0}


def test_crossing_during_moving_is_counted_by_the_leave():
    size = (1280, 720)
    t, c = translator([spec(protect_line(100, 500, 900, 500))], size=size)
    walk(t, c, size, (500, 400), (500, 700))
    out = walk(t, c, size, (700, 400), (700, 700), fid="b")  # second A2B while the event runs
    assert [p["edgeType"] for p in out] == ["moving"]
    st = out[0]["linesStatus"]["1"]["person"]
    assert (st["crosslineA2B"], st["crosslineA2BAdd"]) == (2, 1)  # live: stored count (has the enter's) + 1
    assert t.tick()[0]["linesStatus"]["1"]["person"]["crosslineA2BAdd"] == 1  # still not counted
    leave = t.end()[0]  # settings change / Frigate gone: leave at once, same rule
    assert leave["edgeType"] == "leave" and leave["linesStatus"]["1"]["person"]["crosslineA2BAdd"] == 1
    assert leave["linesStatus"]["1"]["person"]["crosslineA2B"] == 2


# --- loiter zones ----------------------------------------------------------------------------------------

def loiter_zone(coord, triggers, sens=50):
    """ChangeSmartDetectSettings loiterZones.N as Protect sends it (probe + loiter trigger model)."""
    return {"coord": coord, "sensitivity": sens, "triggerLight": False, "triggerAccessTypes": [],
            "loiterTriggerTimeMaps": {str(i): {"objectType": t, "loiterTriggerTime": ms} for i, (t, ms) in enumerate(triggers)},
            "objectTypes": [t for t, _ in triggers]}


def test_loiter_config_becomes_frigate_zones():
    zones = FC.loiter_zones({"2": loiter_zone([700, 700, 950, 700, 950, 950, 700, 950], [("person", 10000), ("vehicle", 30000)]),
                             "3": loiter_zone(FULL, [("person", 15400)]),
                             "4": loiter_zone(FULL, []),                      # no trigger: loitering off
                             "5": loiter_zone([0, 0, 10, 10], [("person", 5000)])},  # not a polygon
                            ["person", "car", "truck"])
    assert zones == {"l2_10": {"coordinates": "0.7,0.7,0.95,0.7,0.95,0.95,0.7,0.95", "objects": ["person"], "loitering_time": 10},
                     "l2_30": {"coordinates": "0.7,0.7,0.95,0.7,0.95,0.95,0.7,0.95", "objects": ["car", "truck"], "loitering_time": 30},
                     "l3_15": {"coordinates": "0,0,1,0,1,1,0,1", "objects": ["person"], "loitering_time": 15}}
    assert FC.loiter_seconds(1) == 1 and FC.loiter_seconds(300000) == 300 and FC.loiter_seconds(None) == 5
    assert FC.loiter_zone_id("l2_30") == 2 and FC.loiter_zone_id("z2") is None and FC.loiter_zone_id("l2") is None
    # The probe's zone without triggers (live payload, the zone probe): no Frigate zone.
    probe = {"coord": [700, 700, 950, 700, 950, 950, 700, 950], "sensitivity": 50, "triggerLight": False,
             "triggerAccessTypes": [], "loiterTriggerTimeMaps": {}, "objectTypes": []}
    assert FC.loiter_zones({"2": probe}, ["person"]) == {}


def settings(smart=None, size=(1280, 720)):
    s = {"name": "Driveway", "device": {"mac": "00:00:5E:00:53:02"}, "frigate": {"enabled": True},
         "streams": {"stream1": {"go2rtcChannel": "PTZ_sub", "width": size[0], "height": size[1]}},
         "lastReceived": {}}
    if smart is not None:
        s["lastReceived"]["ChangeSmartDetectSettings"] = smart
    return s


def test_camera_config_with_loiter_zones_and_lines():
    smart = {"enableSmartDetect": ["person"], "zones": {"1": {"coord": FULL, "sensitivity": 50, "objectTypes": ["person", "vehicle"]}},
             "loiterZones": {"2": loiter_zone(FULL, [("person", 10000), ("vehicle", 10000)])},
             "lines": {"1": {"coord": [200, 500, 800, 550, 550, -75.00000000000007], "crosslineDirection": "A2B",
                             "sensitivity": 50, "objectTypes": ["person"], "triggerLight": False}}}
    _name, cfg = FC.camera_config(settings(smart))
    # Zone objects are only tracked labels (Frigate refuses others): vehicle isn't enabled.
    assert cfg["zones"] == {"z1": {"coordinates": "0,0,1,0,1,1,0,1", "objects": ["person"]},
                            "l2_10": {"coordinates": "0,0,1,0,1,1,0,1", "objects": ["person"], "loitering_time": 10}}
    assert FL.protect_lines(settings(smart)) == (LineSpec(1, (200.0, 500.0, 800.0, 550.0, 550.0, -75.00000000000007), "A2B", ("person",), 50),)
    assert FL.protect_loiter_zones(settings(smart)) == (LoiterSpec(2, ("person", "vehicle"), 50),)
    smart["lines"]["1"]["crosslineDirection"] = "none"
    smart["lines"]["1"]["objectTypes"] = []
    got = FL.protect_lines(settings(smart))[0]
    assert (got.direction, got.types) == ("both", ("person",))


def test_loiter_event_payloads_and_episode_limit():
    frames = []
    t, c = translator(loiter=[LoiterSpec(2, ("person",), 50), LoiterSpec(3, ("vehicle",), 50)], frames=frames)
    b = [100, 100, 200, 400]
    assert t.on_event(ev("new", b, zones=["z1"])) == []           # in the area, not loitering yet
    assert t.on_event(ev("update", b, label="car", zones=["l2_10"])) == []  # zone 2 is for persons
    assert t.on_event(ev("update", b, score=0.5, zones=["l2_10"])) == []    # below the zone's sensitivity
    enter = t.on_event(ev("update", b, zones=["z1", "l2_10"]))
    assert len(enter) == 1 and enter[0]["edgeType"] == "enter"
    assert "zonesStatus" not in enter[0] and "linesStatus" not in enter[0]
    assert enter[0]["loiterZonesStatus"] == {"2": {"level": 80, "status": "enter"}}
    d = enter[0]["descriptors"][0]
    assert d["loiterZones"] == [2] and d["zones"] == [1] and d["lines"] == [] and frames == [("loiter", 1, d["coord"])]
    assert t.on_event(ev("update", b, zones=["z1", "l2_10"])) == []  # still loitering: ticks carry it
    assert t.tick()[0]["loiterZonesStatus"]["2"]["status"] == "moving"
    joined = t.on_event(ev("new", b, fid="v", label="car", zones=["l3_30"]))
    assert joined[0]["edgeType"] == "moving" and joined[0]["loiterZonesStatus"]["3"]["status"] == "enter"
    assert t.on_event(ev("end", b, fid="v", label="car")) == []
    leave = t.on_event(ev("update", b, zones=["z1"]))  # walked out of the loiter zone
    assert [p["edgeType"] for p in leave] == ["leave"]
    leave = leave[0]
    assert leave["loiterZonesStatus"] == {"3": {"level": 80, "status": "leave"}, "2": {"level": 80, "status": "leave"}}
    assert [s["smartDetectSnapshot"].startswith("smartdetectsnap_loiter_") for s in leave["smartDetectSnapshots"]] == [True, True]
    assert leave["trackerIDAttrMap"]["1"] == {"objectType": "person", "loiter": [2]}
    # Standing still for longer than an episode: the event ends; it starts again only after leaving.
    assert t.on_event(ev("update", b, zones=["l2_10"]))[0]["edgeType"] == "enter"
    c.t += FL.LOITER_MAX_S
    assert [p["edgeType"] for p in t.tick()] == ["leave"]
    assert t.on_event(ev("update", b, zones=["l2_10"])) == []
    assert t.on_event(ev("update", b, zones=[])) == []
    assert t.on_event(ev("update", b, zones=["l2_10"]))[0]["edgeType"] == "enter"
    assert [p["edgeType"] for p in t.end()] == ["leave"] and t.loiter_event is None


def test_feature_flags_offer_lines_and_direction():
    out = FC.smart_detect_features({"smartDetect": ["person", "lineCrossing"]})["smartDetect"]
    assert out == ["person", "lineCrossing", "vehicle", "animal", "lineCrossingCounting"]


# --- runtime: live settings changes, thumbnails ------------------------------------------------------

class FakeWss:
    def __init__(self):
        self.sent = []
        self.smart = SimpleNamespace(_next_event_id=iter(range(100, 300)).__next__,
                                     _clock=lambda: {"clockMonotonic": 1, "clockStream": 1, "clockStreamRate": 1000,
                                                     "clockWall": 1_800_000_000_000})

    def is_connected(self):
        return True

    def send_event(self, fn, payload):
        self.sent.append((fn, payload))


class Inline:
    def submit(self, fn, *args):
        fn(*args)


def frame_jpeg():
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (1280, 720), (200, 0, 0)).save(buf, format="JPEG")
    return buf.getvalue()


def test_bridge_applies_protect_changes_live(tmp_path, monkeypatch):
    import Web.frigate_bridge as FB
    clock = [5000.0]
    monkeypatch.setattr(FL.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(FB.time, "monotonic", lambda: clock[0])
    camdir = tmp_path / "cams"
    camdir.mkdir()
    path = camdir / "00005E005302_Settings.json"
    base = {"enableSmartDetect": ["person"], "zones": {"1": {"coord": FULL, "sensitivity": 50, "objectTypes": ["person"]}}}
    path.write_text(json.dumps(settings(base)))
    cfg_file = tmp_path / "config.yml"
    restarts, topics = [], []
    wss = FakeWss()
    cm = SimpleNamespace(runtimes={path.name: SimpleNamespace(wss_service=SimpleNamespace(_manager=wss))})
    fb = FrigateBridge(cm, camdir, frigate_config=cfg_file, restart=lambda: restarts.append(1) or True,
                       live_update=lambda t: topics.append(t) or True, frigate_up=lambda: True,
                       model_file=tmp_path / "none.onnx", frame_grab=lambda cam: frame_jpeg(), grab_executor=Inline())
    assert fb.sync_once() is True and len(restarts) == 1  # first write: detector/model

    # A line drawn in Protect: nothing changes in Frigate's config (no topic, no restart) ...
    line = {"coord": [100, 500, 900, 500, 500, -300], "crosslineDirection": "A2B", "sensitivity": 50,
            "objectTypes": ["person"], "triggerLight": False}
    path.write_text(json.dumps(settings({**base, "lines": {"1": line}})))
    assert fb.sync_once() is False and topics == [] and len(restarts) == 1
    # ... and the next Frigate event crossing it becomes a Protect line event.
    for y in (200, 330, 460, 590):
        fb.handle({"topic": "events", "payload": json.dumps(ev("update", box_at((640, y), (1280, 720)), zones=["z1"]))})
    line_msgs = [p for _, p in wss.sent if "linesStatus" in p]
    assert [p["edgeType"] for p in line_msgs] == ["enter"]
    zone_msgs = [p for _, p in wss.sent if "zonesStatus" in p]
    assert [p["edgeType"] for p in zone_msgs] == ["enter"]  # the zone event runs on its own
    assert line_msgs[0]["descriptors"][0]["trackerID"] != zone_msgs[0]["descriptors"][0]["trackerID"]
    st = fb.status()["cameras"][path.name]["linesLoiter"]
    assert st["lines"] == [1] and st["lineEvent"] is True and st["crossings"] == 1

    # Direction changed in Protect: the running line event ends (with its thumbnail), the new setting applies.
    line["crosslineDirection"] = "B2A"
    path.write_text(json.dumps(settings({**base, "lines": {"1": line}})))
    assert fb.sync_once() is False and topics == [] and len(restarts) == 1
    leave = [p for _, p in wss.sent if "linesStatus" in p][-1]
    assert leave["edgeType"] == "leave" and fb.crops["filed"] == 2  # snapshot + full view
    store = SC.find("00005E005302")
    assert store.lookup(leave["smartDetectSnapshots"][0]["smartDetectSnapshot"]) is not None
    fb.handle({"topic": "events", "payload": json.dumps(ev("update", box_at((640, 200), (1280, 720)), zones=["z1"]))})
    assert fb.line_translators["ucp_00005e005302"].lines[1].direction == "B2A"

    # A loiter zone: a Frigate zone, applied live (zones topic), still no restart; zone events keep
    # requiring a smart-detect zone.
    loiter = {"2": loiter_zone([0, 0, 500, 0, 500, 500, 0, 500], [("person", 20000)])}
    path.write_text(json.dumps(settings({**base, "lines": {"1": line}, "loiterZones": loiter})))
    assert fb.sync_once() is True and topics == ["config/cameras/ucp_00005e005302/zones"] and len(restarts) == 1
    written = yaml.safe_load(cfg_file.read_text())["cameras"]["ucp_00005e005302"]["zones"]
    assert written["l2_20"] == {"coordinates": "0,0,0.5,0,0.5,0.5,0,0.5", "objects": ["person"], "loitering_time": 20}
    assert fb.cameras["ucp_00005e005302"]["zones"] is True
    fb.handle({"topic": "events", "payload": json.dumps(ev("update", [100, 100, 200, 300], fid="p", zones=["z1", "l2_20"]))})
    assert [p["edgeType"] for _, p in wss.sent if "loiterZonesStatus" in p] == ["enter"]

    # Lines and loiter zones removed: running events end, the translator goes.
    path.write_text(json.dumps(settings(base)))
    fb.sync_once()
    assert "ucp_00005e005302" not in fb.line_translators
    assert [p["edgeType"] for _, p in wss.sent if "loiterZonesStatus" in p] == ["enter", "leave"]


def test_only_loiter_zones_do_not_gate_zone_events(tmp_path):
    camdir = tmp_path / "cams"
    camdir.mkdir()
    smart = {"enableSmartDetect": ["person"], "loiterZones": {"2": loiter_zone(FULL, [("person", 10000)])}}
    (camdir / "00005E005302_Settings.json").write_text(json.dumps(settings(smart)))
    wss = FakeWss()
    cm = SimpleNamespace(runtimes={"00005E005302_Settings.json": SimpleNamespace(wss_service=wss)})
    fb = FrigateBridge(cm, camdir, frigate_config=tmp_path / "c.yml", restart=lambda: True,
                       live_update=lambda t: True, frigate_up=lambda: True, model_file=tmp_path / "none.onnx")
    fb.sync_once()
    assert fb.cameras["ucp_00005e005302"]["zones"] is False
    fb.handle({"topic": "events", "payload": json.dumps(ev("new", [0, 0, 100, 300]))})
    assert [p["edgeType"] for _, p in wss.sent] == ["enter"] and "zonesStatus" in wss.sent[0][1]


def test_line_state_of_vanished_tracks_is_pruned():
    t, c = translator([spec(protect_line(100, 500, 900, 500))])
    for i in range(FL.SIDES_MAX + 10):
        t.on_event(ev("update", box_at((640, 100), (1280, 720)), fid=f"fp{i}", fp=True))
    c.t += FL.SIDES_IDLE_S + 1
    t.on_event(ev("update", box_at((640, 100), (1280, 720)), fid="new"))
    assert list(t._sides) == [("new", 1)]
