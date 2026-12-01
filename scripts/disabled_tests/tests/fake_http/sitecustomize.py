"""
Fake network for the retestClosedIssues pipeline tests.

Python imports sitecustomize automatically at start-up when this directory is on
PYTHONPATH.  If FAKE_HTTP_FILE is set, urllib.request.urlopen is replaced so the
real issue_status.py runs unmodified but never touches the network.

FAKE_HTTP_FILE is a JSON object mapping a URL (query string ignored) to either
  - a JSON value, served as the JSON response body, or
  - a string starting with "text:", served verbatim as the body.
  - {"__error__": <code>, "headers": {...}}, answered as that HTTP error.
Any URL that is not listed answers HTTP 404, which makes issue_status.py exit
non-zero, so a test that forgets to fake a URL fails loudly.
"""
import json
import os
import urllib.error
import urllib.request

_path = os.environ.get('FAKE_HTTP_FILE')

if _path:
    with open(_path, encoding='utf-8') as _f:
        _responses = json.load(_f)

    class _Response:
        status = 200

        def __init__(self, body: bytes):
            self._body = body

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _urlopen(req, timeout=None):
        url = req.full_url if hasattr(req, 'full_url') else str(req)
        entry = _responses.get(url.split('?')[0])
        if entry is None:
            raise urllib.error.HTTPError(url, 404, 'URL not faked by the test', {}, None)
        if isinstance(entry, dict) and '__error__' in entry:
            raise urllib.error.HTTPError(url, entry['__error__'], 'faked error',
                                         entry.get('headers', {}), None)
        if isinstance(entry, str) and entry.startswith('text:'):
            return _Response(entry[len('text:'):].encode('utf-8'))
        return _Response(json.dumps(entry).encode('utf-8'))

    urllib.request.urlopen = _urlopen
