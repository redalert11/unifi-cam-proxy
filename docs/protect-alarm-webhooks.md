# ESPHome → UniFi Protect Alarm Manager webhooks

Path C of `docs/sensors-feasibility.md`. When an ESPHome entity changes (a door opens, motion, a leak,
tamper, a button press, a temperature crossing a threshold), the Bridge calls a webhook in Protect's
**Alarm Manager**. Protect's own alarm then does the rest: push notification, siren, lights, recording,
and so on.

This fires **alarms, not sensors**: no sensor device appears in Protect. Showing ESPHome entities as
real Protect sensors needs the emulated BLE Bridge (path A).

Code: `Unifi/esphome_alarm_rules.py` (rules, pure), `Web/protect_alarms.py` (settings, sender, API),
the Sensors tab in `Web/static/bridge/bridge.js`. Tests: `tests/test_protect_alarms.py`, and `tests/test_gui_sensors.py` for the page.

## Protect side (Protect 7.3.74)

From the integration API's OpenAPI description, what Protect 7.3.74 does, and a live test (below).

| What | Value |
|---|---|
| Endpoint | `POST /v1/alarm-manager/webhook/{id}` |
| Full URL on UniFi OS | `https://<console>/proxy/protect/integration/v1/alarm-manager/webhook/<Trigger ID>` (Alarm Manager shows it as the "Trigger Link") |
| Auth | Integration API key from Protect, sent in the `X-API-KEY` header (UniFi OS's documented convention; UniFi OS checks the key before Protect sees the call). The live test on 2026-11-29 confirmed it (204 with the key in `X-API-KEY`). |
| Permission | The key's user needs **write** access to the NVR |
| Body | none; only the path `id` |
| `{id}` | the alarm's **Trigger ID**: a user-defined string; the alarm must be configured with the same ID to be triggered |
| Answers | `204` sent to Alarm Manager; `400` `{error, name}` (e.g. `Invalid webhook ID`); `401`/`403` from UniFi OS for a bad key or missing permission |
| What happens | Protect checks the ID, then hands one event (`key: "webhook"`, `value: <id>`, `device: "externalApi"`) to Alarm Manager |
| ID check | Only with the external alarm manager (`nvr.featureFlags.useExternalAlarmManager`): the ID must belong to an existing alarm's webhook trigger, else `400 Invalid webhook ID`. Without it any ID gets `204`, and alarms without a matching trigger simply don't run. |
| Trigger in Alarm Manager | Trigger "Webhook" (`webhook.webhook`) with one field "Trigger ID". Protect pre-fills a unique ID, which you can edit. The alarm's condition is `webhook IS <Trigger ID>`. |
| Payload / conditions | None. One call carries only the ID. To tell "door opened" from "door closed", use two alarms with two Trigger IDs. |
| Rate limits | None found on this route. Alarm Manager has its own per-alarm cooldown/suppression setting. |

## What the owner sets up in Protect

1. **API key.** In Protect 7.3.74, open **Integrations**: the plug icon in Protect's left icon bar (there is
   no *Settings › Control Plane* menu in this version). The "API Key" link in an Alarm Manager Webhook
   trigger leads to the same page. Create an API key and copy it right away; Protect shows it only once. Use a user that
   may change Protect settings (Full Management / Administrator), because the webhook route checks write
   access.
2. **An alarm per thing you want to react to.** In *Alarm Manager*, create an alarm:
   - **Trigger:** choose **Webhook**. Copy the **Trigger ID** Protect fills in, or replace it with a
     readable one such as `hall-door-open` (no spaces or `/ ? # %`). The "Trigger Link" shown there is
     the URL the Bridge will call.
   - **Actions:** notification, siren, lights, recording, … as you like. Set a schedule or "when armed"
     restriction if you want one.
   - Save. Create one alarm per Trigger ID. For "door opened" and "door closed", create two alarms with
     two IDs.
3. **In the Bridge** (Sensors page, `#/sensors`):
   - *Protect connection* (opens by itself until it is set, later from **Change** under the triggers):
     **Console URL** = `https://<console IP>` (e.g. `https://192.0.2.1`), **API key** = the key from
     step 1. Leave the certificate check off for the console's self-signed certificate. Save. The key is
     write-only: the GUI shows only "set".
   - *Alarm triggers* card, **Add trigger**: pick the sensor, paste the Trigger ID, pick the condition,
     then Save. Each trigger row has an on/off switch, **Test** (calls the webhook once and shows
     Protect's answer) and **Edit**.

## Bridge side

### Settings

`Web/data/protect_alarms.json` (on `/data/web` in Docker), written atomically with mode 600:
`console_url`, `api_key`, `verify_tls`, `rules`. No API returns the key in clear, and the Bridge
never logs it. `GET /api/esphome/alarms` reports only `key_set`.

### Rules (`Unifi/esphome_alarm_rules.py`)

Each trigger belongs to one ESPHome entity (device id + `object_id`). An entity can have several
triggers, e.g. an "opened" ID and a "closed" ID.

| Entity | Conditions | Fires |
|---|---|---|
| `binary_sensor` (door, motion, moisture, tamper, smoke, …) | `on` becomes active · `off` becomes inactive · `both` any change | on the transition only, not while it stays active |
| `event` (buttons) | event types, e.g. `double_press, long_press`; empty = any | once per event |
| `sensor` (temperature, humidity, light, battery, …) | `above` / `below` a threshold, with hysteresis | once when the value reaches the threshold. It re-arms only after the value is back below `threshold − hysteresis` (`above`) or above `threshold + hysteresis` (`below`) |

- **Cooldown** per trigger, default 30 s. If the condition is met again within the cooldown, the call
  is suppressed and the history shows it as `cooldown`.
- **No call on the first value after a Bridge start** (or after a device is first added). That value
  is a state, not a change. A change that happens across a reconnect is noticed, because the last
  value is kept.
- Editing a trigger resets its state. For a numeric trigger, the previous value is taken as the
  baseline.
- Removing an ESPHome device removes its triggers.

### Sender (`Web/protect_alarms.py`)

- It runs on its own asyncio thread. The ESPHome loop only evaluates rules and enqueues a call, so it
  never waits for Protect. The queue is bounded (50 pending); when it is full, the history shows
  `dropped`.
- `POST <console>/proxy/protect/integration/v1/alarm-manager/webhook/<url-encoded ID>` with the header
  `X-API-KEY`, no body, no redirects, a 5 s timeout per attempt.
- Up to 3 attempts, with 1 s / 3 s backoff. It retries on timeouts, connection errors, `5xx` and `429`.
  It does not retry `400` / `401` / `403` / `404`, because a retry would not change those answers.
- The history keeps the last 50 calls in memory: time, entity, condition, Trigger ID, result
  (`sent`/`failed`/`cooldown`/`not sent`/`dropped`), HTTP status, attempts and a short error text.
  It is shown on the Sensors tab.

### API

| Method | Path | |
|---|---|---|
| GET | `/api/esphome/alarms` | settings (no key), triggers, history |
| PUT | `/api/esphome/alarms/settings` | `{console_url, api_key?, verify_tls, clear_key?}`. An empty `api_key` keeps the stored key. |
| POST | `/api/esphome/alarms/rules` | `{device_id, entity, webhook_id, mode, event_types?, threshold?, hysteresis?, cooldown_s, enabled}` |
| PUT / DELETE | `/api/esphome/alarms/rules/{id}` | edit / delete |
| POST | `/api/esphome/alarms/rules/{id}/test` | call the webhook now, ignoring the condition and cooldown |

## Live test with Protect (once the key and an alarm exist)

1. In Protect, create an alarm with a Webhook trigger. Example: Trigger ID `bridge-test-door`, action
   "Send notification" to your phone only (no siren for the first test).
2. On the Bridge's Sensors page, in *Protect connection*, enter Console URL `https://192.0.2.1` and
   the API key, then Save.
3. In *Alarm triggers*, **Add trigger**: sensor *Virtual sensors · Door*, ID `bridge-test-door`,
   condition "Becomes active", wait 30 s. Save.
4. Click **Test** on the trigger's row. Expected: `Sent: Protect answered 204`, and the alarm runs
   (a notification arrives, and the alarm shows up in Alarm Manager's activity).
   - `401`/`403`: check the key and the key user's role. `404`: check the console URL.
     `400 Invalid webhook ID`: the ID doesn't match the alarm's trigger.
5. Switch the door sensor on, then off (on a test ESPHome device with a virtual door). Expect one
   `sent · 204` in *Recent alarm calls* and one notification. Open it again within 30 s: the
   history shows `cooldown` and Protect gets no call.
6. Optional: repeat with a button (`button double_press`) and a temperature trigger
   (`temperature 30`, then `temperature 21`).
7. Note the result: the Protect version and which answers were seen.

### Result, 2026-11-29 (Protect 7.3.74)

| Step | Answer |
|---|---|
| Send test before the alarm existed | `400` "Invalid webhook ID": this console uses the external alarm manager, so the ID is checked |
| Send test after creating the alarm (Webhook trigger `bridge-test-door`, Notify: Mobile App, All Admins) | `204`; notification "bridge-test-door has been triggered" on a phone |
| Virtual door `on` | `sent · 204`, one notification |
| Door `off` and `on` again within 30 s | `cooldown`: no call to Protect |

Binary-sensor triggers are verified. The button (`event`) and threshold (`numeric`) triggers use the
same sender and are not tested against Protect yet.
