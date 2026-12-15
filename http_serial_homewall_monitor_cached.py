from collections import deque
import serial
import datetime
import time
import subprocess
import re
import random
import threading
import json
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BAUD_RATE = 115200
OUTPUT_FILE = "all_homewall_serial_output.txt"
WORD_LIST_FILE = "WordList.txt"

# The Pi's fixed LAN address is 192.168.4.46.
# Bind to all interfaces so the service is reachable at:
# http://192.168.4.46:8080
HTTP_HOST = "0.0.0.0"
HTTP_PORT = 8080
RECENT_CLIMB_CACHE_SIZE = 200


def get_current_date():
    return datetime.datetime.now().strftime("%Y-%m-%d")


def search_and_return_integers(filename, phrase):
    pattern = re.compile(r"(?<=- )(-?\d+(?:\s*,\s*-?\d+){19})")

    with open(filename, "r", encoding="utf-8", errors="replace") as file:
        lines = file.readlines()

    for i in range(len(lines) - 1, -1, -1):
        if phrase.lower() in lines[i].lower():
            # Search forward from this name for the associated problem line
            for j in range(i + 1, min(i + 20, len(lines))):
                match = pattern.search(lines[j])
                if match:
                    return match.group(1)

    return None

def extract_last_two_words(phrase):
    cleaned_phrase = "".join(
        character
        for character in phrase
        if character.isalpha() or character.isspace()
    )
    words = cleaned_phrase.split()
    return " ".join(words[-2:]) if len(words) >= 2 else cleaned_phrase


def get_serial_port_name():
    command = 'dmesg | grep "cdc_acm 1-1.1:1.0:"'
    dmesg_output = subprocess.check_output(
        command,
        shell=True,
        stderr=subprocess.STDOUT,
    ).decode("utf-8", errors="replace")

    lines = [line for line in dmesg_output.splitlines() if line.strip()]
    if not lines:
        raise FileNotFoundError("No matching Arduino entry found in dmesg.")

    line = lines[-1]
    print(line)

    match = re.search(r"tty([^\s:]+)", line)
    if not match:
        raise FileNotFoundError("Matching dmesg line did not contain a tty device.")

    serial_port = "/dev/" + match.group(0)
    print("Using serial port:", serial_port)
    return serial_port


TIMESTAMPED_LINE_PATTERN = re.compile(
    r"^(?P<timestamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) - (?P<message>.*)$"
)
LEVEL_PATTERN = re.compile(r"^Level:\s*(?P<level>\d+)\b")


HOLDS = re.compile(r"^(-?\d+(?:\s*,\s*-?\d+){19})\s*,?\s*$")


class ClimbCache:
    """One serial writer, multiple HTTP readers. Oldest entry first."""
    def __init__(self, size):
        self.entries = deque(maxlen=size)
        self.lock = threading.Lock()
        self.pending = None

    def restore(self, filename):
        with open(filename, encoding="utf-8", errors="replace") as source:
            for line in source:
                match = TIMESTAMPED_LINE_PATTERN.match(line.rstrip("\r\n"))
                if match:
                    self.feed(match["timestamp"], match["message"].strip())
        print(f"Restored {len(self.entries)} recent climbs")

    def feed(self, timestamp, message):
        if message == "grw":
            self.pending = dict(timestamp=timestamp, name=None, level=None, holds=None)
            return
        entry = self.pending
        if entry is None or not message:
            return
        if entry["name"] is None:
            entry["name"] = message
            return
        if message.startswith("ilookup:"):
            self.pending = None
            return
        if entry["level"] is None:
            level = LEVEL_PATTERN.match(message)
            if level:
                entry["level"] = int(level["level"])
                with self.lock:
                    self.entries.append(entry)
            return
        # Stop at another problem selection to avoid attaching unrelated holds.
        if message.startswith("Setting Problem:"):
            if "setting" in entry:
                self.pending = None
            else:
                entry["setting"] = True
            return
        holds = HOLDS.fullmatch(message)
        if holds:
            with self.lock:
                entry["holds"] = holds[1]
            self.pending = None

    def recent(self, limit):
        with self.lock:
            return [{key: item[key] for key in ("name", "level", "timestamp")}
                    for item in list(reversed(self.entries))[:limit]]

    def lookup(self, name):
        key = name.strip().casefold()
        with self.lock:
            for item in reversed(self.entries):
                if item["name"].casefold() == key:
                    return item["holds"]
        return None


cache = ClimbCache(RECENT_CLIMB_CACHE_SIZE)


class HomeWallRequestHandler(BaseHTTPRequestHandler):
    def send_json(self, status_code, payload):
        encoded = json.dumps(payload, indent=2).encode("utf-8")

        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self):
        request = urlparse(self.path)

        if request.path in ("/", "/health"):
            self.send_json(
                200,
                {
                    "status": "ok",
                    "service": "homewall",
                    "recent_climbs_endpoint": "/api/recent-climbs?limit=5",
                },
            )
            return

        if request.path == "/api/recent-climbs":
            query = parse_qs(request.query)

            try:
                limit = int(query.get("limit", ["5"])[0])
            except ValueError:
                self.send_json(400, {"error": "limit must be an integer"})
                return

            limit = max(1, min(limit, RECENT_CLIMB_CACHE_SIZE))
            climbs = cache.recent(limit)

            self.send_json(
                200,
                {
                    "count": len(climbs),
                    "climbs": climbs,
                },
            )
            return

        self.send_json(404, {"error": "not found"})

    def log_message(self, format_string, *args):
        print(
            f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} - HTTP - "
            + format_string % args
        )


def run_http_server():
    server = ThreadingHTTPServer((HTTP_HOST, HTTP_PORT), HomeWallRequestHandler)
    print(f"HTTP server available at http://192.168.4.46:{HTTP_PORT}")
    server.serve_forever()


def load_words():
    defaults = ["hello", "world"]

    try:
        with open(WORD_LIST_FILE, "r", encoding="utf-8") as word_file:
            words = [line.strip() for line in word_file if line.strip()]
        return words if words else defaults
    except OSError:
        print("Failed to read WordList.txt. Using default words.")
        return defaults


def main():
    words = load_words()
    ser = serial.Serial()
    new_open = True

    if not Path(OUTPUT_FILE).exists():
        Path(OUTPUT_FILE).touch()
    cache.restore(OUTPUT_FILE)
    http_thread = threading.Thread(target=run_http_server, daemon=True)
    http_thread.start()

    with open(OUTPUT_FILE, "a", encoding="utf-8") as file:
        try:
            while True:
                try:
                    if not ser.is_open:
                        new_open = True
                        serial_port_name = get_serial_port_name()

                        if serial_port_name:
                            ser = serial.Serial(
                                serial_port_name,
                                BAUD_RATE,
                                timeout=2,
                            )
                            print(f"Serial port opened: {serial_port_name}")

                    if ser.is_open and new_open:
                        new_open = False
                        ser.write(b":V\n")
                        ser.flush()

                    data = ser.readline().decode(
                        "utf-8",
                        errors="replace",
                    ).strip()

                    if not data:
                        continue

                    if data.startswith("grw"):
                        word1 = random.choice(words)
                        word2 = random.choice(words)

                        while len(word1) + len(word2) + 1 > 16:
                            word1 = random.choice(words)
                            word2 = random.choice(words)

                        generated_name = f"{word1} {word2}"
                        ser.write((generated_name + "\n").encode("utf-8"))
                        ser.flush()
                        print(f"Generated: {generated_name}")

                    if data.startswith("ilookup:"):
                        phrase = data[len("ilookup:"):]
                        phrase = extract_last_two_words(phrase)
                        result = cache.lookup(phrase)
                        if result is None:
                            result = search_and_return_integers(OUTPUT_FILE, phrase)
                        print("Finding:", phrase)

                        if result:
                            data_to_send = ":X" + result
                            ser.write(data_to_send.encode("utf-8"))
                            ser.flush()
                            print(data_to_send)
                        else:
                            print("Phrase or problem not found.")

                    timestamp = datetime.datetime.now().strftime(
                        "%Y-%m-%d %H:%M:%S"
                    )
                    file.write(f"{timestamp} - {data}\n")

                    if data.startswith("grw"):
                        file.write(f"{timestamp} - {generated_name}\n")

                    file.flush()
                    cache.feed(timestamp, data)
                    if data.startswith("grw"):
                        cache.feed(timestamp, generated_name)
                    print(f"{timestamp} - {data}")

                except Exception as error:
                    print(f"Serial port error: {error}")

                    try:
                        ser.close()
                    except Exception:
                        pass

                    time.sleep(20)

        except KeyboardInterrupt:
            print("Program terminated by user.")

        finally:
            try:
                ser.close()
            except Exception:
                pass


if __name__ == "__main__":
    main()
