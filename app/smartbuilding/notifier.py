"""Notifications of alerts: email (smtplib) and webhook (urllib).
Used by the alert worker, the "Tester" button and "Renvoyer les notifications".

Settings come from the environment (.env): SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, SMTP_TLS,
ALERT_EMAIL_FROM, ALERT_EMAIL_TO, ALERT_WEBHOOK_URL, ALERT_WEBHOOK_FORMAT, APP_PUBLIC_URL.
The password is never printed or logged.
"""
import json
import os
import smtplib
import socket
import ssl
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr

SENDER_NAME = "Smart Building – Alertes"


class EmailError(Exception):
    """An email that could not be sent. The message is in French and safe to show."""


def settings():
    password = os.environ.get("SMTP_PASSWORD", "")
    return {
        "host": os.environ.get("SMTP_HOST", "").strip(),
        "port": int(os.environ.get("SMTP_PORT", "587") or 587),
        "user": os.environ.get("SMTP_USER", "").strip(),
        "password": "".join(password.split()),        # Google shows the app password in 4 groups of letters
        "tls": os.environ.get("SMTP_TLS", "false").strip().lower() in ("true", "1", "yes"),
        "from": os.environ.get("ALERT_EMAIL_FROM", "").strip(),
        "to": [a.strip() for a in os.environ.get("ALERT_EMAIL_TO", "").split(",") if a.strip()],
    }


def sender_address(conf):
    """Gmail ignores a fake From: when it is another domain than the account, use the account."""
    if conf["user"] and "@" in conf["user"]:
        if not conf["from"] or conf["from"].split("@")[-1].lower() != conf["user"].split("@")[-1].lower():
            return conf["user"]
    return conf["from"] or "alertes@smartbuilding.local"


def connect(conf):
    """Open the SMTP connection: port 465 = SSL from the start, SMTP_TLS = STARTTLS, otherwise plain (Mailpit)."""
    context = ssl.create_default_context()
    if conf["port"] == 465:
        server = smtplib.SMTP_SSL(conf["host"], conf["port"], timeout=10, context=context)
    else:
        server = smtplib.SMTP(conf["host"], conf["port"], timeout=10)
        if conf["tls"]:
            server.starttls(context=context)
    if conf["user"] and (conf["tls"] or conf["port"] == 465):    # no login without TLS (Mailpit)
        server.login(conf["user"], conf["password"])
    return server


def send_email(subject, body):
    """Send one email to ALERT_EMAIL_TO. Raises EmailError (French message) if it fails."""
    conf = settings()
    if not conf["host"] or not conf["to"]:
        raise EmailError("Email non configuré : SMTP_HOST et ALERT_EMAIL_TO sont obligatoires.")

    message = EmailMessage()
    message["From"] = formataddr((SENDER_NAME, sender_address(conf)))
    message["To"] = ", ".join(conf["to"])
    message["Subject"] = subject
    message.set_content(body)

    try:
        with connect(conf) as server:
            server.send_message(message, to_addrs=conf["to"])
    except smtplib.SMTPAuthenticationError:
        if "gmail" in conf["host"]:
            raise EmailError("Authentification Gmail refusée : vérifiez le mot de passe d'application.")
        raise EmailError("Authentification SMTP refusée : vérifiez l'identifiant et le mot de passe.")
    except smtplib.SMTPRecipientsRefused:
        raise EmailError("Destinataire refusé par le serveur SMTP : vérifiez ALERT_EMAIL_TO.")
    except (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected, ConnectionError, TimeoutError, OSError):
        raise EmailError(f"Serveur SMTP injoignable ({conf['host']}:{conf['port']}).")
    except smtplib.SMTPException as error:
        text = str(error).replace(conf["password"], "***") if conf["password"] else str(error)
        raise EmailError(f"Erreur SMTP : {text[:150]}")
    return conf["to"]


def alert_email(alert, rule):
    """Subject and body of the email of a new alert."""
    place = f"{alert['zone']} · salle {alert['room']} ({alert['sensor_id']})" if alert.get("sensor_id") else "tout le bâtiment"
    subject = f"[{alert['severity']}] {alert['rule_name']} — {alert.get('sensor_id') or 'tout le bâtiment'}"
    body = (f"{alert['message']}\n\n"
            f"Gravité : {alert['severity']}\n"
            f"Règle : {alert['rule_name']}\n"
            f"Lieu : {place}\n"
            f"Heure : {alert['triggered_at']:%d/%m/%Y %H:%M} UTC\n"
            f"Voir : {alert_url(alert)}\n")
    return subject, body


# ---------- Webhook ----------

WEBHOOK_TIMEOUT = 5            # seconds
WEBHOOK_WAITS = [2, 5]         # seconds to wait before the 2nd and the 3rd attempt (3 attempts in total)
WEBHOOK_FORMATS = ["json", "discord", "slack", "teams"]


def alert_url(alert):
    base = os.environ.get("APP_PUBLIC_URL", "http://localhost:8000").rstrip("/")
    return f"{base}/alerts?status=all"


def webhook_payload(alert, event, webhook_format):
    """The body to POST: our own JSON, or the one Discord / Slack / Teams expect."""
    triggered = alert["triggered_at"]
    url = alert_url(alert)
    if webhook_format == "json":
        return {"event": event, "alert_id": str(alert.get("_id") or "test"), "rule": alert["rule_name"],
                "severity": alert["severity"], "sensor_id": alert.get("sensor_id"), "zone": alert.get("zone"),
                "room": alert.get("room"), "value": alert.get("value"), "unit": alert.get("unit"),
                "message": alert["message"], "triggered_at": triggered.strftime("%Y-%m-%dT%H:%M:%SZ"), "url": url}
    place = f"{alert['zone']} · salle {alert['room']}" if alert.get("sensor_id") else "tout le bâtiment"
    icon = "🔴" if alert["severity"] == "CRITICAL" else "🟠"
    title = ("Test : " if event == "alert.test" else "") + f"{icon} [{alert['severity']}] {alert['rule_name']}"
    text = f"{title}\n{alert['message']}\nLieu : {place}\n{url}"
    if webhook_format == "discord":
        return {"content": text}
    if webhook_format == "slack":
        return {"text": text}
    return {"@type": "MessageCard", "@context": "https://schema.org/extensions",    # teams
            "summary": title, "title": title, "text": text.split("\n", 1)[1].replace("\n", "<br>")}


def post_json(url, payload):
    """One POST. Returns None if it worked, otherwise a short French reason."""
    request = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=WEBHOOK_TIMEOUT):
            return None                       # 2xx
    except urllib.error.HTTPError as error:
        return f"HTTP {error.code}"
    except (TimeoutError, socket.timeout):
        return "timeout"
    except urllib.error.URLError as error:
        return "timeout" if isinstance(error.reason, (TimeoutError, socket.timeout)) else "serveur injoignable"
    except (OSError, ValueError):
        return "adresse invalide ou serveur injoignable"


def send_webhook(alert, event):
    """POST the alert to ALERT_WEBHOOK_URL, up to 3 attempts. Returns the result to save on the alert."""
    url = os.environ.get("ALERT_WEBHOOK_URL", "http://flask:8000/webhook-test").strip()
    webhook_format = os.environ.get("ALERT_WEBHOOK_FORMAT", "json").strip().lower()
    if webhook_format not in WEBHOOK_FORMATS:
        webhook_format = "json"
    if not url.startswith(("http://", "https://")):
        return result("webhook", "échec", "Webhook échec — ALERT_WEBHOOK_URL absente ou invalide", attempts=0)
    payload = webhook_payload(alert, event, webhook_format)

    error = None
    for attempt in range(1, len(WEBHOOK_WAITS) + 2):
        error = post_json(url, payload)
        if error is None:
            detail = "Webhook envoyé" + (f" (essai {attempt})" if attempt > 1 else "")
            return result("webhook", "envoyé", detail, attempts=attempt)
        if attempt <= len(WEBHOOK_WAITS):
            time.sleep(WEBHOOK_WAITS[attempt - 1])
    return result("webhook", "échec", f"Webhook échec — {error} ({attempt} essais)", attempts=attempt, error=error)


# ---------- All channels of a rule ----------

def result(channel, status, detail, **more):
    """What is saved on the alert for one notification."""
    return {"channel": channel, "status": status, "detail": detail, "at": datetime.now(timezone.utc), **more}


def notify_channels(alert, rule, event="alert.triggered"):
    """Send the alert on the channels of the rule. Never raises: returns one result per channel."""
    results = []
    if "email" in rule["channels"]:
        subject, body = alert_email(alert, rule)
        if event == "alert.test":
            subject, body = "[TEST] " + subject, "Ceci est un email de test.\n\n" + body
        try:
            send_email(subject, body)
            results.append(result("email", "envoyé", "Email envoyé"))
        except EmailError as error:
            results.append(result("email", "erreur", str(error)))
        except Exception as error:
            results.append(result("email", "erreur", f"Erreur inattendue : {type(error).__name__}"))
    if "webhook" in rule["channels"]:
        try:
            results.append(send_webhook(alert, event))
        except Exception as error:
            results.append(result("webhook", "échec", f"Webhook échec — erreur inattendue : {type(error).__name__}"))
    return results


def test_alert(rule, username):
    """A fake alert used by the "Tester" button."""
    return {"rule_name": rule["name"], "severity": rule["severity"], "sensor_id": None, "zone": None, "room": None,
            "value": None, "unit": None, "triggered_at": datetime.now(timezone.utc),
            "message": f"Test de la règle « {rule['name']} » demandé par {username}"}
