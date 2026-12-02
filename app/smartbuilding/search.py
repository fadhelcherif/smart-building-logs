import csv
import io
from datetime import datetime, timezone

from flask import Blueprint, Response, current_app, g, redirect, render_template, request, url_for

from .auth import login_required

from .searchlib import (INDEX, MAX_RESULTS, MULTI_FIELDS, PAGE_SIZE, build_query, build_sort, cache_get,
                        cache_key, cache_set, clean_choices, parse_filters, parse_page, run_search)

bp = Blueprint("search", __name__)

# Fallback choices if the aggregation fails
DEFAULT_CHOICES = {
    "zone": ["SS", "E0", "E1", "E2", "E3"],
    "level": ["INFO", "WARNING", "CRITICAL", "ERROR"],
    "type": ["temperature", "humidity", "co2", "light", "presence", "electricity", "water", "heating"],
}


def describe(params):
    """Criteria as a readable French sentence (for the history page)."""
    parts = []
    if "q" in params:
        parts.append(f"texte « {params['q']} »")
    if "zone" in params:
        parts.append("zone " + ", ".join(params["zone"]))
    if "level" in params:
        parts.append("niveau " + ", ".join(params["level"]))
    if "type" in params:
        parts.append("type " + ", ".join(params["type"]))
    if "sensor_id" in params:
        parts.append(f"capteur {params['sensor_id']}")
    if "date_from" in params:
        parts.append("depuis le " + params["date_from"][:16].replace("T", " à "))
    if "date_to" in params:
        parts.append("jusqu'au " + params["date_to"][:16].replace("T", " à "))
    return " ; ".join(parts) or "Aucun critère (tous les logs)"


def short_date(text):
    """'2026-10-23T08:00:00' -> '23/10'"""
    return f"{text[8:10]}/{text[5:7]}"


def summarize(params):
    """Short criteria for the results page: 'zone E2 · 23/10 → 24/10'."""
    parts = []
    if "q" in params:
        parts.append(f"« {params['q']} »")
    for field, label in (("level", "niveau"), ("zone", "zone"), ("type", "type")):
        if field in params:
            parts.append(f"{label} " + ", ".join(params[field]))
    if "sensor_id" in params:
        parts.append(f"capteur {params['sensor_id']}")
    if "date_from" in params and "date_to" in params:
        parts.append(f"{short_date(params['date_from'])} → {short_date(params['date_to'])}")
    elif "date_from" in params:
        parts.append("depuis le " + short_date(params["date_from"]))
    elif "date_to" in params:
        parts.append("jusqu'au " + short_date(params["date_to"]))
    return " · ".join(parts) or "tous les logs"


# Sorting: first click order of each column (date: newest first, level: most severe first, sensor: A to Z)
SORT_FIRST_ORDER = {"date": "desc", "level": "desc", "sensor": "asc"}


def parse_sort(args):
    sort = args.get("sort", "date")
    order = args.get("order", "desc")
    return (sort if sort in SORT_FIRST_ORDER else "date"), (order if order in ("asc", "desc") else "desc")


def get_choices():
    """Zones, levels and types found in the index (cached like a search)."""
    key = cache_key({"aggregation": "choices"})
    choices = cache_get(key)
    if choices:
        return choices
    try:
        response = current_app.es.search(
            index=INDEX, size=0,
            aggs={field: {"terms": {"field": field, "size": 50}} for field in MULTI_FIELDS},
        )
        choices = clean_choices({
            field: [b["key"] for b in response["aggregations"][field]["buckets"]]
            for field in MULTI_FIELDS
        })
    except Exception:
        return DEFAULT_CHOICES
    # Empty index: keep the fixed lists so the form is still usable
    choices = {field: choices[field] or DEFAULT_CHOICES[field] for field in MULTI_FIELDS}
    cache_set(key, choices)
    return choices


# ---------- MongoDB history ----------

def history_collection():
    return current_app.mongo["smartbuilding"]["search_history"]


def save_history(params, total, from_cache):
    try:
        history_collection().insert_one({
            "params": {k: v for k, v in params.items() if k not in ("sort", "order")},
            "total_hits": total,
            "from_cache": from_cache,
            "searched_at": datetime.now(timezone.utc),
            "user": g.user["username"],
        })
    except Exception:
        pass   # history is optional, the search must still work


def recent_searches(limit):
    """Latest searches of the current user (an admin sees everyone's), as rows for the templates."""
    query = {} if g.user["role"] == "admin" else {"user": g.user["username"]}
    docs = history_collection().find(query).sort("searched_at", -1).limit(limit)
    entries = []
    for doc in docs:
        params = {k: v for k, v in doc["params"].items() if k != "page"}
        entries.append({
            "date": doc["searched_at"].strftime("%d/%m/%Y %H:%M"),
            "criteria": describe(doc["params"]),
            "total": doc["total_hits"],
            "user": doc.get("user") or "—",
            "url": url_for("search.search", **params),
        })
    return entries


# ---------- Pages ----------

@bp.route("/search")
@login_required
def search():
    params, errors = parse_filters(request.args)
    params["page"], page_errors = parse_page(request.args, PAGE_SIZE)
    errors += page_errors
    sort, order = parse_sort(request.args)
    if (sort, order) != ("date", "desc"):
        params["sort"], params["order"] = sort, order   # only when changed (part of the cache key)

    editing = bool(request.args.get("edit"))                       # "Modifier la recherche": form only
    submitted = any(key != "edit" for key in request.args) and not editing
    filters = {k: v for k, v in params.items() if k not in ("page", "sort", "order")}
    context = {"params": params, "filters": filters, "choices": get_choices(), "errors": errors,
               "result": None, "from_cache": False, "page_size": PAGE_SIZE, "prev_url": None, "next_url": None,
               "recent": [], "sort": sort, "order": order, "sort_urls": {}, "summary": "", "total_pages": 1,
               "export_url": url_for("search.export", **filters, sort=sort, order=order),
               "edit_url": url_for("search.search", edit=1, **filters)}

    if not submitted or errors:
        try:
            context["recent"] = recent_searches(3)
        except Exception:
            pass   # the history is optional here
        return render_template("search.html", **context)

    try:
        result, from_cache = run_search(params)
    except Exception:
        context["errors"] = ["Elasticsearch est injoignable : la recherche est impossible pour le moment."]
        return render_template("search.html", **context)
    for hit in result["hits"]:
        stamp = hit.get("@timestamp", "")
        hit["full_time"] = stamp[:19].replace("T", " ")
        hit["time_label"] = f"{stamp[8:10]}/{stamp[5:7]} {stamp[11:16]}"   # 23/10 15:02
    context.update(result=result, from_cache=from_cache, summary=summarize(params))

    # Save only a submitted search, not paging or sorting
    if params["page"] == 1 and (sort, order) == ("date", "desc"):
        save_history(params, result["total"], from_cache)

    # Sort links: click again on the same column to reverse the order
    flip = {"asc": "desc", "desc": "asc"}[order]
    for key, first in SORT_FIRST_ORDER.items():
        context["sort_urls"][key] = url_for("search.search", **filters, sort=key,
                                            order=flip if key == sort else first)

    # Previous / next links keep the filters and the sort
    def page_url(page):
        return url_for("search.search", **{**params, "page": page})
    if params["page"] > 1:
        context["prev_url"] = page_url(params["page"] - 1)
    reachable = min(result["total"], MAX_RESULTS)
    if params["page"] * PAGE_SIZE < reachable:
        context["next_url"] = page_url(params["page"] + 1)
    context["total_pages"] = max(1, -(-reachable // PAGE_SIZE))
    return render_template("search.html", **context)


def csv_text(value):
    """Stop spreadsheet formulas: a text starting with = + - @ gets a leading apostrophe."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


@bp.route("/search/export")
@login_required
def export():
    """US-09: download the results of the current filters as CSV (all pages, 10 000 rows at most)."""
    params, errors = parse_filters(request.args)
    if errors:
        return redirect(url_for("search.search", **request.args.to_dict(flat=False)))
    params["sort"], params["order"] = parse_sort(request.args)
    try:
        response = current_app.es.search(index=INDEX, query=build_query(params), sort=build_sort(params), size=MAX_RESULTS)
    except Exception:
        return redirect(url_for("search.search", **request.args.to_dict(flat=False)))   # the page shows the error

    columns = ["timestamp", "sensor_id", "zone", "room", "type", "value", "unit", "level", "message"]
    out = io.StringIO()
    out.write("\ufeff")   # BOM: Excel reads the accents correctly
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(columns)
    for hit in response["hits"]["hits"]:
        row = hit["_source"]
        writer.writerow([row.get("@timestamp"), csv_text(row.get("sensor_id")), csv_text(row.get("zone")),
                         csv_text(row.get("room")), csv_text(row.get("type")),
                         "" if row.get("value") is None else row["value"], csv_text(row.get("unit")),
                         csv_text(row.get("level")), csv_text(row.get("message"))])
    name = f"logs_{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.csv"
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@bp.route("/search/history")
@login_required
def history():
    try:
        entries = recent_searches(20)
    except Exception:
        return render_template("search_history.html", entries=[],
                               error="MongoDB est injoignable : l'historique est indisponible.")
    return render_template("search_history.html", entries=entries, error=None)
