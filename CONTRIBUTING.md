# Contributing

Pull requests are welcome: fixes, support for more cameras, documentation, tests. This guide says what to do
before you start, what a pull request needs, and how to run the checks.

## Before you start

- **Bugs come first.** A fix for something broken is reviewed ahead of new features. Open an issue for it if you
  aren't sending the fix yourself.
- **Ask before a large or design change.** Open an issue first for a new feature, a change to what Protect sees (a
  new message, feature flag or reply shape), a new dependency, or a change to the layout. Agreeing on the approach
  there saves a rewrite later.
- **Supported Protect version.** Changes target the Protect version on the README badge. Say in the pull request if
  you tested on another one.

## Pull requests

1. **One change per pull request.** Branch from the current `main`. A fix and an unrelated cleanup are two pull
   requests.
2. **One commit.** Fold review fixes into it (`git commit --amend` or an interactive rebase) and force-push the
   branch. The subject is a short sentence that says what changes; the body says why.
3. **Stack at most one level.** A pull request may build on one other open pull request; say which in the
   description. Don't build chains.
4. **Keep at most two open at a time.** Finish or close one before opening a third.
5. **Open it when it is done.** CI passes, the docs are updated, and anything that changes what Protect sees has
   been tried against a real console. Use a draft pull request for work in progress.
6. **Merging.** A maintainer merges with a merge commit and deletes the branch.

### What the description needs

- **What and why**: the problem, and what the change does about it.
- **How you tested it**: the tests, how you ran the Bridge, the camera (model or source: ONVIF, RTSP, go2rtc), and
  for protocol changes the Protect version and what you saw in Protect.
- **Where each Protect fact comes from**: a capture, a log from Protect, or a doc in `docs/` with the Protect
  version. A guess is fine if it says it is one.
- **Evidence**: timings, captures and redacted log lines belong here, not in the code or the docs.
- **What users must do**: renamed or new settings, a change to the settings files, re-adopting a camera. Add the
  same note to [`CHANGELOG.md`](CHANGELOG.md).

The pull request template asks for these.

### The change itself

- **Comments say why, briefly.** Keep a comment only if someone would likely break the code without it, if the code
  depends on behaviour you can't see here (Protect, a library, a camera), or if a value looks like a mistake
  without it. No history ("used to", "now"), no dates, timings, log dumps or section banners. The pull request
  carries the story.
- **Docs are user guides.** They say what a feature does, how to turn it on and which settings matter. Findings and
  measurements go in the pull request.
- **Writing.** Plain, direct sentences in sentence case.

### Protocol changes

Anything on ports 10001, 443, 7442 or 7550 needs evidence: a capture, a log from Protect, or a doc in `docs/`. Say
which Protect version you tested with.

### Startup

The web page and the other cameras must come up when one module or one camera fails. An error while a module or a
camera starts must stay with that module or camera.

## Running the checks

The Bridge is Python 3.11. CI runs these steps on every pull request (`.github/workflows/check.yml`), and they must
pass:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m compileall -q Unifi Web Modules
PYTHONPATH=. .venv/bin/python -c "import Unifi.services.runtime, Unifi.wss_manager, Unifi.drivers.stream_driver, Web.app"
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

`tests/test_publish_hygiene.py` fails on private network addresses, MAC addresses outside the documentation range,
keys and runtime files. Use example values in code, tests and docs: addresses from `192.0.2.0/24`, MACs from
`00:00:5E:00:53:00` to `00:00:5E:00:53:FF`.

## What must never be committed

- **Vendor material**: Protect's own files, packages, firmware or UI code. Describe what Protect does in your own
  words: names, types and behaviour.
- **Lab details**: real IP addresses (use `192.0.2.x`), host names, console names, MAC addresses, serials, camera
  ids or personal paths. This applies to code, tests, docs, commit messages and pull request text.
- **Secrets**: camera and Protect passwords, adoption tokens, certificates and keys (`*.pem`, `*.key`, `*.crt`).
  go2rtc's config (`go2rtc/config.yaml`) holds camera passwords.
- **Runtime state**: camera settings files (`*_Settings.json`, `settings.json`), the web settings (`Web/data/`),
  detector models (`*.onnx`) and logs.
- **Footage from your cameras**: no snapshots, clips (`*.mp4` and other video), faces or event text in the
  repository, an issue or a pull request. Redact logs before pasting (console name, camera names, addresses, event
  text).

`.gitignore` covers most of the files; check `git status` before you commit.

Report a security problem privately, as [`SECURITY.md`](SECURITY.md) describes, not in a public issue.

## AI-assisted contributions

Welcome, under the same rules. You are the author: read and understand every line, run the tests yourself, and
check that the Protect facts it states have a source.

## Licence

By contributing you agree that your contribution is licensed under the AGPL-3.0-or-later, like the rest of the
project. Code adapted from another project must have a compatible licence and an entry in
[`CREDITS.md`](CREDITS.md).
