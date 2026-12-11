"""The Bridge's own version and the Protect version it is tested with.

Shown in the GUI header and the Status footer (GET /api/bridge/system: `version`, `testedProtect`).
Raise BRIDGE_VERSION with a release; raise TESTED_PROTECT when a newer Protect has passed the live tests
(docs/compatibility/).
"""
BRIDGE_VERSION = "0.9.0"
TESTED_PROTECT = "7.4.114"
