"""Loopback-only filtering HTTP(S) proxy for the LightClaw browser (added 2026-12-05).

Chrome is launched with --proxy-server pointing here (and <-loopback> so even localhost goes through it), so EVERY
connection the page makes (top document, redirects, iframes, subresources, XHR/fetch, WebSockets) is checked:
  - destination port must be 80 or 443,
  - the hostname is resolved HERE and every address must be globally routable (webfetch.ip_ok: no loopback / RFC1918 /
    Tailscale CGNAT 100.64/10 / link-local / metadata / multicast),
  - we connect to the validated IP ourselves, so DNS rebinding cannot swap in a private address afterwards.
Listens on 127.0.0.1 with an ephemeral port and a random per-launch Proxy-Authorization, so other local processes cannot
use it. Nothing is logged except blocked host names (no URLs with query strings, no headers)."""
import asyncio
import base64
import secrets
import socket
import time

import webfetch as WF

ALLOWED_PORTS = (80, 443)
_DNS_TTL = 120


class GuardProxy:
    def __init__(self, getaddr=socket.getaddrinfo, ports=ALLOWED_PORTS, ip_ok=None):
        self.getaddr, self.ports = getaddr, tuple(ports)
        self.ip_ok = ip_ok or WF.ip_ok  # tests may pass a narrower/wider predicate; production uses webfetch.ip_ok
        self.user, self.pw = 'lc', secrets.token_urlsafe(18)
        self.server, self.port = None, None
        self.blocked = []  # recent blocked (host, reason)
        self._dns = {}
        self.conns = 0

    @property
    def url(self):
        return f'http://127.0.0.1:{self.port}'

    async def start(self):
        if self.server:
            return self
        self.server = await asyncio.start_server(self._handle, '127.0.0.1', 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def stop(self):
        if self.server:
            self.server.close()
            try:
                await asyncio.wait_for(self.server.wait_closed(), 3)
            except Exception:
                pass
            self.server = None

    def _note(self, host, why):
        self.blocked.append((str(host)[:120], why, time.time()))
        del self.blocked[:-30]

    async def resolve(self, host, port):
        """-> validated IP or raises WF.FetchError."""
        key = (host.lower(), port)
        hit = self._dns.get(key)
        if hit and time.time() - hit[1] < _DNS_TTL:
            if isinstance(hit[0], Exception):
                raise hit[0]
            return hit[0]
        try:
            ip = await asyncio.to_thread(self._resolve, host, port)
            self._dns[key] = (ip, time.time())
            return ip
        except WF.FetchError as e:
            self._dns[key] = (e, time.time())
            raise

    def _resolve(self, host, port):
        import ipaddress
        try:
            ipaddress.ip_address(host.strip('[]'))
            ips = [host.strip('[]')]
        except ValueError:
            try:
                ips = [i[4][0] for i in self.getaddr(host, port, type=socket.SOCK_STREAM)]
            except OSError as e:
                raise WF.FetchError(f'cannot resolve {host}: {e}')
        if not ips:
            raise WF.FetchError(f'no address for {host}')
        if any(not self.ip_ok(i) for i in ips):
            raise WF.FetchError('blocked: host resolves to a non-public address')
        return ips[0]

    def _auth_ok(self, headers):
        want = 'Basic ' + base64.b64encode(f'{self.user}:{self.pw}'.encode()).decode()
        for h in headers:
            k, _, v = h.partition(':')
            if k.strip().lower() == 'proxy-authorization':
                return secrets.compare_digest(v.strip(), want)
        return False

    async def _handle(self, reader, writer):
        self.conns += 1
        up_w = None
        try:
            head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 30)
            lines = head.decode('latin-1').split('\r\n')
            method, target, _ver = (lines[0].split(' ') + ['', '', ''])[:3]
            headers = [l for l in lines[1:] if l]
            if not self._auth_ok(headers):
                writer.write(b'HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm="lc"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                await writer.drain()
                return
            if method.upper() == 'CONNECT':
                host, _, port = target.rpartition(':')
                host, port = host.strip('[]'), int(port or 443)
                rest = b''
            else:
                import urllib.parse
                u = urllib.parse.urlsplit(target)
                if u.scheme != 'http' or not u.hostname:
                    raise WF.FetchError('only http(s) through the proxy')
                host, port = u.hostname, u.port or 80
                path = (u.path or '/') + (('?' + u.query) if u.query else '')
                keep = [h for h in headers if h.split(':', 1)[0].strip().lower() not in ('proxy-authorization', 'proxy-connection', 'connection', 'keep-alive')]
                rest = (f'{method} {path} HTTP/1.1\r\n' + '\r\n'.join(keep + ['Connection: close']) + '\r\n\r\n').encode('latin-1')
            if port not in self.ports:
                raise WF.FetchError(f'port {port} not allowed')
            ip = await self.resolve(host, port)
            up_r, up_w = await asyncio.wait_for(asyncio.open_connection(ip, port), 15)
            if method.upper() == 'CONNECT':
                writer.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                await writer.drain()
            else:
                up_w.write(rest)
                await up_w.drain()
            await asyncio.gather(self._pipe(reader, up_w), self._pipe(up_r, writer))
        except WF.FetchError as e:
            try:
                self._note(locals().get('host', '?'), str(e)[:80])
                writer.write(b'HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\nConnection: close\r\nContent-Length: 27\r\n\r\nblocked by LightClaw guard\n')
                await writer.drain()
            except Exception:
                pass
        except Exception:
            pass
        finally:
            for w in (writer, up_w):
                if w is not None:
                    try:
                        w.close()
                    except Exception:
                        pass

    @staticmethod
    async def _pipe(r, w):
        try:
            while True:
                b = await r.read(65536)
                if not b:
                    break
                w.write(b)
                await w.drain()
        except Exception:
            pass
        finally:
            try:
                w.close()
            except Exception:
                pass
