import base64
import hashlib

from Unifi.drivers.onvif_ptz import OnvifPtz, envelope, parse_presets, parse_status, security_header

STATUS = (
    '<tptz:GetStatusResponse><tptz:PTZStatus><tt:Position>'
    '<tt:PanTilt x="-0.131319" y="-0.571451"></tt:PanTilt></tt:Position>'
    "<tt:MoveStatus><tt:PanTilt>UNKNOWN</tt:PanTilt></tt:MoveStatus><tt:Error>0</tt:Error>"
    "</tptz:PTZStatus></tptz:GetStatusResponse>"
)  # Tapo C210

PRESETS = (
    '<tptz:GetPresetsResponse><tptz:Preset token="1"><tt:Name>Door</tt:Name><tt:PTZPosition>'
    '<tt:PanTilt x="0.25" y="-0.5" space="x"></tt:PanTilt></tt:PTZPosition></tptz:Preset>'
    '<tptz:Preset token="2"><tt:Name>Desk</tt:Name></tptz:Preset></tptz:GetPresetsResponse>'
)


def test_parse_status_tapo():
    assert parse_status(STATUS) == ((-0.131319, -0.571451), "UNKNOWN")


def test_parse_presets():
    assert parse_presets(PRESETS) == [
        {"token": "1", "name": "Door", "pan": 0.25, "tilt": -0.5},
        {"token": "2", "name": "Desk", "pan": None, "tilt": None},
    ]


def test_password_digest_is_ws_security():
    nonce, created = b"0123456789abcdef", "2026-11-27T21:00:00.000Z"
    h = security_header("u", "p", nonce=nonce, created=created)
    expected = base64.b64encode(hashlib.sha1(nonce + created.encode() + b"p").digest()).decode()
    assert expected in h and base64.b64encode(nonce).decode() in h and "p<" not in h.replace(expected, "")


def test_envelope_has_ptz_namespace():
    xml = envelope("<t:Stop/>", "u", "p")
    assert 'xmlns:t="http://www.onvif.org/ver20/ptz/wsdl"' in xml and "<t:Stop/>" in xml


def test_moves_are_clamped(monkeypatch):
    sent = []
    c = OnvifPtz(host="h", username="u", password="p")
    monkeypatch.setattr(c, "_call", lambda body: sent.append(body) or "")
    c.continuous_move(3, -3)
    c.absolute_move(2, -2)
    assert 'x="1.0" y="-1.0"' in sent[0] and 'x="1.0" y="-1.0"' in sent[1]
