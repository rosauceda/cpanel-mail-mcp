import pytest

from cpanel_mail_mcp import imap_ops


@pytest.fixture(autouse=True)
def _forget_uidvalidity():
    """Each test builds its own fake server; the UIDVALIDITY a previous test
    saw for a folder of the same name must not leak into it."""
    imap_ops._uidvalidity_seen.clear()
    yield
    imap_ops._uidvalidity_seen.clear()
