# A camera that is gone

A real UniFi camera that loses power shows as disconnected in Protect. The Bridge's connection to Protect (7442) doesn't need the video source, so without a check a dead camera kept its last picture and looked alive. `Unifi/drivers/source_watch.py` is that check, one per started camera, simulated cameras included.

## The rule

| | |
|---|---|
| Gone | no video packet from the **High** source for 30 s (`SOURCE_GONE_AFTER_S`) while the Bridge is reading it |
| Then | the controller connection is closed like for a stopped camera (code 1000) and not opened again. The camera stays *started* |
| Back | the first video packet connects it again; the 30 s start again |
| Camera or Bridge start | an adopted camera connects at its first video packet |
| Not adopted | never held back. After Protect adopts it, the rule waits 120 s (`ADOPTION_GRACE_S`) |
| Can't tell | no source configured, ffmpeg can't be started, the check raises or stops: the camera counts as online |

The check doesn't depend on Protect: while the connection's own High reader delivers, its data is used; otherwise the watch reads the source itself (`ffmpeg -c copy -f framecrc`, one line per video packet, nothing decoded), alternating between the stream URL and RTSP over TCP. A new attempt starts at least every 10 s while there is no video.

If go2rtc itself is down, no video reaches the Bridge or Protect, so after 30 s the cameras that read from it are disconnected too.

## What it reports

- A running camera's status and `GET /api/cameras/{file}/detail`: `"source": {"online": bool, "since": <unix seconds the video stopped, or null>}`. `online` is false only once the source is gone. Stopped cameras have no `source`.
- Health view: "Camera not answering since …"; "Waiting for the camera's video" before the first packet.
- `GET /api/cameras/{file}/frame` answers 503 while gone, and Protect's snapshot requests get no cached frame.
- Log: one line when the video stops, one when it is back.
