"""The app only answers Host 127.0.0.1/localhost, so TestClient must not use its default 'testserver'."""
from fastapi.testclient import TestClient

_init = TestClient.__init__


def _local(self, app, base_url="http://127.0.0.1", **kw):
    _init(self, app, base_url, **kw)


TestClient.__init__ = _local
