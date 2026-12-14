"""Varsler til deg: GitHub-issue i dette repoet (du får e-post fra GitHub), advarsel i Actions-loggen,
og ntfy hvis NTFY_TOPIC er satt. Ett varsel per tema per dag."""
import logging
import os

import requests

log = logging.getLogger("notify")


class Notifier:
    def __init__(self, state, dry_run):
        self.state, self.dry = state, dry_run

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
