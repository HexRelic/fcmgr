"""Downloads. HTTPS only (redirects included), retried when the network hiccups, and never
accepted when they stop short of the length the server announced."""
from __future__ import annotations
import errno
import http.client
import os
import socket
import ssl
import time
import urllib.error
import urllib.request

from .core import Error, VERSION

ATTEMPTS = 4
DELAYS = (2, 5, 10)                                  # seconds before attempts 2, 3 and 4
RETRY_STATUS = (408, 429, 500, 502, 503, 504)
MAX_PAGE = 64 * 1024 * 1024                          # listings, release metadata, checksums
MAX_FILE = 4 * 1024 ** 3                             # kernels, root filesystems


class Interrupted(OSError):
    """The connection closed before the whole file arrived."""


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _require_https(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _require_https(url):
    if not url.lower().startswith('https://'):
        raise Error('Refusing a download address that is not HTTPS: ' + url[:200])


def _open(url, timeout):
    _require_https(url)
    req = urllib.request.Request(url, headers={'User-Agent': 'fcmgr/' + VERSION})
    return urllib.request.build_opener(_HttpsOnly()).open(req, timeout=timeout)


def _copy(res, out, limit, url):
    got = 0
    while True:
        block = res.read(1024 * 1024)
        if not block:
            break
        got += len(block)
        if got > limit:
            raise Error(f'{url} is larger than expected (over {limit // 1024 ** 2} MiB); download stopped')
        out.write(block)
    # http.client reports a connection that closes early as a normal end of file here.
    want = res.headers.get('Content-Length') or ''
    if want.isdigit() and got != int(want):
        raise Interrupted(f'the connection closed after {got} of {want} bytes')


def _permanent(exc):
    """Is trying again pointless?"""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code not in RETRY_STATUS
    if getattr(exc, 'errno', None) in (errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EACCES):
        return True                                  # our own drive, not the network
    reason = getattr(exc, 'reason', exc)
    return isinstance(reason, ssl.SSLCertVerificationError)


def _reason(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return f'HTTP {exc.code} {exc.reason}'
    return str(getattr(exc, 'reason', None) or exc) or type(exc).__name__


def _retrying(url, work):
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return work()
        except (OSError, http.client.HTTPException) as exc:       # URLError and timeouts are OSErrors
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            if attempt == ATTEMPTS or _permanent(exc):
                offline = isinstance(getattr(exc, 'reason', exc), socket.gaierror)
                raise Error(f'Could not download {url}: {_reason(exc)}'
                            + ('. Is this machine online?' if offline else '')) from exc
            delay = DELAYS[attempt - 1]
            print(f'Download interrupted ({_reason(exc)}); trying again in {delay} s '
                  f'({attempt + 1} of {ATTEMPTS})', flush=True)
            time.sleep(delay)


def fetch(url, timeout=30):
    """A small resource as bytes."""
    import io

    def work():
        out = io.BytesIO()
        with _open(url, timeout) as res:
            _copy(res, out, MAX_PAGE, url)
        return out.getvalue()
    return _retrying(url, work)


def download(url, dst, timeout=90):
    """A file on disk, complete or not there at all."""
    def work():
        with _open(url, timeout) as res, open(dst, 'wb') as out:
            _copy(res, out, MAX_FILE, url)
            out.flush()
            os.fsync(out.fileno())
    try:
        _retrying(url, work)
    except BaseException:
        try:
            os.unlink(dst)
        except OSError:
            pass
        raise
