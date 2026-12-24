"""Test receiver for webhooks: POST /webhook-test keeps the last 50 payloads in Redis, GET shows them (admin)."""
import json
from datetime import datetime, timezone

from flask import Blueprint, current_app, jsonify, redirect, render_template, request, url_for

from .auth import role_required

bp = Blueprint("webhooks", __name__)

KEY = "webhook:received"
KEEP = 50            # payloads kept
MAX_BYTES = 100_000  # the route has no login: refuse big bodies


@bp.route("/webhook-test", methods=["POST"])
def receive():
    if (request.content_length or 0) > MAX_BYTES:
        return jsonify(error="Contenu trop volumineux."), 413
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify(error="Le contenu doit être du JSON."), 400
    entry = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "payload": payload}
    current_app.redis.lpush(KEY, json.dumps(entry, ensure_ascii=False))
    current_app.redis.ltrim(KEY, 0, KEEP - 1)
    return jsonify(status="ok"), 200


@bp.route("/webhook-test", methods=["GET"])
@role_required("admin")
def list_received():
    received = []
    for text in current_app.redis.lrange(KEY, 0, KEEP - 1):          # newest first
        entry = json.loads(text)
        entry["pretty"] = json.dumps(entry["payload"], indent=2, ensure_ascii=False)
        received.append(entry)
    return render_template("webhooks.html", received=received, keep=KEEP)


@bp.route("/webhook-test/clear", methods=["POST"])
@role_required("admin")
def clear():
    current_app.redis.delete(KEY)
    return redirect(url_for("webhooks.list_received"))
