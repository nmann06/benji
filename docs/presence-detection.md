# Knowing whether the owner is home, and in their room

Research notes, 2026-12-07. Why it matters: Benji would speak alerts only when the owner is in
the room, post them in Discord when they aren't, and could turn on the lights on the way in,
skip "goodnight" checks when away, pause music when they leave, and so on.

Two questions, with different answers:
- **Home or away?** Cheap and mostly solved by the phone.
- **In my room?** Needs something in the room. hyde is in the room, which helps a lot.

## What hyde already has
- **Find My** (private/tools/findmy.py): the iPhone's location and battery, refreshed every
  few minutes. That's home/away right now.
- **A Bluetooth adapter** (hci0, unblocked), in the room.
- **The USB webcam** (/dev/video0) and its mic, which Benji already listens on.
- **Kasa lights** (the owner switching them is a sign of presence), and hyde's own keyboard
  and mouse idle time.
- **Tailscale**, though the iPhone isn't on it at the moment.

## The ways, best first for this setup

### 1. Bluetooth from hyde: room level, no new hardware (recommended)
An iPhone (and an Apple Watch or AirPods) sends Bluetooth LE advertisements every few hundred
milliseconds, including with the screen off. Its address is randomized about every 15
minutes, but it can be resolved with the phone's IRK (identity resolving key). Linux gets
the IRK when the phone is paired, and keeps it in `/var/lib/bluetooth/<adapter>/<phone>/info`.
ESPresense and Bermuda use the same trick.

- **How:** a small `benji/presence.py` thread with `bleak` scans passively, resolves each
  random address with the IRK (AES-128, a few lines with `cryptography`), and keeps a
  smoothed RSSI.
  - In the room: RSSI above about -70 dBm for 10 s.
  - Left the room: nothing above about -85 dBm for 2 to 3 minutes.
  - Calibrate once by standing at the door.
- **Room accuracy:** good. A drywall wall costs 5 to 10 dB, so "in the room" and "next door"
  separate with a threshold. A phone left on the desk counts as you being there, so
  combine it with 4 or 5.
- **Cost:** free; a one-time pairing of the iPhone with hyde.
- **Risks:**
  - iOS slows its advertising when locked and still; testing shows it's still every 1 to 2 s.
  - The scan shares the adapter with any Bluetooth audio.

### 2. iPhone Shortcuts automations: home/away, instant
Personal automations in the Shortcuts app: "When I arrive/leave home" (geofence) and "When my
iPhone joins/leaves Wi-Fi <home network>". Each runs "Get contents of URL" as a POST to Benji
(over Tailscale, or the existing Funnel URL with a secret).

- **Accuracy:** home/away only. Wi-Fi join is the quickest arrival signal; Wi-Fi leave is
  noisy because the phone drops Wi-Fi when asleep, so leaving needs a geofence or 10
  minutes away to confirm it.
- **Cost:** free; 10 minutes of setup on the phone. iOS 17 and later can run these without
  asking each time.
- **Pairs with Find My** as a check: no "away" while Find My puts the phone at home.

### 3. Find My location (already built)
- **Accuracy:** home/away within the geofence. It updates every few minutes at best, more
  slowly when the phone is still.
- **Use:** as a slow, sure fallback, and to reject a false "away" from Wi-Fi.

### 4. The webcam: room level, phone-free
A person detector on the RTX 3060 (YOLOv8n or MediaPipe), one frame every few seconds,
nothing stored or sent anywhere.

- **Accuracy:** sees the person, phone or not, but only within the camera's view. It fails
  in the dark (no IR on most webcams) and from behind the camera.
- **Cost:** free; a little GPU (Whisper already uses it). Privacy is fine if frames never
  leave memory, but the camera light being on all the time may bother you.
- **Use:** only to confirm, e.g. one look when Bluetooth says the phone is here but nothing
  else has happened in 30 minutes.

### 5. Activity hyde can already see: weak but free
- **Keyboard and mouse idle time** on hyde (logind `IdleHint`, or `xprintidle`) and the
  Windows laptop (Tailscale online, or a small agent).
- **Speech or noise** on the mic: Benji's voice loop already has the audio and could keep a
  "sound in the room in the last N minutes" flag (no recording, just a level).
- **Kasa switches** changed by hand.

Each one only says "someone was here recently", never "they left", so they're good for
keeping presence on, not for turning it off.

### 6. mmWave radar: the best room-level sensor, about $15 to $70
A 24 GHz radar picks up breathing-level movement, so it sees someone sitting still or asleep,
which PIR motion sensors miss.
- **DIY:** HLK-LD2410 plus an ESP32 running ESPHome, about $15.
- **Ready-made:** Everything Presence Lite (ESPHome), or Aqara FP2 (zones, but set up in
  Aqara's app).
- **Talking to Benji:** without Home Assistant, Benji can read an ESPHome device directly
  with `aioesphomeapi`, or over MQTT.
- **Accuracy:** the most reliable "someone is in this room", phone or not. It can be fooled
  by fans and curtains moving. Range-gate it to the room.
- **Use:** if 1 + 2 turn out not to be enough, add this.

### 7. Others, for completeness
- **PIR motion sensors:** cheap, but they miss a still person. Use with mmWave, not alone.
- **Door contact sensor:** gives "door opened" events, useful with mmWave to tell entering
  from leaving.
- **Wi-Fi CSI sensing (ESP32):** experimental and finicky. Skip.
- **Router DHCP/ARP or pinging the phone:** iPhones sleep their Wi-Fi and use private MAC
  addresses, so this is unreliable for an iPhone. Skip.
- **Bermuda/ESPresense nodes in other rooms:** only needed if Benji should track more than
  one room.
- **Calendar inference** ("in class"): a hint for the briefing, not presence.

## Recommended plan
1. **Shortcuts (2):** Wi-Fi join and geofence leave POST to Benji. That's home/away, with
   Find My (3) as the check.
2. **Bluetooth (1):** room presence from the paired iPhone's resolved RSSI, with hyde
   activity (5) to keep it on while you work.
3. **Combine them:** a `presence.state()` of `room`, `home` or `away`, with its confidence
   and how long it's held. Benji's alerts then speak when `room`, post when not; the panel
   shows it; the voice "are you there?" logic can use it.
4. **Only if needed:** add an LD2410 mmWave (6) for the still-and-phoneless case (asleep, or
   the phone charging elsewhere).

## Sources
- BLE room presence: [ESPresense](https://github.com/dkalwat/ESPresense),
  [Bermuda BLE with ESPHome proxies](https://www.derekseaman.com/2025/12/home-assistant-track-whos-in-each-room-with-esphome-bermuda-ble.html),
  [PadSpan HA](https://community.home-assistant.io/t/padspan-ha-room-level-ble-presence-tracking-with-floor-plans-3d-maps-and-calibration-exiting-alpha-march-2026/991375),
  [MQTT room presence](https://www.home-assistant.io/integrations/mqtt_room/),
  [ESPresense vs Bluetooth proxies](https://community.home-assistant.io/t/use-esp32-for-bluetooth-room-presence-detection/478022/11)
- mmWave: [ESPHome mmWave thread](https://community.home-assistant.io/t/mmwave-presence-detection-esphome-style/382778?page=21),
  [ESP32-C6 mmWave build](https://community.home-assistant.io/t/building-a-native-home-assistant-mmwave-presence-sensor-with-esphome-on-esp32-c6/983120),
  [mmWave vs Wi-Fi sensing](https://community.home-assistant.io/t/mmwave-vs-wi-fi-sensing/1010785),
  [best mmWave presence sensors](https://computingforgeeks.com/best-mmwave-presence-sensor/)
