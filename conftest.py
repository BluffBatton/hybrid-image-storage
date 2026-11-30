"""Keep PostgreSQL credentials out of pytest failure reports."""

import re

import pytest


_DATABASE_USERINFO = re.compile(r"\b(postgres(?:ql)?://)[^/\s'\"<>]+@", re.IGNORECASE)
_DATABASE_PASSWORD = re.compile(r"\b(password\s*=\s*)(?:'(?:\\.|[^'])*'|[^\s'\"<>]+)", re.IGNORECASE)


def _redact(text):
    text = _DATABASE_USERINFO.sub(r"\g<1><redacted>@", text)
    return _DATABASE_PASSWORD.sub(r"\g<1><redacted>", text)


def _sanitize_report(report):
    if report.failed and report.longrepr is not None:
        diagnostic = str(report.longrepr)
        redacted = _redact(diagnostic)
        if redacted != diagnostic:
            report.longrepr = redacted
    report.sections[:] = [(label, _redact(output)) for label, output in report.sections]
    return report


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    return _sanitize_report((yield))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_make_collect_report(collector):
    return _sanitize_report((yield))
