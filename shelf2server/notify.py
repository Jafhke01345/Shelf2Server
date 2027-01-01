"""Notifications: one webhook URL, auto-detected format (ntfy, Discord, Slack, Gotify, or plain JSON)."""
import json
import logging
import threading
import urllib.parse

log = logging.getLogger("shelf2server.notify")
EVENTS = {"rip_done": "A disc finished and is in your library", "rip_failed": "A rip or conversion failed",
          "review": "A scanned disc needs a decision in Review", "backup_failed": "An off-site backup failed",
          "insert": "A disc was inserted",
          "health": "Something needs attention (disk space, folders, Jellyfin)"}


def payload_for(url, title, message):
    """(url, headers, body) in the format the target service expects."""
    host = urllib.parse.urlsplit(url).netloc.lower()
    if "discord.com" in host or "discordapp.com" in host:
        return url, {"Content-Type": "application/json"}, json.dumps({"content": "**%s**\n%s" % (title, message)}).encode()
    if "hooks.slack.com" in host:
        return url, {"Content-Type": "application/json"}, json.dumps({"text": "*%s*\n%s" % (title, message)}).encode()
    if "ntfy" in host:
        return url, {"Title": title.encode("ascii", "replace").decode(), "Tags": "cd"}, message.encode("utf-8")
    if "/message" in urllib.parse.urlsplit(url).path:   # Gotify: https://host/message?token=...
        return url, {"Content-Type": "application/json"}, json.dumps({"title": title, "message": message, "priority": 5}).encode()
    return url, {"Content-Type": "application/json"}, json.dumps({"title": title, "message": message, "app": "Shelf2Server"}).encode()


class Notifier:
    def __init__(self, app):
        self.app = app
        self.last_error = ""

    def wanted(self, event):
        events = {e.strip() for e in (self.app.config.get("notify_events") or "").split(",") if e.strip()}
        return bool(self.app.config.get("notify_url")) and event in events

    def send(self, event, title, message, wait=False):
        if not self.wanted(event):
            return None
        url, headers, body = payload_for(self.app.config.get("notify_url"), title, message)

        def run():
            try:
                status, _, _ = self.app.fetch(url, headers, method="POST", data=body, timeout=10)
                self.last_error = "" if status < 400 else "HTTP %d" % status
            except Exception as exc:   # a notification must never break the job that sent it
                self.last_error = str(exc)
                log.warning("notification failed: %s", exc)
        if wait:
            run()
            return self.last_error
        threading.Thread(target=run, name="notify", daemon=True).start()
        return None

    def test(self):
        if not self.app.config.get("notify_url"):
            raise ValueError("Set a notification address first")
        url, headers, body = payload_for(self.app.config.get("notify_url"), "Shelf2Server", "Test notification: it works.")
        status, _, _ = self.app.fetch(url, headers, method="POST", data=body, timeout=10)
        if status >= 400:
            raise ValueError("The notification service answered HTTP %d" % status)
        return True
