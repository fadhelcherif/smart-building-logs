import csv
import json
import os
from datetime import datetime, timezone

from bson import ObjectId
from flask import Blueprint, current_app, redirect, render_template, request, url_for
from werkzeug.utils import secure_filename

from .auth import role_required
from .validation import REQUIRED_COLUMNS, check_row, read_rows, validate_file

bp = Blueprint("uploads", __name__)

UPLOAD_DIR = "/app/uploads"                         # watched by Logstash
STAGING_DIR = os.path.join(UPLOAD_DIR, "staging")   # NOT watched by Logstash
ALLOWED = {"csv", "json"}                           # RM-15
STATUS_LABELS = {
    "en_attente": "En attente de confirmation",
    "rejete": "Rejeté",
    "annule": "Annulé",
    "en_cours": "Ingestion en cours",
    "termine": "Terminé",
}


# Status pill shown in the pages: (color, short label)
PILLS = {
    "en_attente": ("gray", "En attente"),
    "rejete": ("red", "Rejeté"),
    "annule": ("gray", "Annulé"),
    "en_cours": ("blue", "En cours"),
    "termine": ("green", "Terminé"),
}


def collection():
    return current_app.mongo["smartbuilding"]["uploads"]


def sync_status(r):
    """For a file being ingested: count its lines already in Elasticsearch,
    and mark it finished when they are all there."""
    if r["status"] in ("en_cours", "termine"):
        r["indexed"] = current_app.es.count(
            index="sensor-logs-*", query={"term": {"source_file": r["stored_name"]}}
        )["count"]
        expected = r["total_lines"] - r["invalid_lines"]
        if r["status"] == "en_cours" and r["indexed"] >= expected:
            collection().update_one({"_id": r["_id"]}, {"$set": {"status": "termine"}})
            r["status"] = "termine"


def upload_context():
    """The 5 latest files, for the 'Fichiers importés' card of the upload page."""
    try:
        recent = list(collection().find().sort("uploaded_at", -1).limit(5))
        for r in recent:
            sync_status(r)
    except Exception:
        recent = []   # the card is optional, the upload must still work
    return {"recent": recent, "pills": PILLS}


@bp.route("/upload", methods=["GET", "POST"])
@role_required("admin")
def upload():
    if request.method == "GET":
        return render_template("upload.html", **upload_context())

    file = request.files.get("file")
    if not file or not file.filename:
        return render_template("upload.html", error="Aucun fichier sélectionné.", **upload_context())
    name = secure_filename(file.filename)
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in ALLOWED:
        return render_template("upload.html", error="Format refusé : seuls les fichiers CSV et JSON sont acceptés.",
                               **upload_context())

    os.makedirs(STAGING_DIR, exist_ok=True)
    stored_name = f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}_{name}"
    staging_path = os.path.join(STAGING_DIR, stored_name)
    file.save(staging_path)

    report = validate_file(staging_path, ext)
    record = {
        "original_name": file.filename,
        "stored_name": stored_name,
        "format": ext,
        "size": os.path.getsize(staging_path),
        "uploaded_at": datetime.now(timezone.utc),
        "total_lines": report["total"],
        "invalid_lines": report["invalid"],
        "errors": report["errors"],
        "status": "en_attente" if report["ok"] else "rejete",
        "reason": report["reason"],
    }
    if not report["ok"]:
        os.remove(staging_path)
    record_id = collection().insert_one(record).inserted_id
    return render_template("upload.html", record=record, record_id=record_id, report=report,
                           columns=REQUIRED_COLUMNS, **upload_context())


def normalize_file(staging_path, fmt, final_path):
    """Write a clean copy for Logstash: only valid rows, columns in the fixed order.
    Logstash maps CSV columns by position, so the order must never depend on the user's file."""
    part_path = final_path + ".part"   # Logstash only reads *.csv and *.json
    try:
        with open(part_path, "w", encoding="utf-8", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=REQUIRED_COLUMNS, lineterminator="\n")
            if fmt == "csv":
                writer.writeheader()
            for _, row in read_rows(staging_path, fmt):
                if row is None or check_row(row):
                    continue   # RM-17: invalid rows are ignored
                clean = {column: row[column] for column in REQUIRED_COLUMNS}
                if fmt == "csv":
                    writer.writerow(clean)
                else:
                    out.write(json.dumps(clean, ensure_ascii=False) + "\n")
        os.replace(part_path, final_path)   # instant: Logstash never sees a half-written file
    finally:
        if os.path.exists(part_path):
            os.remove(part_path)
    os.remove(staging_path)


@bp.route("/upload/<record_id>/confirm", methods=["POST"])
@role_required("admin")
def confirm(record_id):
    record = collection().find_one({"_id": ObjectId(record_id), "status": "en_attente"})
    if record:
        normalize_file(os.path.join(STAGING_DIR, record["stored_name"]), record["format"],
                       os.path.join(UPLOAD_DIR, record["stored_name"]))
        collection().update_one({"_id": record["_id"]}, {"$set": {"status": "en_cours"}})
    return redirect(url_for("uploads.files"))


@bp.route("/upload/<record_id>/cancel", methods=["POST"])
@role_required("admin")
def cancel(record_id):
    record = collection().find_one({"_id": ObjectId(record_id), "status": "en_attente"})
    if record:
        os.remove(os.path.join(STAGING_DIR, record["stored_name"]))
        collection().update_one({"_id": record["_id"]}, {"$set": {"status": "annule"}})
    return redirect(url_for("uploads.upload"))


@bp.route("/files")
@role_required("admin")
def files():
    records = list(collection().find().sort("uploaded_at", -1))
    for r in records:
        sync_status(r)
    return render_template("files.html", records=records, labels=STATUS_LABELS, pills=PILLS)
