"""Keep PostgreSQL credentials out of pytest failure reports."""

import os
import re
from urllib.parse import unquote, urlsplit

import pytest


_DATABASE_USERINFO = re.compile(r"\b(postgres(?:ql)?://)[^/\s'\"<>]+@", re.IGNORECASE)
_DATABASE_PASSWORD = re.compile(r"\b(password\s*=\s*)(?:'(?:\\.|[^'])*'|\"(?:\\.|[^\"])*\"|[^\s'\"<>]+)", re.IGNORECASE)


def _configured_passwords():
    passwords = {os.environ.get(name, "") for name in ("PGPASSWORD", "POSTGRES_PASSWORD", "POSTGRES_TEST_PASSWORD")}
    for name in ("DATABASE_URL", "TEST_DATABASE_URL"):
        value = os.environ.get(name, "")
        try:
            password = urlsplit(value).password
        except ValueError:
            continue
        if password:
            passwords.update((password, unquote(password)))
    return sorted((password for password in passwords if len(password) >= 8), key=len, reverse=True)


def _redact(text, passwords):
    text = _DATABASE_USERINFO.sub(r"\g<1><redacted>@", text)
    text = _DATABASE_PASSWORD.sub(r"\g<1><redacted>", text)
    for password in passwords:
        text = text.replace(password, "<redacted>")
    return text


def _sanitize_report(report):
    passwords = _configured_passwords()
    if report.failed and report.longrepr is not None:
        diagnostic = str(report.longrepr)
        redacted = _redact(diagnostic, passwords)
        if redacted != diagnostic:
            report.longrepr = redacted
    report.sections[:] = [(label, _redact(output, passwords)) for label, output in report.sections]
    return report


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    return _sanitize_report((yield))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_make_collect_report(collector):
    return _sanitize_report((yield))
