"""Varsler til deg: GitHub-issue i dette repoet (du får e-post fra GitHub), advarsel i Actions-loggen,
og ntfy hvis NTFY_TOPIC er satt. Ett varsel per tema per dag."""
import logging
import os

import requests

log = logging.getLogger("notify")


class Notifier:
    def __init__(self, state, dry_run, live=False):
        self.state, self.dry, self.live = state, dry_run, live

    def live_log(self, day: str, text: str):
        """Kun live-boten: en kommentar per runde i ett GitHub-issue per dag (du får e-post, og status kan leses mens jobben går)."""
        if not self.live:
            return
        repo, token = os.getenv("GITHUB_REPOSITORY"), os.getenv("GITHUB_TOKEN")
        if not (repo and token):
            return
        h = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        try:
            num = self.state.get("live_issue")
            if not num:
                r = requests.post(f"https://api.github.com/repos/{repo}/issues", headers=h, timeout=15,
                                  json={"title": f"[LIVE-LOGG] {day}" + (" (tørrkjøring)" if self.dry else ""),
                                        "body": "Løpende status fra live-boten, én kommentar per runde.",
                                        "labels": ["live-logg"]})
                r.raise_for_status()
                num = self.state["live_issue"] = r.json()["number"]
            requests.post(f"https://api.github.com/repos/{repo}/issues/{num}/comments", headers=h, timeout=15,
                          json={"body": text[:60000]}).raise_for_status()
        except Exception as e:
            log.warning("live-logg feilet: %s", e)

    def send(self, key: str, title: str, body: str):
        sent = self.state.setdefault("notified", [])
        if key in sent:
            return
        sent.append(key)
        prefix = "[DRY RUN] " if self.dry else ""
        print(f"::warning title={prefix}{title}::{body}")
        log.warning("VARSEL: %s - %s", title, body)
        repo, token = os.getenv("GITHUB_REPOSITORY"), os.getenv("GITHUB_TOKEN")
        if repo and token:
            try:
                requests.post(f"https://api.github.com/repos/{repo}/issues", timeout=15,
                              headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                              json={"title": prefix + title, "body": body + "\n\n(automatisk varsel fra trading-boten)",
                                    "labels": ["bot-varsel"]}).raise_for_status()
            except Exception as e:
                log.warning("kunne ikke lage issue: %s", e)
        topic = os.getenv("NTFY_TOPIC")
        if topic:
            try:
                requests.post(f"https://ntfy.sh/{topic}", data=body.encode(), timeout=10,
                              headers={"Title": (prefix + title).encode("ascii", "ignore").decode()})
            except Exception as e:
                log.warning("ntfy feilet: %s", e)
