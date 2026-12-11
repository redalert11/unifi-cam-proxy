# Contributing

Pull requests are welcome: fixes, support for more cameras, documentation, tests. For a larger change, open an
issue first so we can agree on the approach.

## Running the checks

The Bridge is Python 3.11. The checks are the same as the CI workflow (`.github/workflows/check.yml`):

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m compileall -q Unifi Web Modules
PYTHONPATH=. .venv/bin/python -c "import Unifi.services.runtime, Unifi.wss_manager, Web.app"
PYTHONPATH=. .venv/bin/python -m pytest -q --ignore=test-dev
```

New tests go in `tests/test_*.py`. Nothing in the tests needs a camera, Protect or Docker.

### Tests of the web page

`tests/test_gui_*.py` open the web page (`Web/static/bridge/`) in a real browser against a stand-in server. They
are skipped when Playwright is not installed, which is the case in CI, so run them locally when you change the page:

```sh
.venv/bin/pip install "playwright==1.65.*"
.venv/bin/playwright install chromium
PYTHONPATH=. .venv/bin/python -m pytest -q tests/test_gui_*.py
# GUI_SHOTS=<folder> also saves screenshots at desktop and phone widths
```

The page is plain HTML, CSS and JavaScript with no build step. Read [`DESIGN.md`](DESIGN.md) before changing it,
and check every change in the light and the dark theme.

### Publish hygiene

`tests/test_publish_hygiene.py` fails on private network addresses, MAC addresses outside the documentation range
(`00:00:5E:00:53:xx`), keys, and runtime files. Use example values in code, tests and docs: addresses from
`192.0.2.0/24`, MACs from `00:00:5E:00:53:00` to `00:00:5E:00:53:FF`.

## What never goes in a commit

- camera settings files (`*_Settings.json`, `settings.json`) and the web settings (`Web/data/`);
- certificates and keys (`*.pem`, `*.key`, `*.crt`);
- go2rtc's config (`go2rtc/config.yaml` holds camera passwords);
- recordings and clips (`*.mp4` and other video), detector models (`*.onnx`), logs;
- UniFi Protect's own files. Describe what Protect does in your own words: names, types and behaviour.

`.gitignore` covers most of these; check `git status` before you commit.

## Pull requests

- One topic per pull request, with a description of what changed and how you tested it.
- Protocol changes (anything on ports 10001, 443, 7442 or 7550) need evidence: a capture, a log, or a doc in
  `docs/`. Say which Protect version you tested with.
- The web page and the cameras must come up even when a module or one camera fails.

By contributing you agree that your contribution is licensed under the AGPL-3.0-or-later, like the rest of the
project.
