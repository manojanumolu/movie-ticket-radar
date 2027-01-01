"""GitHub's public list of the engine watchdog's runs, for the administrator's
diagnostics. One small request a quarter of an hour at most, with no token."""

from __future__ import annotations

from typing import Any

import requests
import streamlit as st

from config.store import GITHUB_REPO

RUNS = "https://api.github.com/repos/{repo}/actions/workflows/engine-watchdog.yml/runs?per_page=10"


@st.cache_data(ttl=900, show_spinner=False)
def recent() -> list[dict[str, Any]]:
    answer = requests.get(RUNS.format(repo=GITHUB_REPO), timeout=6, headers={"Accept": "application/vnd.github+json"})
    answer.raise_for_status()
    runs = answer.json().get("workflow_runs")
    return [{k: r.get(k) for k in ("event", "status", "conclusion", "created_at", "updated_at", "display_title")} for r in runs or [] if isinstance(r, dict)]
