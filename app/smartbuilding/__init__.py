import os
from datetime import datetime

import redis
from elasticsearch import Elasticsearch
from flask import Flask, jsonify, render_template
from pymongo import MongoClient


def create_app():
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024  # RM-15: 100 Mo maximum
    app.secret_key = os.environ["SECRET_KEY"]             # signs the session cookie
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

    # Connections to the three databases (addresses come from docker-compose.yml)
    app.es = Elasticsearch(os.environ["ELASTICSEARCH_URL"])
    app.mongo = MongoClient(os.environ["MONGO_URL"], serverSelectionTimeoutMS=3000)
    app.redis = redis.Redis.from_url(os.environ["REDIS_URL"], decode_responses=True, socket_timeout=3)

    @app.route("/health")
    def health():
        checks = {
            "elasticsearch": lambda: app.es.ping(),
            "mongodb": lambda: app.mongo.admin.command("ping"),
            "redis": lambda: app.redis.ping(),
        }
        services = {}
        for name, check in checks.items():
            try:
                services[name] = "ok" if check() else "error"
            except Exception:
                services[name] = "error"
        healthy = all(state == "ok" for state in services.values())
        return jsonify(status="ok" if healthy else "degraded", services=services), (200 if healthy else 503)
   
   
    from .auth import bp as auth_bp, init_auth
    app.register_blueprint(auth_bp)
    init_auth(app)   # unique index + first admin

    from .auth import login_required

    @app.route("/")
    @login_required
    def index():
        return render_template("home.html")   # data is loaded by the page from /api/v1/dashboard

    from .uploads import bp as uploads_bp
    app.register_blueprint(uploads_bp)

    from .search import bp as search_bp
    app.register_blueprint(search_bp)

    from .api import bp as api_bp, docs_bp
    app.register_blueprint(api_bp)
    app.register_blueprint(docs_bp)

    from .kibana import bp as kibana_bp
    app.register_blueprint(kibana_bp)

    from .sensors import bp as sensors_bp
    app.register_blueprint(sensors_bp)

    from .alerts import bp as alerts_bp, init_alerts
    app.register_blueprint(alerts_bp)
    init_alerts(app)   # unique rule name + 3 default rules

    from .predictions import bp as predictions_bp
    app.register_blueprint(predictions_bp)

    from .ml.train import train_in_background_if_missing
    train_in_background_if_missing(app.es)   # first start: learn from the history in a thread

    from .webhooks import bp as webhooks_bp
    app.register_blueprint(webhooks_bp)

    from .live import init_live
    init_live(app)

    @app.errorhandler(413)
    def too_large(error):
        return render_template("upload.html", error="Fichier trop volumineux : 100 Mo maximum."), 413

    # Values used by every page (footer year, stylesheet version for the browser cache)
    css_path = os.path.join(app.static_folder, "css", "app.css")

    @app.context_processor
    def inject_layout():
        try:
            version = int(os.path.getmtime(css_path))
            js_version = int(os.path.getmtime(os.path.join(app.static_folder, "js", "live.js")))
        except OSError:
            version = js_version = 0
        return {"YEAR": datetime.now().year, "CSS_VERSION": version, "JS_VERSION": js_version}

    @app.template_filter("fr_number")
    def fr_number(value):
        """1340 -> '1 340', 30.8 -> '30,8' (French number format)."""
        if value is None:
            return "–"
        text = f"{value:,.2f}".rstrip("0").rstrip(".") if isinstance(value, float) else f"{value:,}"
        return text.replace(",", " ").replace(".", ",")

    @app.template_filter("fr_datetime")
    def fr_datetime(value, seconds=False):
        """'2026-11-24T14:49:00.000Z' -> '24/11/2026 14:49' (UTC)."""
        if not value:
            return "–"
        text = f"{value[8:10]}/{value[5:7]}/{value[0:4]} {value[11:16]}"
        return text + value[16:19] if seconds else text

    @app.template_filter("fr_duration")
    def fr_duration(minutes):
        """27 -> '27 min', 65 -> '1 h 05'."""
        return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60:02d}"

    @app.template_filter("type_label")
    def type_label(value):
        from .sensorlib import TYPE_LABELS
        return TYPE_LABELS.get(value, value)

    return app