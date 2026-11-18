import json
import os
import secrets
from datetime import datetime, timezone
from functools import wraps

from bson import ObjectId
from flask import (Blueprint, current_app, g, redirect, render_template, request,
                   session, url_for)
from pymongo.errors import DuplicateKeyError
from werkzeug.security import check_password_hash, generate_password_hash

bp = Blueprint("auth", __name__)

ROLES = {"admin": "Administrateur", "utilisateur": "Utilisateur"}
SESSION_TTL = 8 * 3600        # 8 hours, renewed on each request
MAX_FAILS = 5                 # failed logins allowed per username...
FAIL_WINDOW = 15 * 60         # ...within 15 minutes
MIN_PASSWORD = 8


def users_collection():
    return current_app.mongo["smartbuilding"]["users"]


def init_auth(app):
    """Create the unique index and the first admin (called once at startup)."""
    users = app.mongo["smartbuilding"]["users"]
    users.create_index("username", unique=True)
    username = os.environ.get("ADMIN_USERNAME")
    password = os.environ.get("ADMIN_PASSWORD")
    if username and password and not users.find_one({"role": "admin"}):
        try:
            users.insert_one(new_user(username, password, "admin"))
        except DuplicateKeyError:
            pass   # another worker created it at the same time


def new_user(username, password, role):
    return {
        "username": username,
        "password_hash": generate_password_hash(password),   # never store the plain password
        "role": role,
        "active": True,
        "created_at": datetime.now(timezone.utc),
        "last_login": None,
    }


# ---------- Redis sessions ----------

def create_session(user):
    sid = secrets.token_urlsafe(32)
    data = {"user_id": str(user["_id"]), "username": user["username"], "role": user["role"]}
    current_app.redis.setex(f"session:{sid}", SESSION_TTL, json.dumps(data))
    session["sid"] = sid   # only the id goes in the cookie


def destroy_session():
    sid = session.pop("sid", None)
    if sid:
        current_app.redis.delete(f"session:{sid}")


@bp.before_app_request
def load_user():
    """Fill g.user from Redis on every request (None if not logged in)."""
    g.user = None
    sid = session.get("sid")
    if not sid:
        return
    raw = current_app.redis.get(f"session:{sid}")
    data = json.loads(raw) if raw else None
    # The account may have been deactivated since the login
    account = users_collection().find_one({"_id": ObjectId(data["user_id"]), "active": True}) if data else None
    if not account:
        destroy_session()
        return
    current_app.redis.expire(f"session:{sid}", SESSION_TTL)   # renew the TTL
    g.user = data


@bp.app_context_processor
def inject_roles():
    return {"ROLES": ROLES}


# ---------- Access control ----------

def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if g.user is None:
            # Remember the page only for GET requests (a POST page cannot be reopened)
            next_url = request.full_path.rstrip("?") if request.method == "GET" else None
            return redirect(url_for("auth.login", next=next_url))
        return view(*args, **kwargs)
    return wrapper


def role_required(role):
    def decorator(view):
        checked = login_required(view)

        @wraps(view)
        def wrapper(*args, **kwargs):
            if g.user is not None and g.user["role"] != role:
                return render_template("403.html"), 403
            return checked(*args, **kwargs)
        return wrapper
    return decorator


# ---------- Login / logout ----------

def safe_next(target):
    """Accept only a local path, to avoid redirecting to another site."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return url_for("search.search")


@bp.route("/login", methods=["GET", "POST"])
def login():
    next_url = request.values.get("next", "")
    if g.user:
        return redirect(safe_next(next_url))
    if request.method == "GET":
        return render_template("login.html", next_url=next_url)

    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    fail_key = f"login_fail:{username}"
    redis = current_app.redis

    if int(redis.get(fail_key) or 0) >= MAX_FAILS:
        return render_template("login.html", next_url=next_url, username=username,
                               error="Trop de tentatives échouées. Réessayez dans 15 minutes."), 429

    user = users_collection().find_one({"username": username})
    if not user or not user["active"] or not check_password_hash(user["password_hash"], password):
        if redis.incr(fail_key) == 1:
            redis.expire(fail_key, FAIL_WINDOW)
        return render_template("login.html", next_url=next_url, username=username,
                               error="Identifiant ou mot de passe incorrect."), 401

    redis.delete(fail_key)
    users_collection().update_one({"_id": user["_id"]}, {"$set": {"last_login": datetime.now(timezone.utc)}})
    session.clear()
    create_session(user)
    return redirect(safe_next(next_url))


@bp.route("/logout", methods=["POST"])
@login_required
def logout():
    destroy_session()
    session.clear()
    return redirect(url_for("auth.login"))


# ---------- Account management (admin) ----------

def render_users(error=None, success=None, form=None, status=200):
    users = list(users_collection().find().sort("created_at", 1))
    return render_template("users.html", users=users, error=error, success=success,
                           form=form or {}), status


@bp.route("/users", methods=["GET", "POST"])
@role_required("admin")
def users():
    if request.method == "GET":
        return render_users()

    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    role = request.form.get("role", "")
    form = {"username": username, "role": role}
    if not username:
        return render_users("Le nom d'utilisateur est obligatoire.", form=form, status=400)
    if len(password) < MIN_PASSWORD:
        return render_users(f"Le mot de passe doit contenir au moins {MIN_PASSWORD} caractères.", form=form, status=400)
    if role not in ROLES:
        return render_users("Rôle invalide.", form=form, status=400)
    try:
        users_collection().insert_one(new_user(username, password, role))
    except DuplicateKeyError:
        return render_users("Ce nom d'utilisateur existe déjà.", form=form, status=409)
    return render_users(success=f"Compte « {username} » créé.")


@bp.route("/users/<user_id>/toggle", methods=["POST"])
@role_required("admin")
def toggle_user(user_id):
    try:
        oid = ObjectId(user_id)
    except Exception:
        return render_users("Compte introuvable.", status=404)
    user = users_collection().find_one({"_id": oid})
    if not user:
        return render_users("Compte introuvable.", status=404)
    if user_id == g.user["user_id"]:
        return render_users("Vous ne pouvez pas désactiver votre propre compte.", status=400)
    users_collection().update_one({"_id": oid}, {"$set": {"active": not user["active"]}})
    return redirect(url_for("auth.users"))
