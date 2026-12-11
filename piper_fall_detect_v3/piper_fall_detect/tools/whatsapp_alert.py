"""
PIPER fall sensor -> WhatsApp alerts (via the free CallMeBot API)

Runs on the Raspberry Pi (or the laptop) next to the Mosquitto broker.
It listens to the fall node over MQTT and sends a WhatsApp message when:

  * FALL ALERT  - a fall was detected            (event "fall", level "fall")
  * CHECK       - dropped into sitting, PIPER is asking "are you okay?"
                                                (event "fall", level "check")
  * ALL CLEAR   - after an alert: got up / said they're OK  (event "cleared" / "recovered")
  * OFFLINE     - the fall sensor lost power or Wi-Fi for OFFLINE_GRACE_S
  * BACK ONLINE - the sensor came back after an offline message

The fall node firmware is NOT changed: it already publishes these MQTT messages.

Setup (once):
  1. On each caregiver phone, get a CallMeBot key (see README steps in the chat / project doc).
  2. Fill in CONTACTS and BROKER below.
  3. pip install paho-mqtt
  4. python whatsapp_alert.py --test     (sends one test message to every contact)
  5. python whatsapp_alert.py            (keep it running)

Options:
  --test     send a test message and exit
  --dry-run  print messages instead of sending them (no internet needed)
"""
import json
import queue
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime

# ------------------------------------------------------------------ settings
# Every caregiver who should get the alert: phone with country code, and the
# apikey that CallMeBot sent to THAT phone (each phone has its own key).
CONTACTS = [
    {"name": "Caregiver 1", "phone": "+60123456789", "apikey": "123456"},
    # {"name": "Caregiver 2", "phone": "+60198765432", "apikey": "654321"},
]

BROKER = "localhost"        # on the Pi: "localhost". On the laptop: the Pi's IP, e.g. "172.20.10.10"
PORT = 1883
MQTT_USER = ""              # fill in once the broker password is turned on
MQTT_PASS = ""

ROOM_NAMES = {"fall01": "Bedroom"}   # node id -> room name used in the message

SEND_CHECKS = True          # also send the gentle "are you okay?" check (sitting after a drop)
SEND_ALL_CLEAR = True       # send "all clear" after an alert is cleared
OFFLINE_GRACE_S = 60        # sensor must be offline this long before we warn
REPEAT_EVERY_S = 300        # while a FALL stays active, remind every 5 min (0 = never)
# ---------------------------------------------------------------------------

DRY_RUN = "--dry-run" in sys.argv
API = "https://api.callmebot.com/whatsapp.php"

REASON_TEXT = {
    # names exactly as fall_algo.h reasonName() sends them
    "sudden_drop": "a sudden drop, still on the floor",
    "sudden_drop_sitting": "a sudden drop into a sitting position",   # v3.6 firmware
    "descent_then_still": "a fall, then lying still",
    "descent_then_on_floor": "a fall, then staying on the floor",
    "long_lie": "lying still on the floor for 30 seconds",
    "floor_too_long": "on the floor for more than 2 minutes",
    "lost_from_view_on_floor": "lost from view while on the floor",
    "sat_after_drop_not_up": "sitting on the floor after a drop, not up again",
    "sat_after_drop_still": "sitting still on the floor after a drop",
    "sitting_on_floor_too_long": "sitting on the floor for 10 minutes",
}
CLEAR_TEXT = {
    "recovered": "They got up again",
    "user_ok": "They said they're OK",
    "manual": "Someone cleared the alert",
}


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


# ------------------------------------------------------------------ sending
outbox = queue.Queue()


def send_now(contact, text):
    if DRY_RUN:
        log(f"(dry run) to {contact['name']}: {text}")
        return True
    url = API + "?" + urllib.parse.urlencode(
        {"phone": contact["phone"], "text": text, "apikey": contact["apikey"]})
    for attempt in (1, 2, 3):
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                body = r.read().decode("utf-8", "replace")
            if r.status == 200 and "error" not in body.lower():
                log(f"WhatsApp sent to {contact['name']}")
                return True
            log(f"CallMeBot answered for {contact['name']}: {body[:120]!r}")
        except Exception as e:  # no internet, timeout...
            log(f"Send to {contact['name']} failed ({e}), attempt {attempt}/3")
        time.sleep(5 * attempt)
    log(f"GAVE UP sending to {contact['name']}")
    return False


def sender():
    while True:
        text = outbox.get()
        for c in CONTACTS:
            send_now(c, text)
            time.sleep(2)   # the free API does not like messages too close together


def notify(text):
    outbox.put(text)


# ------------------------------------------------------------------ logic
class Watch:
    """What we know about each fall node."""

    def __init__(self):
        self.alert = {}          # node -> {"level", "reason", "since", "last_sent"}
        self.offline_since = {}  # node -> time it went offline
        self.offline_warned = set()
        self.lock = threading.Lock()

    def room(self, node):
        return ROOM_NAMES.get(node, node)

    def on_event(self, node, ev):
        name, level, reason = ev.get("event"), ev.get("level", ""), ev.get("reason", "")
        now = time.time()
        stamp = datetime.now().strftime("%H:%M")
        why = REASON_TEXT.get(reason, reason or "unknown")
        with self.lock:
            if name == "fall" and level != "check":
                self.alert[node] = {"level": "fall", "reason": reason, "since": now, "last_sent": now}
                notify(f"FALL ALERT - {self.room(node)} at {stamp}\n"
                       f"PIPER detected {why}.\n"
                       f"Please check on them now or call them.")
            elif name == "fall" and level == "check":
                if not SEND_CHECKS:
                    return
                self.alert[node] = {"level": "check", "reason": reason, "since": now, "last_sent": now}
                notify(f"CHECK - {self.room(node)} at {stamp}\n"
                       f"PIPER saw {why} and is asking \"Are you okay?\".\n"
                       f"You will get ALL CLEAR if they answer they're fine or get up.")
            elif name in ("cleared", "recovered"):
                had = self.alert.pop(node, None)
                if had and SEND_ALL_CLEAR:
                    mins = int((now - had["since"]) // 60)
                    how = CLEAR_TEXT.get(reason, "The alert was cleared")
                    notify(f"ALL CLEAR - {self.room(node)} at {stamp}\n"
                           f"{how} ({mins} min after the "
                           f"{'alert' if had['level'] == 'fall' else 'check'}).")

    def on_availability(self, node, text):
        with self.lock:
            if text == "offline":
                self.offline_since.setdefault(node, time.time())
            elif text == "online":
                self.offline_since.pop(node, None)
                if node in self.offline_warned:
                    self.offline_warned.discard(node)
                    notify(f"Fall sensor in the {self.room(node)} is back online "
                           f"({datetime.now():%H:%M}).")

    def tick(self):
        """Called every few seconds: offline warnings and fall reminders."""
        now = time.time()
        with self.lock:
            for node, t in list(self.offline_since.items()):
                if node not in self.offline_warned and now - t >= OFFLINE_GRACE_S:
                    self.offline_warned.add(node)
                    notify(f"WARNING - the fall sensor in the {self.room(node)} is OFFLINE "
                           f"(power or Wi-Fi). Falls are NOT being detected until it is back.")
            if REPEAT_EVERY_S:
                for node, a in self.alert.items():
                    if a["level"] == "fall" and now - a["last_sent"] >= REPEAT_EVERY_S:
                        a["last_sent"] = now
                        mins = int((now - a["since"]) // 60)
                        notify(f"STILL ACTIVE - FALL ALERT in the {self.room(node)} "
                               f"({mins} min). Nobody has cleared it yet.")


watch = Watch()


def handle(topic, payload):
    """topic piper/event/<node> or piper/availability/<node>"""
    parts = topic.split("/")
    if len(parts) != 3:
        return
    kind, node = parts[1], parts[2]
    text = payload.decode("utf-8", "replace").strip()
    if kind == "event":
        try:
            ev = json.loads(text)
        except ValueError:
            log(f"bad event on {topic}: {text!r}")
            return
        log(f"{node}: {ev.get('event')} {ev.get('level', '')} {ev.get('reason', '')}")
        watch.on_event(node, ev)
    elif kind == "availability":
        log(f"{node}: {text}")
        watch.on_availability(node, text)


# ------------------------------------------------------------------ main
def main():
    if not CONTACTS or CONTACTS[0]["apikey"] == "123456":
        log("Fill in CONTACTS (phone + apikey) at the top of this file first.")
        if not DRY_RUN:
            sys.exit(1)

    if "--test" in sys.argv:
        text = (f"PIPER test message ({datetime.now():%d %b %H:%M}). "
                f"If you can read this, fall alerts will reach this phone.")
        ok = all([send_now(c, text) for c in CONTACTS])
        log("Test done: check WhatsApp." if ok else "Test FAILED for at least one phone (see above).")
        return

    threading.Thread(target=sender, daemon=True).start()

    import paho.mqtt.client as mqtt
    try:  # paho-mqtt 2.x
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="piper-whatsapp")
    except AttributeError:  # paho-mqtt 1.x
        client = mqtt.Client(client_id="piper-whatsapp")
    if MQTT_USER:
        client.username_pw_set(MQTT_USER, MQTT_PASS)

    def on_connect(c, userdata, flags, rc, *args):
        log(f"Connected to MQTT broker {BROKER}:{PORT}")
        c.subscribe([("piper/event/+", 1), ("piper/availability/+", 1)])

    def on_disconnect(c, *args):
        log("Lost the MQTT broker, reconnecting...")

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = lambda c, u, m: handle(m.topic, m.payload)
    client.reconnect_delay_set(min_delay=1, max_delay=30)

    while True:
        try:
            client.connect(BROKER, PORT, keepalive=30)
            break
        except OSError as e:
            log(f"Cannot reach the broker at {BROKER}:{PORT} ({e}); retrying in 10 s")
            time.sleep(10)

    client.loop_start()
    log("Waiting for fall alerts. Press Ctrl+C to stop.")
    try:
        while True:
            watch.tick()
            time.sleep(5)
    except KeyboardInterrupt:
        log("Stopped.")
    finally:
        client.loop_stop()


if __name__ == "__main__":
    main()
