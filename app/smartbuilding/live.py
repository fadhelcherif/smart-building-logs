"""Live sensor stream: Kafka -> background thread -> WebSocket -> browsers.

A thread reads the topic "sensor-readings" and keeps the last 60 seconds in memory.
Every browser connected to /ws/live gets each new reading, and live metrics once per second.
"""
import json
import os
import queue
import socket
import threading
import time
from collections import deque
from datetime import datetime, timezone

from flask import Blueprint, g, render_template, request
from flask_sock import Sock
from kafka import KafkaConsumer

from .auth import login_required

bp = Blueprint("live", __name__)
sock = Sock()

TOPIC = "sensor-readings"
GROUP_ID = "flask-live"      # own consumer group (offsets are never committed: we always start at the latest)
WINDOW = 60                  # seconds kept for the metrics
RECENT_MAX = 200             # readings sent to a browser when it connects
ALERT_LEVELS = ("WARNING", "CRITICAL", "ERROR")


class Stream:
    """Shared state: the recent readings and the connected browsers."""

    def __init__(self):
        self.lock = threading.Lock()
        self.recent = deque(maxlen=RECENT_MAX)   # last readings, newest at the end
        self.window = deque()                    # (arrival time, level, sensor_id, lag) over the last 60 s
        self.clients = set()                     # one queue per connected browser
        self.kafka_ok = False
        self.started = False

    def broadcast(self, message):
        """Put a JSON text in the queue of every browser (a full queue = slow browser: skip)."""
        for client in list(self.clients):
            try:
                client.put_nowait(message)
            except queue.Full:
                pass

    def add_reading(self, reading):
        now = time.time()
        reading["room"] = reading.get("sensor_id", "").split("-")[-1]
        try:
            sent = datetime.fromisoformat(reading["timestamp"].replace("Z", "+00:00"))
            reading["lag_seconds"] = round(max(0.0, now - sent.timestamp()), 1)
        except (KeyError, ValueError):
            reading["lag_seconds"] = None
        with self.lock:
            self.recent.append(reading)
            self.window.append((now, reading.get("level"), reading.get("sensor_id"), reading["lag_seconds"]))
            # "kind" = message kind ("type" is already the sensor type)
            self.broadcast(json.dumps({"kind": "reading", **reading}))

    def metrics(self):
        """Numbers shown in the live counters, computed from the last 60 seconds."""
        now = time.time()
        with self.lock:
            while self.window and now - self.window[0][0] > WINDOW:
                self.window.popleft()
            entries = list(self.window)
        per_second = [0] * WINDOW                  # readings per second, oldest first
        for arrival, _, _, _ in entries:
            per_second[WINDOW - 1 - (int(now) - int(arrival))] += 1
        lags = [lag for _, _, _, lag in entries if lag is not None]
        return {
            "kind": "metrics",
            "kafka_ok": self.kafka_ok,
            "readings_per_second": round(sum(per_second[-10:]) / 10, 1),   # average over the last 10 s
            "warning": sum(1 for e in entries if e[1] == "WARNING"),
            "critical": sum(1 for e in entries if e[1] == "CRITICAL"),
            "error": sum(1 for e in entries if e[1] == "ERROR"),
            "active_sensors": len({e[2] for e in entries}),
            "avg_lag_seconds": round(sum(lags) / len(lags), 1) if lags else None,
            "per_second": per_second,
        }


stream = Stream()


# ---------- Background threads ----------

def broker_reachable(bootstrap):
    """True if the Kafka port answers (used for the green/red indicator)."""
    host, port = bootstrap.split(":")
    try:
        socket.create_connection((host, int(port)), timeout=1).close()
        return True
    except OSError:
        return False


def read_kafka(bootstrap):
    """Read the topic forever. If Kafka is down or restarts, wait and connect again."""
    while True:
        consumer = None
        try:
            consumer = KafkaConsumer(TOPIC, bootstrap_servers=bootstrap, group_id=GROUP_ID,
                                     auto_offset_reset="latest", enable_auto_commit=False)
            while True:
                batches = consumer.poll(timeout_ms=1000)
                stream.kafka_ok = broker_reachable(bootstrap)
                for records in batches.values():
                    for record in records:
                        try:
                            stream.add_reading(json.loads(record.value))
                        except ValueError:
                            pass   # not a JSON message: ignore it
        except Exception as error:
            print(f"Kafka indisponible ({error}), nouvel essai dans 5 s", flush=True)
        finally:
            stream.kafka_ok = False
            if consumer is not None:
                try:
                    consumer.close(autocommit=False)
                except Exception:
                    pass
        time.sleep(5)


def send_metrics():
    """Once per second, send the live metrics to every browser."""
    while True:
        time.sleep(1)
        if stream.clients:
            message = json.dumps(stream.metrics())
            with stream.lock:
                stream.broadcast(message)


def init_live(app):
    """Called by create_app: routes + background threads (the app works even if Kafka is down)."""
    sock.init_app(app)
    app.register_blueprint(bp)
    bootstrap = os.environ.get("KAFKA_BOOTSTRAP")
    if bootstrap and not stream.started:
        stream.started = True
        threading.Thread(target=read_kafka, args=(bootstrap,), daemon=True).start()
        threading.Thread(target=send_metrics, daemon=True).start()


# ---------- Routes ----------

@bp.before_request
def websocket_login():
    # A WebSocket cannot be redirected to the login page: answer 401
    if request.path == "/ws/live" and g.user is None:
        return "Connexion requise.", 401


@bp.route("/live")
@login_required
def live():
    return render_template("live.html")


@sock.route("/ws/live", bp=bp)
def live_socket(ws):
    messages = queue.Queue(maxsize=1000)
    with stream.lock:
        history = list(stream.recent)
        stream.clients.add(messages)
    try:
        # A new browser first gets the latest readings, so its table is not empty
        ws.send(json.dumps({"kind": "history", "readings": history}))
        ws.send(json.dumps(stream.metrics()))
        while True:
            try:
                ws.send(messages.get(timeout=5))
            except queue.Empty:
                ws.send(json.dumps(stream.metrics()))   # keeps the connection alive
    finally:
        with stream.lock:
            stream.clients.discard(messages)
