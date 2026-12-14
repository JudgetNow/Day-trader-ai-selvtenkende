"""Logg: hver beslutning med begrunnelse (decisions.jsonl), hver runde (rounds.jsonl) og en lesbar oppsummering."""
import json
import os
from datetime import datetime, timezone


class Journal:
    def __init__(self, cfg):
        self.dir = cfg.journal_dir
        os.makedirs(self.dir, exist_ok=True)
        self.dry = cfg.dry_run

    def _append(self, name, obj):
        with open(os.path.join(self.dir, name), "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")

    def decision(self, round_id, row):
        self._append("decisions.jsonl", {"ts": datetime.now(timezone.utc).isoformat(), "round": round_id,
                                         "dry_run": self.dry, **row})

    def round(self, obj):
        self._append("rounds.jsonl", {"ts": datetime.now(timezone.utc).isoformat(), "dry_run": self.dry, **obj})

    def event(self, kind, msg, **kw):
        self._append("events.jsonl", {"ts": datetime.now(timezone.utc).isoformat(), "kind": kind, "msg": msg,
                                      "dry_run": self.dry, **kw})

    def text(self, name, content):
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as f:
            f.write(content)

    def summary(self, md):
        with open(os.path.join(self.dir, "summary.md"), "a", encoding="utf-8") as f:
            f.write(md + "\n")
        p = os.getenv("GITHUB_STEP_SUMMARY")
        if p:
            with open(p, "a", encoding="utf-8") as f:
                f.write(md + "\n")
