"""Per-camera client certificates (several cameras in one Bridge container)."""
from Unifi.wss_manager import client_cert_paths


class S(dict):
    def get(self, key, default=None):
        node = self
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node


def test_shared_cert_without_a_camera_pair(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cert.pem").write_text("c")
    (tmp_path / "key.pem").write_text("k")
    assert client_cert_paths(S(device={"mac": "00:00:5E:00:53:FF"})) == ("cert.pem", "key.pem")


def test_camera_pair_wins_when_present(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cert.pem").write_text("c")
    (tmp_path / "key.pem").write_text("k")
    own = tmp_path / "00005E0053FF"
    own.mkdir()
    (own / "cert.pem").write_text("c2")
    (own / "key.pem").write_text("k2")
    cert, key = client_cert_paths(S(device={"mac": "00:00:5e:00:53:ff"}))
    assert cert == str(own / "cert.pem") and key == str(own / "key.pem")
