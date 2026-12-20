"""Local login state for the DB-free IO router tests, not a permission stub."""
from types import SimpleNamespace
from unittest.mock import patch


def io_session(*, permissions=("IO_READ",), company=901):
    from app.ui import ssai_login as login

    state = {
        login.SESSION_AUTH_USER: SimpleNamespace(user_id="fixture"),
        login.SESSION_COMPANY: {"company_id": company} if company else None,
        login.SESSION_AUTH_PERMISSIONS: list(permissions),
    }
    return patch.object(login, "st", SimpleNamespace(session_state=state))
