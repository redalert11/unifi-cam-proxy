# Design guide

How our web pages should look and behave. This guide is shared with another web app, Deskbooker, a desk
booking tool. Sections 1–4 and 6–9 apply here as written. §5 describes Deskbooker's own pages;
**§5a maps the same principles to the Bridge's pages**. In this repo the stylesheet is
`Web/static/bridge/bridge.css` and the fonts are in `Web/static/fonts/`.

The look is theme "Geist + Paper", panels "Flat", layout "Compact".

The short version: **quiet, flat, one thing per job.** Lines and spacing separate content, not boxes.
Color means state, not decoration. The most-used screens (bookings, the floor map) get the most room.

---

## 1. Rules

These are the rules every page follows. Each one fixes something the old pages did wrong.

1. **No card for every section.** A section is a heading plus a 1px top border (`--line`).
   Only things you **click** look like cards (desk tiles, calendar days). Read-only groups never get a box.
2. **Show each status once.** If the status strip shows "Server up", no pill, banner or tile repeats it on the same screen.
3. **Alerts only when something needs action.** When everything is fine, show nothing. A problem shows
   one banner that says what happened and what to do, with the button for it. No permanent "all good" notes.
4. **Color is for state only.** Green = yours / OK, amber = needs attention soon, red = failed / destructive.
   Everything else is grayscale (light) or Paper ink (dark). The accent is used for selection and focus.
5. **Light highlights.** Selected = thin accent border + `--accent-soft` fill. Never a thick stripe, a solid black row, or a drop shadow.
6. **Sentence case everywhere.** "Next release", not "NEXT RELEASE". No letter-spaced small caps, including table headers and map labels.
7. **Quiet destructive actions.** Cancel / Remove are text buttons in `--muted` that turn red on hover.
   The red solid button appears only in the confirm step ("Yes, cancel").
8. **Controls never cover content.** Map zoom buttons, toolbars and filters sit in their own bar above the content, not floating on it.
9. **Numbers use the data font** (`--font-data`, tabular figures): times, durations, booking ids, counts in tables.
10. **Human durations.** `1 min 20 s`, `45 s`, `2 min`, never `1.3333 min`. Use the `fmtWait` helper (§7).
11. **Nothing claims success early.** A cancel or booking shows as done only after the list is read again and confirms it.
12. **Mobile is the same app, shorter labels.** Hide decoration, keep actions. Shorten text instead of truncating with "…".

---

## 2. Theme: Geist + Paper

Light mode uses **Geist** (neutral black and white, 6px corners). Dark mode uses **Paper**
(Flexoki ink-on-paper colors, IBM Plex fonts, 3px corners). Mode follows the system unless the user picks one.

All colors come from CSS custom properties. **Never write a hex value in a component.** Use a token.

```css
:root{                                   /* Light: Geist */
  --bg:#fafafa; --surface:#ffffff; --surface-2:#f1f1f1; --line:#e8e8e8; --line-strong:#d2d2d2;
  --fg:#0a0a0a; --muted:#646464; --faint:#9b9b9b;
  --accent:#0a0a0a; --accent-soft:#ececec; --on-accent:#ffffff;
  --good:#16794a; --good-soft:#e5f4eb; --warn:#a35200; --warn-soft:#fdf0e1; --bad:#c9252d; --bad-soft:#fdeceb;
  --chart-faint:#b0b0b0; color-scheme:light;
  --font-ui:"Geist", "Segoe UI", system-ui, sans-serif;
  --font-data:"Geist Mono", ui-monospace, Menlo, Consolas, monospace;
  --r:6px;
}
:root[data-mode="dark"]{                 /* Dark: Paper (Flexoki) */
  --bg:#100f0f; --surface:#1c1b1a; --surface-2:#282726; --line:#343331; --line-strong:#4a4845;
  --fg:#cecdc3; --muted:#91908a; --faint:#605e5b;
  --accent:#6199c8; --accent-soft:#1a2c40; --on-accent:#100f0f;
  --good:#8fa33c; --good-soft:#1d220e; --warn:#d0a215; --warn-soft:#2a220a; --bad:#de6f64; --bad-soft:#2c1513;
  --chart-faint:#575653; color-scheme:dark;
  --font-ui:"IBM Plex Sans", "Segoe UI", system-ui, sans-serif;
  --font-data:"IBM Plex Mono", ui-monospace, Menlo, Consolas, monospace;
  --r:3px;
}
```

Paper's `--muted`, `--accent` and `--bad` are a little lighter than stock Flexoki (same hue), so text in them reads at 4.5:1 or better on every Paper surface and on its own `-soft` tint (shared guide, 2026-12-10). `--faint` is only for borders and disabled or past items, never for text that must be read.

| Token | Use for |
|---|---|
| `--bg` | Page background, sidebar background |
| `--surface` | Clickable cards, inputs, overlay side panel |
| `--surface-2` | Hover fill, segmented-control track, chips, table header |
| `--line` / `--line-strong` | Section dividers / input and button borders |
| `--fg` / `--muted` / `--faint` | Main text / secondary text and labels / disabled and past |
| `--accent`, `--accent-soft` | Selection, focus, primary button |
| `--good`, `--warn`, `--bad` (+ `-soft`) | State only: text/icon in the strong color, fill in the soft one |

Fonts: Geist, Geist Mono, IBM Plex Sans and IBM Plex Mono are **bundled** in `app/static/fonts/` (woff2, SIL Open Font
License) and loaded with `@font-face` from `app/static/fonts/fonts.css` (in this repo: `Web/static/fonts/`). Never load fonts or anything else from a CDN:
the app runs on the LAN and must work without outside services. Fallbacks are in the stacks above.

### Setting the mode

Set `data-mode="light|dark"` on `<html>` before first paint (a small inline script in `<head>`),
from the saved preference or `prefers-color-scheme`. This avoids a flash of the wrong theme.

---

## 3. Type and spacing

| Element | Size | Weight | Notes |
|---|---|---|---|
| Body | 15px, line-height 1.5 | 400 | `--font-ui` |
| Page title `h1` | 1.45rem | 600 | letter-spacing −0.01em |
| Section heading `h2` | 1.05rem | 600 | |
| Label / eyebrow | .8rem | 500 | `--muted`, sentence case |
| Small text | .84rem | 400 | `--muted` for help text |
| Table header `th` | .8rem | 500 | `--muted`, sentence case |
| Data (times, ids) | .88em | 400 | `--font-data`, `tabular-nums` |

Spacing steps: **4, 8, 12, 16, 28, 36 px**. 16px between items in a section, 28px between columns,
36px between flat grid columns. Pages have 120px bottom padding so floating UI never covers the last row.

Corners: `--r` (6px light / 3px dark) for cards and inputs, 999px for pills, 4px for chips.

---

## 4. Components

**Section (flat panel).** Heading row (`.panel-head`: title left, actions right) over content.
Separated from the next section by `border-top:1px solid var(--line)`. No background, no side borders.

**Buttons.**
- Default: `--surface` fill, `--line-strong` border, 6px radius, `padding:7px 13px`; small: `4px 9px`, .8rem.
- Primary: `--accent` fill, `--on-accent` text. **One primary per screen** (Confirm booking, Book a desk).
- Quiet: no border, `--muted` text. Use for secondary links like "This month".
- Danger: quiet until hover, then `--bad` text on `--bad-soft`. Solid red only inside a confirm step.

**Segmented control** (List / Map, areas, mode). `--surface-2` track, the selected item is `--surface` with a hairline border.

**Pill** (status). Rounded, .78rem, 600. Soft fill + strong text of its state color. Use sparingly: one per fact.

**Chip** (equipment, tags). `--surface-2`, `--muted`, 4px radius, never colored.

**Banner** (alerts). Only for something that needs action (Rule 3). One line saying what happened, one saying what to do, and the action button.
Information notes are not banners: they're plain text with a 2px `--line-strong` left border.

**Tables.** Sentence-case `th` on `--surface-2`. Highlighted rows use `color-mix(in srgb, var(--accent-soft) 55%, transparent)`, never a stripe.

**Lists of rows** (bookings, priority order). Rows separated by a 1px bottom border, padding 8–14px. No boxes around rows.
Row actions on the right; reorder arrows are transparent until hover.

**Calendar day cell.** Clickable card (it's a choice, Rule 1). Shows the day number and one short note:

| State | Look | Note |
|---|---|---|
| Your booking | normal card | `● W220` in `--good` |
| Bookable, free | normal card | "Free" / "No desk yet" |
| Selected | accent border + `--accent-soft` | |
| Today | "Today" tag next to the number | |
| Not bookable yet | dashed border, `--faint`, disabled | "Opens Wed" / "Not open yet" |
| Past | no border, `--faint`, disabled | |
| Outside the shown month | 45% opacity | |

Below 520px each note switches to its short form ("Book", "Today", "Wed 16"). Never truncate with "…".

**Floor map.** SVG with zoom controls in a bar above the plan (+, −, Fit). Legend below.
Markers: free = open ring, taken = small gray dot, yours = green dot, fixed = hatched square,
selected = ring around the dot, priority = small numbered badge. Markers shrink with zoom so they never overlap.
Pinch / Ctrl+scroll / +− to zoom, drag to pan.

---

## 5. Page layouts

**Shell.** Left sidebar (logo, nav with small right-aligned hints such as counts) and main column.
Header row: page title + date and clock on the left, status pills on the right (pills hidden on Status itself and on phones, except Auto).
Below 820px the sidebar becomes a top tab bar that scrolls sideways, with a fade on the right edge.

Navigation: **Status · My bookings · Desk priority · Auto-booking · Release metrics.**
There is no Book / Swap page: booking is an overlay (below).

**Status (compact).** One row strip with five cells: Booking server, Session, AccessToken, EliteSession, Keeper.
Each cell shows the label, the value, one sub-line and at most one action (Re-seed, Stop). Then Recent events.
The re-seed box opens by itself only when the session is dead and closes after recovery.
Strip: 5 columns → 2 below 1000px → 1 below 520px.

**My bookings.** Two columns: **month calendar** (Mon–Fri weeks, ‹ › by month, "This month")
on the left, **Upcoming** list on the right with Refresh and **Book a desk**.
Clicking a booked day highlights its list row. Clicking a free day opens the booking overlay on that date.
Below 1100px: the list only.

**Booking overlay (book / swap).** Full screen, opened from Book a desk, a free calendar day, a Swap button, or "Book by hand".
- Top bar: Close · ‹ date › (steps through bookable days) · area tabs · "13 free · 14 taken" · List / Map.
- The map fills all remaining space. The floor map is the main thing on this screen, so give it as much room as possible.
- Right panel (340px): selected desk, area, equipment, swap steps, prepared request (collapsed), **Confirm**.
- Close or Esc returns to the page it was opened from.
- Below 820px: the panel moves under the map. The map is 62vh tall and opens zoomed to fill the height (drag sideways, Fit shows all).

**Desk priority.** Desk tiles (clickable cards) on the left, "Your order" as plain rows on the right.

**Auto-booking.** On/off, state, next release and days on one row, then Shot plan and Last release side by side, then Rehearsal.

**Release metrics.** Stat row, chart capped at 380px high, then the replay map. Placeholder data is labelled with a quiet note, not a banner.

---

## 5a. Bridge pages

The UniFi Bridge (`Web/static/bridge/`) applies §5's principles to its own pages: flat sections, each status shown
once, alerts only when something needs action, the most-used screens get the most room, controls in a bar above the
content, and on phones the same app with shorter labels.

**Shell.** Left rail: the mark, "UniFi Bridge" and the version; the menu **Status · Cameras · Sensors · Modules ·
Logs** (Sensors only while its module is on); at the foot, how the cameras' connection to Protect stands and the
Theme control (Auto / Light / Dark, saved in the browser as `bridge-mode`). The Protect line is hidden on Status,
whose strip says it. Below 820px the rail becomes a top bar with the menu scrolling sideways; its foot is hidden and
the mode follows the system.

**Status.** Page title with "Checked just now · refreshes every 5 s" and a quiet Open logs. Then:
- the **strip**, four cells: Bridge (the overall state with its lamp: "Running" and how long it has been up when all
  is well, otherwise what is wrong and how many things need a look), Cameras
  (connected to Protect / running, and how many are stopped), Streams (sending / total), Services (up / total).
  4 columns → 2 below 1000px.
- **Needs attention**, only when something does: one row per problem with a Problem or Warning pill, what happened,
  what to do and a button for it. A container problem is said here, not again in the Container table.
- When the health check itself does not answer: one red banner with what happened and Open logs, nothing else.
- **Cameras**: one card per camera (a link: the only cards on the page) with its state, streams, detection and
  connected time. Then **Container** (one table row per service), **Hardware**, and **Modules** and **Sensors** side
  by side, and the footer.

**Cameras.** One table row per camera (name and what it is, Protect state, streams, detection, source, Open).
**Add camera** is the one primary action. How cameras reach Protect is an information note, not a card.

**Camera page.** Crumbs, the name with one state pill and how long, what the camera is. Tabs Overview · Settings ·
Streams · Logs in a bar above the content. Overview: the stream choice (High / Medium / Low) in a bar above the
snapshot, which gets the wide column; flat sections for Protect connection (Start or Stop, Restart, and a quiet
Remove that asks first), PTZ, Audio, Doorbell, Frigate detections, Simulate events and Video player. File inputs
are never shown bare: a hidden input, a default button ("Choose clip…") and the chosen name next to it in `--muted`.

**Add camera.** The five steps as a row of numbers above the content (phones: the numbers and the current step's
name). Each step is flat sections with one primary button (Check the camera, Next, Create camera, Start).

**Sensors.** One flat section per ESPHome device with its entities table and a quiet Remove; Alarm triggers with the
Protect connection line under the table; Recent alarm calls. Forms open in place as flat sections.

**Modules.** One row per module: name, state pill, scope, description and its switch. The pill is the state; the
switch has no second On/Off word.

**Logs.** The controls in bars above the table: source (All, Bridge and cameras, go2rtc, Web page) and level as
segmented controls, search, Pause and Download. The table uses the data font; below 600px a line becomes two rows.

---

## 6. Writing

- Sentence case. Short labels: "Free", "Booked", "Opens Wed".
- Say what happened and what happens next: "Cancelled W224 Fri 11 Dec, verified gone."
- Dates: `Mon 14 Dec` (day, number, short month). Times: `12:00:04`. Ranges: `7 – 18 Dec`.
- Relative times under 2 s say "just now".
- No exclamation marks, no "Oops", no "Successfully".

---

## 7. Helpers

```js
// Human-readable wait: 45 s, 2 min, 1 min 20 s
const fmtWait = s => s < 60 ? s + ' s'
  : (s % 60 ? `${Math.floor(s / 60)} min ${s % 60} s` : (s / 60) + ' min');
```

---

## 8. Breakpoints

| Width | Change |
|---|---|
| ≤ 1100px | My bookings drops the calendar, list only |
| ≤ 1000px | Status strip goes to 2 columns |
| ≤ 820px | Sidebar → top tabs; header pills hidden except Auto; booking overlay stacks |
| ≤ 520px | One column; calendar notes use short forms; booking rows wrap actions below |

Check every change at 1280 × 800 and 375 × 812 in both light and dark mode.

---

## 9. Review checklist

Before a page change is done:

- [ ] No new box around something you can't click.
- [ ] No status shown twice on one screen; no "all good" banner.
- [ ] No hex colors in components, only tokens. Works in light and dark mode.
- [ ] Sentence case; no letter-spaced caps.
- [ ] Numbers in the data font; durations through `fmtWait`.
- [ ] Controls don't overlap the map, chart or list.
- [ ] Phone: nothing truncated with "…", tabs scroll, one primary action reachable.
- [ ] Success shown only after the server state is read back.
