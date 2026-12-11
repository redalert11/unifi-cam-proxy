"""A parked vehicle that Frigate keeps losing and finding under new ids gives no new Protect events."""
import pytest

from Unifi.frigate_events import (PARKED_IDS_MAX, PLACE_FORGET_S, PLACES_MAX, FrigateDetectionTranslator,
                                  box_overlap)

CAR = (257, 342, 1279, 715)        # the parked car close to the camera
OTHER = (299, 255, 873, 554)       # the second parked car, overlapping it
ELSEWHERE = (0, 100, 200, 220)


class Time:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def now():
    return Time()


@pytest.fixture
def tr(now):
    return FrigateDetectionTranslator(1280, 720, now=now)


def msg(kind, fid, box=CAR, label="car", moves=0, stationary=False, zones=("z1",), score=0.8, fp=False):
    return {"type": kind, "after": {"id": fid, "label": label, "box": list(box), "score": score, "top_score": score,
                                    "current_zones": list(zones), "false_positive": fp, "stationary": stationary,
                                    "position_changes": moves}}


def edges(tr, *messages):
    return [p["edgeType"] for m in messages for p in tr.on_event(m)]


def park(tr, fid="first", box=CAR, label="car"):
    """A find that is lost again without having moved: leaves a place."""
    return edges(tr, msg("new", fid, box, label), msg("end", fid, box, label))


# Frigate's messages seen live: (type, id, still, box, score, zones)
SEEN = [
    ("new", "A", 1, (242, 344, 1279, 713), 0.81, ()),
    ("update", "A", 2, (258, 338, 1279, 709), 0.64, ("z1",)),
    ("end", "A", 3, (257, 342, 1279, 715), 0.78, ("z1",)),
    ("new", "B", 1, (248, 345, 1279, 710), 0.82, ()),
    ("update", "B", 3, (250, 341, 1279, 715), 0.71, ("z1",)),
    ("end", "B", 14, (257, 339, 1279, 709), 0.60, ("z1",)),
    ("new", "C", 1, (247, 344, 1279, 712), 0.81, ()),
    ("update", "C", 2, (260, 338, 1279, 710), 0.66, ("z1",)),
    ("end", "C", 3, (255, 339, 1279, 713), 0.73, ("z1",)),
]


def test_the_seen_sequence_gives_one_protect_event(tr, now):
    # The second car is in view all the time, stationary under one id.
    assert edges(tr, msg("new", "steady", OTHER, stationary=True)) == []
    sent = []
    for kind, fid, still, box, score, zones in SEEN:
        now.t += 3
        m = msg(kind, fid, box, zones=zones, score=score)
        m["after"]["motionless_count"] = still
        sent += tr.on_event(m)
        sent += tr.on_event(msg("update", "steady", OTHER, stationary=True))
    assert [p["edgeType"] for p in sent] == ["enter", "leave"]
    assert len(sent[1]["smartDetectSnapshots"]) == 1
    assert tr.tick() is None
    assert tr.status()["parkedFinds"] == 2 and tr.status()["parkedPlaces"] == 2
    assert tr.anchors.keys() == {"steady"} and tr.parked.keys() == {"steady"}


@pytest.mark.parametrize("moves, box", [(1, CAR), (0, (480, 340, 1279, 715))],
                         ids=["position change", "box leaves the place"])
def test_quiet_car_driving_away_is_reported_at_once(tr, moves, box):
    park(tr)
    assert edges(tr, msg("new", "b"), msg("update", "b")) == []
    assert edges(tr, msg("update", "b", box, moves=moves)) == ["enter"]
    assert tr.places == []
    assert edges(tr, msg("end", "b", ELSEWHERE, moves=1)) == ["leave"]
    # The place is free: a vehicle found there now is a new one.
    assert edges(tr, msg("new", "c")) == ["enter"]


@pytest.mark.parametrize("moves, box", [(1, CAR), (0, ELSEWHERE)], ids=["position change", "box leaves the place"])
def test_driving_away_that_only_shows_in_the_end_message_is_reported(tr, moves, box):
    park(tr)
    assert edges(tr, msg("new", "b")) == []
    assert edges(tr, msg("end", "b", box, moves=moves)) == ["enter", "leave"]
    assert tr.anchors == {} and tr.parked == {}


def test_quiet_car_that_became_stationary_is_reported_when_it_leaves(tr):
    park(tr)
    assert edges(tr, msg("new", "b"), msg("update", "b", stationary=True)) == []
    assert edges(tr, msg("update", "b", (600, 340, 1279, 715))) == ["enter"]


def test_stationary_car_driving_away_frees_its_place(tr):
    assert edges(tr, msg("new", "a", moves=1), msg("update", "a", moves=1, stationary=True)) == ["enter", "leave"]
    assert edges(tr, msg("update", "a", ELSEWHERE, moves=2)) == ["enter"]
    assert tr.places == []


def test_stationary_id_stays_quiet_when_only_its_box_changes(tr):
    edges(tr, msg("new", "a", OTHER, stationary=True))
    assert edges(tr, msg("update", "a", (299, 255, 700, 554))) == []  # something passes in front


def test_car_that_parked_and_is_then_lost_stays_quiet(tr):
    assert edges(tr, msg("new", "a", moves=1), msg("update", "a", moves=1, stationary=True),
                 msg("end", "a", moves=1)) == ["enter", "leave"]
    assert edges(tr, msg("new", "b"), msg("end", "b")) == []


def test_car_that_moved_and_ended_leaves_no_place(tr):
    assert edges(tr, msg("new", "a", moves=1), msg("end", "a", moves=1)) == ["enter", "leave"]
    assert tr.places == []


@pytest.mark.parametrize("moves", [0, 1])
def test_arriving_car_is_reported_also_at_a_known_place(tr, moves):
    park(tr)
    assert edges(tr, msg("new", "arriving", ELSEWHERE, moves=moves)) == ["enter"]
    assert edges(tr, msg("update", "arriving", CAR, moves=moves)) == []  # same event goes on
    assert tr.tick()["objectTypes"] == ["vehicle"]
    assert edges(tr, msg("end", "arriving", CAR, moves=moves)) == ["leave"]


def test_arriving_car_first_outside_every_zone_is_reported_at_a_known_place(tr):
    park(tr)
    assert edges(tr, msg("new", "arriving", ELSEWHERE, zones=())) == []
    assert edges(tr, msg("update", "arriving", CAR)) == ["enter"]


def test_new_id_that_already_moved_is_reported_at_a_known_place(tr):
    park(tr)
    assert edges(tr, msg("new", "b", moves=1)) == ["enter"]


def test_two_parked_cars_with_overlapping_boxes(tr):
    assert box_overlap(CAR, OTHER) == pytest.approx(0.28, abs=0.01)
    assert park(tr, "one", CAR) == ["enter", "leave"]
    assert park(tr, "two", OTHER) == ["enter", "leave"]  # not taken for the first one
    assert len(tr.places) == 2
    assert edges(tr, msg("new", "one-again", CAR), msg("new", "two-again", OTHER)) == []
    # One drives off; the other one's place stays.
    assert edges(tr, msg("update", "two-again", ELSEWHERE, moves=1)) == ["enter"]
    assert [p["box"] for p in tr.places] == [list(CAR)]
    assert edges(tr, msg("end", "one-again", CAR)) == []
    assert edges(tr, msg("new", "one-more", CAR)) == []


@pytest.mark.parametrize("label", ["person", "dog"])
def test_people_and_animals_at_a_known_place_are_reported(tr, label):
    park(tr)
    assert edges(tr, msg("new", "x", label=label), msg("end", "x", label=label)) == ["enter", "leave"]
    # ... and leave no place of their own: every find is reported, as before.
    assert park(tr, "y", ELSEWHERE, label) == ["enter", "leave"]
    assert park(tr, "z", ELSEWHERE, label) == ["enter", "leave"]
    assert len(tr.places) == 1


@pytest.mark.parametrize("label", ["truck", "bus", "motorcycle", "bicycle"])
def test_every_vehicle_label_is_the_same_parked_vehicle(tr, label):
    park(tr)
    assert edges(tr, msg("new", "b", label=label)) == []


def test_place_is_forgotten_after_its_time_and_each_sighting_keeps_it(tr, now):
    park(tr)
    for i in range(3):
        now.t += PLACE_FORGET_S - 1
        assert park(tr, f"again{i}") == []
    now.t += PLACE_FORGET_S
    assert park(tr, "late") == ["enter", "leave"]


def test_place_that_overlaps_only_partly_is_another_vehicle(tr):
    park(tr)
    beside = (600, 342, 1279, 715)
    assert 0.5 < box_overlap(CAR, beside) < 0.8
    assert edges(tr, msg("new", "b", beside)) == ["enter"]


def test_creeping_car_does_not_drag_its_place_along(tr):
    park(tr)
    sent, left = [], 257
    for i in range(6):  # each find 40 px further, each one close to the one before
        left += 40
        sent += edges(tr, msg("new", f"c{i}", (left, 342, 1279, 715)), msg("end", f"c{i}", (left, 342, 1279, 715)))
    assert "enter" in sent


def test_false_positive_leaves_no_place(tr):
    edges(tr, msg("new", "a", fp=True), msg("end", "a", fp=True))
    assert tr.places == []


def test_memory_is_bounded(tr, now):
    for i in range(PLACES_MAX + 10):
        now.t += 1
        park(tr, f"p{i}", (i * 20, 0, i * 20 + 10, 10))
    assert len(tr.places) == PLACES_MAX
    assert tr.places[0]["box"][0] == 10 * 20  # the oldest went first
    for i in range(PARKED_IDS_MAX + 10):  # `end` never arrives
        tr.on_event(msg("new", f"s{i}", stationary=True))
    assert len(tr.anchors) == PARKED_IDS_MAX and len(tr.parked) == PARKED_IDS_MAX
