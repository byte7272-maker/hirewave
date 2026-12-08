"""The canonical registry of connectable job-site providers.

One source of truth for the sites a user can connect a session to — their display label,
real login URL, and category — shared by the unified Connect hub, the capture helper
(``jobsearch.connect``), and the extension, so none of them hardcodes its own list.

Connecting a site means capturing the user's *session cookies* (never a password) after
they sign in on the provider's own page; these are the providers that supports.
"""

from __future__ import annotations

#: provider id -> display + real login page + a coarse category (board | network | ats).
JOB_SITE_PROVIDERS: dict[str, dict] = {
    "linkedin": {"label": "LinkedIn", "login_url": "https://www.linkedin.com/login", "category": "network"},
    "indeed": {"label": "Indeed", "login_url": "https://secure.indeed.com/account/login", "category": "board"},
    "glassdoor": {"label": "Glassdoor", "login_url": "https://www.glassdoor.com/profile/login_input.htm", "category": "board"},
    "ziprecruiter": {"label": "ZipRecruiter", "login_url": "https://www.ziprecruiter.com/authn/login", "category": "board"},
    "dice": {"label": "Dice", "login_url": "https://www.dice.com/dashboard/login", "category": "board"},
    "monster": {"label": "Monster", "login_url": "https://www.monster.com/login", "category": "board"},
    "greenhouse": {"label": "Greenhouse", "login_url": "https://app.greenhouse.io/users/sign_in", "category": "ats"},
    "workday": {"label": "Workday", "login_url": "https://www.workday.com/en-us/signin.html", "category": "ats"},
}

#: Back-compat alias for the capture helper's original map name.
LOGIN_URLS: dict[str, str] = {k: v["login_url"] for k, v in JOB_SITE_PROVIDERS.items()}


def login_url(provider: str) -> str:
    """The provider's real login page, or a sensible ``www.<provider>.com`` guess."""
    p = (provider or "").strip().lower()
    spec = JOB_SITE_PROVIDERS.get(p)
    return spec["login_url"] if spec else f"https://www.{p}.com"


def provider_catalog(connected: set[str] | None = None) -> list[dict]:
    """The catalog the Connect hub renders: id, label, login_url, category, and whether the
    user already has a connected session for it."""
    connected = {c.lower() for c in (connected or set())}
    return [
        {"id": pid, "label": spec["label"], "login_url": spec["login_url"],
         "category": spec["category"], "connected": pid in connected}
        for pid, spec in JOB_SITE_PROVIDERS.items()
    ]
