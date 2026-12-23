"""Host entrypoint for the Streamlit dashboard.

The pages stay the Streamlit app started from ``src/homepage.py``. This module
exposes the WSGI ``app`` the host loads. Ordinary requests are forwarded to the
local Streamlit server. The host answers ``/_stcore/stream`` as a normal HTTP
request, so the page shell carries the stream over same-origin HTTP instead.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import http
import os
import queue
import socket
import sys
import tempfile
import threading
import time
import tomllib
import uuid
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlparse

import httpx

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = Path(__file__).resolve().parent / "homepage.py"
_SRC = Path(__file__).resolve().parent
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
_HOST = "127.0.0.1"
_PORT = 8501
_START_TIMEOUT_S = 90
_HOP_BY_HOP = {
    b"connection",
    b"keep-alive",
    b"proxy-authenticate",
    b"proxy-authorization",
    b"te",
    b"trailers",
    b"transfer-encoding",
    b"upgrade",
    b"host",
    b"content-length",
    b"content-encoding",
}

_lock = threading.Lock()
_thread: threading.Thread | None = None
_start_error: BaseException | None = None
_servers: list = []


def _port_open(port: int = _PORT) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex((_HOST, port)) == 0


def _run_streamlit(secrets_path: Path | None = None, port: int = _PORT) -> None:
    """Run Streamlit in this process so it sees the host's installed packages."""
    global _start_error
    from streamlit.web.bootstrap import (
        _fix_pydeck_mapbox_api_warning,
        _fix_sys_argv,
        _fix_sys_path,
        _fix_tornado_crash,
        load_config_options,
    )
    from streamlit.web.server.server import Server

    home = Path(tempfile.gettempdir()) / "networth-streamlit-home"
    home.mkdir(parents=True, exist_ok=True)
    os.environ["HOME"] = str(home)
    flags: dict = {
        "server_port": port,
        "server_address": _HOST,
        "server_headless": True,
        "browser_gatherUsageStats": False,
        "global_developmentMode": False,
    }
    if secrets_path is not None:
        flags["secrets_files"] = [str(secrets_path)]
    load_config_options(flags)
    script = str(SCRIPT)
    _fix_sys_path(script)
    _fix_tornado_crash()
    _fix_sys_argv(script, [])
    _fix_pydeck_mapbox_api_warning()
    server = Server(script, False)
    _servers.append(server)

    async def _main() -> None:
        await server.start()
        await server.stopped

    try:
        asyncio.run(_main())
    except BaseException as exc:
        _start_error = exc
        raise


def ensure_streamlit() -> None:
    """Start the dashboard if it is not already listening."""
    global _thread, _start_error
    with _lock:
        if _port_open():
            return
        if _thread is not None and _thread.is_alive():
            pass
        else:
            _start_error = None
            secrets_path = materialize_secrets(ROOT, os.environ)
            _thread = threading.Thread(
                target=_run_streamlit,
                args=(secrets_path, _PORT),
                name="streamlit",
                daemon=True,
            )
            _thread.start()
    limit = time.time() + _START_TIMEOUT_S
    while time.time() < limit:
        if _port_open():
            return
        if _start_error is not None:
            raise RuntimeError(
                f"The dashboard failed to start ({type(_start_error).__name__})."
            ) from _start_error
        if _thread is not None and not _thread.is_alive():
            raise RuntimeError("The dashboard stopped before it started listening.")
        time.sleep(0.2)
    raise RuntimeError("The dashboard did not start listening in time.")


def _upstream_url(scope, scheme: str) -> str:
    path = scope.get("path") or "/"
    query = scope.get("query_string") or b""
    url = f"{scheme}://{_HOST}:{_PORT}{path}"
    if query:
        url += "?" + query.decode("latin1")
    return url


def _header_name(key) -> bytes:
    if isinstance(key, str):
        key = key.encode("latin1")
    return key.lower()


def _header_value(value) -> str:
    if isinstance(value, bytes):
        return value.decode("latin1")
    return value


def _strip_before_upstream(name: bytes) -> bool:
    """Drop identity tokens and any client-supplied viewer id."""
    return name in (b"x-cursor-identity", b"x-cursor-identity-v2") or name.startswith(
        b"x-networth-viewer-"
    )


def _identity_headers(scope) -> dict[str, str]:
    found: dict[str, str] = {}
    for key, value in scope.get("headers") or []:
        lower = _header_name(key)
        if lower in (b"x-cursor-identity", b"x-cursor-identity-v2"):
            found[lower.decode("latin1")] = _header_value(value)
    return found


def _viewer_headers_for_scope(scope) -> list[tuple[str, str]]:
    identity = _identity_headers(scope)
    if not identity:
        return []
    try:
        from utils.viewer import upstream_viewer_headers

        return upstream_viewer_headers(identity)
    except Exception:
        return []


def _forward_headers(scope, include_viewer: bool = False) -> list[tuple[str, str]]:
    headers = []
    for key, value in scope.get("headers") or []:
        lower = _header_name(key)
        if lower in _HOP_BY_HOP or lower in (b"origin", b"host"):
            continue
        if lower.startswith(b"sec-websocket"):
            continue
        if _strip_before_upstream(lower):
            continue
        headers.append((_header_value(key), _header_value(value)))
    # The browser Origin is the public site. Streamlit compares it with Host,
    # which on this hop is the loopback server, so send a matching loopback origin.
    # Do not set Host. httpx and websockets already send the loopback host,
    # and a second Host header makes the websocket handshake fail.
    headers.append(("Origin", f"http://{_HOST}:{_PORT}"))
    if include_viewer:
        headers.extend(_viewer_headers_for_scope(scope))
    return headers


def _subprotocols(scope) -> list[str]:
    protocols: list[str] = []
    for key, value in scope.get("headers") or []:
        if key.lower() != b"sec-websocket-protocol":
            continue
        protocols.extend(
            part.strip() for part in value.decode("latin1").split(",") if part.strip()
        )
    return protocols or ["streamlit"]


def _response_header_pairs(response) -> list[tuple[bytes, bytes]]:
    """Keep repeated headers, including every Set-Cookie."""
    pairs = [
        (key, value)
        for key, value in response.headers.raw
        if key.lower() not in _HOP_BY_HOP
    ]
    return pairs


# Host env names for the same secrets.toml fields the app already reads.
# client_id, client_secret, and server_metadata_url are written both in [auth]
# and in [auth.google]. The named Google provider reads [auth.google].
# The hosted dashboard does not start that provider.
_SECRET_ENV = {
    ("supabase", "url"): "SUPABASE_URL",
    ("supabase", "key"): "SUPABASE_KEY",
    ("supabase", "anon_key"): "SUPABASE_ANON_KEY",
    ("supabase", "jwt_secret"): "SUPABASE_JWT_SECRET",
    ("auth", "cookie_secret"): "STREAMLIT_AUTH_COOKIE_SECRET",
    ("auth", "client_id"): "STREAMLIT_AUTH_CLIENT_ID",
    ("auth", "client_secret"): "STREAMLIT_AUTH_CLIENT_SECRET",
    ("auth", "redirect_uri"): "STREAMLIT_AUTH_REDIRECT_URI",
    ("auth", "server_metadata_url"): "STREAMLIT_AUTH_SERVER_METADATA_URL",
}
_GOOGLE_PROVIDER_ENV = (
    ("client_id", "STREAMLIT_AUTH_CLIENT_ID"),
    ("client_secret", "STREAMLIT_AUTH_CLIENT_SECRET"),
    ("server_metadata_url", "STREAMLIT_AUTH_SERVER_METADATA_URL"),
)
# Public callback for this hosted app. Not a credential.
_HOSTED_OAUTH_REDIRECT = "https://networth-dashboard.apps.grok.bot/oauth2callback"


def _toml_string(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


def _is_streamlit_cloud_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return host == "streamlit.app" or host.endswith(".streamlit.app")


def _redirect_uri(env: Mapping[str, str]) -> str | None:
    """Callback Streamlit sends to Google.

    A saved Streamlit Cloud callback would send the user back to
    networth-dashboard.streamlit.app. The hosted app uses its own callback
    instead. Any other saved URI, including localhost, is left unchanged.
    """
    raw = env.get("STREAMLIT_AUTH_REDIRECT_URI") or ""
    if not raw:
        return None
    if _is_streamlit_cloud_host(raw):
        return _HOSTED_OAUTH_REDIRECT
    return raw


def _google_provider_from_env(env: Mapping[str, str]) -> dict[str, str]:
    """Credentials for [auth.google]. Empty unless every required value is set."""
    provider: dict[str, str] = {}
    for key, env_name in _GOOGLE_PROVIDER_ENV:
        value = env.get(env_name)
        if not value:
            return {}
        provider[key] = value
    return provider


def _toml_table(section: str, values: Mapping[str, str]) -> str:
    lines = [f"[{section}]"]
    for key, value in values.items():
        lines.append(f"{key} = {_toml_string(value)}")
    return "\n".join(lines)


def _mapping_get(mapping: Mapping, key: str) -> Mapping | None:
    value = mapping.get(key)
    return value if isinstance(value, Mapping) else None


def _replace_streamlit_cloud_redirect(path: Path) -> None:
    """Point an existing secrets file at the hosted callback."""
    try:
        existing = path.read_text(encoding="utf-8")
        parsed = tomllib.loads(existing)
    except (OSError, tomllib.TOMLDecodeError):
        return
    auth = parsed.get("auth")
    if not isinstance(auth, Mapping):
        return
    current = auth.get("redirect_uri")
    if not isinstance(current, str) or not _is_streamlit_cloud_host(current):
        return
    updated: list[str] = []
    replaced = False
    for line in existing.splitlines():
        stripped = line.strip()
        if not replaced and stripped.startswith("redirect_uri") and "=" in stripped:
            updated.append(f"redirect_uri = {_toml_string(_HOSTED_OAUTH_REDIRECT)}")
            replaced = True
            continue
        updated.append(line)
    if not replaced:
        return
    text = "\n".join(updated)
    if existing.endswith("\n"):
        text += "\n"
    path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _append_google_provider(path: Path, provider: Mapping[str, str]) -> None:
    """Add [auth.google] to an existing secrets file that only has flat [auth]."""
    try:
        existing = path.read_text(encoding="utf-8")
        parsed = tomllib.loads(existing)
    except (OSError, tomllib.TOMLDecodeError):
        return
    auth = _mapping_get(parsed, "auth")
    google = _mapping_get(auth, "google") if auth is not None else None
    # A second [auth.google] table is invalid TOML, so leave a partial one alone.
    if google is not None:
        return
    prefix = "" if existing.endswith("\n") or existing == "" else "\n"
    addition = prefix + "\n" + _toml_table("auth.google", provider) + "\n"
    path.write_text(existing + addition, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _stable_cookie_secret(env: Mapping[str, str]) -> str | None:
    """Same cookie secret on every instance that shares the Google or Supabase secret."""
    explicit = env.get("STREAMLIT_AUTH_COOKIE_SECRET")
    if explicit:
        return explicit
    material = env.get("STREAMLIT_AUTH_CLIENT_SECRET") or env.get("SUPABASE_JWT_SECRET")
    if not material:
        return None
    return hmac.new(
        material.encode(),
        b"networth-streamlit-cookie-v1",
        hashlib.sha256,
    ).hexdigest()


def _secrets_write_path(root: Path, fallback_dir: Path | None = None) -> Path | None:
    """Where to put secrets.toml. None when the project file is already present."""
    project = root / ".streamlit" / "secrets.toml"
    if project.is_file():
        return None
    project_dir = root / ".streamlit"
    try:
        project_dir.mkdir(parents=True, exist_ok=True)
        probe = project_dir / ".write-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return project
    except OSError:
        dest_dir = (fallback_dir or Path(tempfile.gettempdir())) / "networth-streamlit"
        dest_dir.mkdir(parents=True, exist_ok=True)
        return dest_dir / "secrets.toml"


def materialize_secrets(
    root: Path,
    env: Mapping[str, str],
    *,
    fallback_dir: Path | None = None,
) -> Path | None:
    """Write secrets.toml from host env when the project file is absent.

    If that file is already present, add a missing ``[auth.google]`` table from
    the host env and replace a Streamlit Cloud redirect with the hosted
    callback. Other values are left unchanged. Returns the file
    Streamlit should load, or None to keep Streamlit's default search. The
    project directory is used when it is writable; otherwise a temp directory
    is used. Values are not logged.
    """
    provider = _google_provider_from_env(env)
    path = _secrets_write_path(root, fallback_dir)
    if path is None:
        # A previous process may have written flat [auth] only. The named Google
        # provider still needs [auth.google]. A Streamlit Cloud redirect is
        # replaced; every other value stays as it was.
        project = root / ".streamlit" / "secrets.toml"
        if project.is_file():
            try:
                _replace_streamlit_cloud_redirect(project)
                if provider:
                    _append_google_provider(project, provider)
            except OSError:
                pass
        return None
    sections: dict[str, dict[str, str]] = {}
    for (section, key), env_name in _SECRET_ENV.items():
        value = env.get(env_name)
        if not value:
            continue
        sections.setdefault(section, {})[key] = value
    auth = sections.get("auth")
    redirect = _redirect_uri(env)
    if redirect:
        auth = sections.setdefault("auth", {})
        auth["redirect_uri"] = redirect
    if auth is not None and "cookie_secret" not in auth:
        cookie_secret = _stable_cookie_secret(env)
        if cookie_secret:
            auth["cookie_secret"] = cookie_secret
    if provider:
        sections["auth.google"] = provider
    if not sections:
        return None
    lines = [_toml_table(section, values) for section, values in sections.items()]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def _scope_from_environ(environ) -> dict:
    headers = []
    for key, value in environ.items():
        if not key.startswith("HTTP_"):
            continue
        name = key[len("HTTP_") :].replace("_", "-").lower().encode("latin1")
        headers.append((name, str(value).encode("latin1")))
    if environ.get("CONTENT_TYPE"):
        headers.append((b"content-type", str(environ["CONTENT_TYPE"]).encode("latin1")))
    return {
        "method": environ.get("REQUEST_METHOD", "GET"),
        "path": environ.get("PATH_INFO") or "/",
        "query_string": str(environ.get("QUERY_STRING") or "").encode("latin1"),
        "headers": headers,
    }


def _environ_is_websocket(environ) -> bool:
    upgrade = str(environ.get("HTTP_UPGRADE", "")).lower()
    connection = str(environ.get("HTTP_CONNECTION", "")).lower()
    return "websocket" in upgrade and "upgrade" in connection


def _connection_socket(environ):
    return environ.get("werkzeug.socket") or environ.get("gunicorn.socket")


def _pump(src, dst) -> None:
    try:
        while True:
            chunk = src.recv(65536)
            if not chunk:
                break
            dst.sendall(chunk)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _bridge_websocket(environ, client) -> bool:
    """Speak Streamlit's handshake on the host socket. True when 101 was sent."""
    ensure_streamlit()
    scope = _scope_from_environ(environ)
    path = scope["path"]
    query = scope["query_string"].decode("latin1")
    target = path + (("?" + query) if query else "")
    lines = [
        f"GET {target} HTTP/1.1",
        f"Host: {_HOST}:{_PORT}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Origin: http://{_HOST}:{_PORT}",
    ]
    for key, value in scope["headers"]:
        if key in (b"host", b"origin", b"upgrade", b"connection"):
            continue
        if key.startswith(b"sec-websocket") or key in (b"cookie",):
            lines.append(f"{key.decode('latin1')}: {value.decode('latin1')}")
    for key, value in _viewer_headers_for_scope(scope):
        lines.append(f"{key}: {value}")
    upstream = socket.create_connection((_HOST, _PORT), timeout=30)
    try:
        upstream.settimeout(30)
        upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin1"))
        buffered = b""
        while b"\r\n\r\n" not in buffered:
            chunk = upstream.recv(4096)
            if not chunk:
                return False
            buffered += chunk
            if len(buffered) > 65536:
                return False
        head, _, rest = buffered.partition(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0]
        if not status.startswith((b"HTTP/1.1 101", b"HTTP/1.0 101")):
            return False
        upstream.settimeout(None)
        try:
            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        client.sendall(head + b"\r\n\r\n" + rest)
        left = threading.Thread(target=_pump, args=(client, upstream), daemon=True)
        right = threading.Thread(target=_pump, args=(upstream, client), daemon=True)
        left.start()
        right.start()
        left.join()
        right.join()
        return True
    finally:
        try:
            upstream.close()
        except OSError:
            pass


_BRIDGE_PREFIX = "/_stcore/http-bridge/"
_BRIDGE_IDLE_S = 120
_BRIDGE_LIMIT = 40
_BRIDGE_BATCH_BYTES = 1_000_000
_bridges: dict[str, "_UpstreamBridge"] = {}
_bridges_lock = threading.Lock()
# The browser stream is an in-memory bridge on one Python instance. Pin all
# same-origin fetch/XHR calls to one instance with Vercel's affinity header so
# health checks and bridge polls do not land on another instance that has no
# bridge id (a 404 there forced Streamlit to reconnect and reload the page).
# Bridge requests also retry a few times in case the pinned instance is gone.
_POLYFILL = b"""<script>(function(){
var AFFINITY_KEY="__networth_affinity_id";
function makeAffinity(){
try{var v=sessionStorage.getItem(AFFINITY_KEY);if(!v){v="st_"+Math.random().toString(36).slice(2)+Date.now().toString(36);sessionStorage.setItem(AFFINITY_KEY,v);}return v;}catch(e){return "st_"+Math.random().toString(36).slice(2)+Date.now().toString(36);}
}
var AFFINITY=makeAffinity(),AFFINITY_HEADER="x-vercel-affinity-id";
function isSameOrigin(url){
try{return new URL(url,location.href).origin===location.origin;}catch(e){return false;}
}
var NativeFetch=window.fetch?window.fetch.bind(window):null;
function withAffinity(input,init){
var url=typeof input==="string"?input:(input&&input.url)||String(input);
if(!isSameOrigin(url))return [input,init];
if(input instanceof Request){
try{var h0=new Headers((init&&init.headers)||input.headers);if(!h0.has(AFFINITY_HEADER))h0.set(AFFINITY_HEADER,AFFINITY);
var r0=new Request(input,Object.assign({},init||{},{headers:h0}));return [r0,undefined];}catch(e){return [input,init];}
}
var h1=new Headers((init&&init.headers)||undefined);
if(!h1.has(AFFINITY_HEADER))h1.set(AFFINITY_HEADER,AFFINITY);
var o1=Object.assign({},init||{});o1.headers=h1;return [input,o1];
}
if(NativeFetch){
window.fetch=function(input,init){
var args=[input,init];try{args=withAffinity(input,init);}catch(e){}
return NativeFetch(args[0],args[1]);
};
try{
var xhrOpen=XMLHttpRequest.prototype.open,xhrSend=XMLHttpRequest.prototype.send;
XMLHttpRequest.prototype.open=function(method,url){this.__stAffinityUrl=url;return xhrOpen.apply(this,arguments);};
XMLHttpRequest.prototype.send=function(){
try{if(this.__stAffinityUrl&&isSameOrigin(this.__stAffinityUrl))this.setRequestHeader(AFFINITY_HEADER,AFFINITY);}catch(e){}
return xhrSend.apply(this,arguments);
};
}catch(e){}
}
function delay(ms){return new Promise(function(resolve){setTimeout(resolve,ms);});}
function shouldRetry(status){return status===404||status===429||status>=500;}
function retryFetch(url,opts,tries){
var attempt=0;
function run(){
return fetch(url,opts).then(function(r){
if(shouldRetry(r.status)&&attempt+1<tries){attempt+=1;return delay(Math.min(100*attempt,800)).then(run);}
return r;
},function(err){
if(attempt+1<tries){attempt+=1;return delay(Math.min(100*attempt,800)).then(run);}
throw err;
});
}
return run();
}
var Native=window.WebSocket;
function S(url,protocols){
if(String(url).indexOf("_stcore/stream")<0){return new Native(url,protocols);}
var self=this,listeners={open:[],message:[],close:[],error:[]};
self.readyState=0;self.binaryType="blob";self.protocol="streamlit";self.url=String(url);
self.bufferedAmount=0;self.extensions="";self.onopen=self.onmessage=self.onclose=self.onerror=null;
function emit(type,ev){var h=self["on"+type];if(typeof h==="function")h.call(self,ev);(listeners[type]||[]).forEach(function(fn){fn.call(self,ev);});}
self.addEventListener=function(t,fn){(listeners[t]=listeners[t]||[]).push(fn);};
self.removeEventListener=function(t,fn){listeners[t]=(listeners[t]||[]).filter(function(f){return f!==fn;});};
var id=null,closed=false,sendChain=Promise.resolve();
function release(){if(id)fetch("/_stcore/http-bridge/close",{method:"POST",headers:{"X-Bridge-Id":id}});}
function fail(){if(closed)return;closed=true;self.readyState=3;release();emit("error",{type:"error"});emit("close",{type:"close",code:1006,reason:"",wasClean:false});}
function pump(){
if(closed||!id)return;
retryFetch("/_stcore/http-bridge/recv",{method:"POST",headers:{"X-Bridge-Id":id}},10)
.then(function(r){if(closed)return;if(!r.ok)throw new Error("recv");return r.arrayBuffer().then(function(buf){
if(closed)return;
var view=new DataView(buf),o=0;
while(!closed&&o+5<=buf.byteLength){var kind=view.getUint8(o),n=view.getUint32(o+1);o+=5;var slice=buf.slice(o,o+n);o+=n;
var data=kind===1?new TextDecoder().decode(slice):(self.binaryType==="arraybuffer"?slice:new Blob([slice]));
emit("message",{data:data,type:"message"});}
if(closed)return;
if(r.headers.get("x-bridge-closed")==="1"){closed=true;self.readyState=3;emit("close",{type:"close",code:1000,reason:"",wasClean:true});return;}
pump();});})
.catch(function(){fail();});
}
var proto=Array.isArray(protocols)?protocols.join(","):(protocols||"streamlit");
retryFetch("/_stcore/http-bridge/open",{method:"POST",headers:{"content-type":"text/plain"},body:proto},10)
.then(function(r){if(!r.ok)throw new Error("open");return r.text();})
.then(function(text){
id=text.trim();
if(closed){fetch("/_stcore/http-bridge/close",{method:"POST",headers:{"X-Bridge-Id":id}});return;}
self.readyState=1;emit("open",{type:"open"});pump();
})
.catch(function(){fail();});
self.send=function(data){
if(self.readyState!==1||!id||closed)return;
var body=data,flag="0";
if(typeof data==="string"){body=new TextEncoder().encode(data);flag="1";}
else if(data instanceof ArrayBuffer){body=new Uint8Array(data);}
else if(ArrayBuffer.isView(data)){body=new Uint8Array(data.buffer,data.byteOffset,data.byteLength);}
sendChain=sendChain.then(function(){
if(closed)return;
return retryFetch("/_stcore/http-bridge/send",{method:"POST",headers:{"X-Bridge-Id":id,"X-Bridge-Text":flag},body:body},10).then(function(r){if(!r.ok)throw new Error("send");});
}).catch(function(){fail();});
};
self.close=function(){if(closed)return;closed=true;self.readyState=3;release();emit("close",{type:"close",code:1000,reason:"",wasClean:true});};
}
S.CONNECTING=0;S.OPEN=1;S.CLOSING=2;S.CLOSED=3;
window.WebSocket=S;
})();</script>"""


def _frame_messages(messages: list) -> bytes:
    out = bytearray()
    for message in messages:
        if isinstance(message, str):
            raw = message.encode("utf-8")
            kind = 1
        else:
            raw = bytes(message)
            kind = 0
        out.append(kind)
        out += len(raw).to_bytes(4, "big")
        out += raw
    return bytes(out)


def _upstream_headers(
    cookie: str, viewer_headers: list[tuple[str, str]] | None = None
) -> dict[str, str]:
    headers = {"Origin": f"http://{_HOST}:{_PORT}"}
    if cookie:
        headers["Cookie"] = cookie
    for key, value in viewer_headers or []:
        if "\r" in key or "\n" in key or "\r" in value or "\n" in value:
            continue
        headers[key] = value
    return headers


def _message_size(message) -> int:
    if isinstance(message, str):
        return 5 + len(message.encode("utf-8"))
    return 5 + len(message)


class _UpstreamBridge:
    """One local Streamlit websocket, fed by ordinary HTTP requests."""

    def __init__(
        self,
        protocols: list[str],
        cookie: str = "",
        viewer_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        from websockets.sync.client import connect

        self.ws = connect(
            f"ws://{_HOST}:{_PORT}/_stcore/stream",
            subprotocols=protocols or ["streamlit"],
            additional_headers=_upstream_headers(cookie, viewer_headers),
            open_timeout=10,
            max_size=None,
        )
        self.queue: queue.Queue = queue.Queue()
        self._pending = None
        self._pending_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self.last_used = time.monotonic()
        threading.Thread(target=self._read, name="stream-bridge", daemon=True).start()

    def _read(self) -> None:
        try:
            while True:
                self.queue.put(self.ws.recv())
        except Exception:
            self.queue.put(None)

    def send(self, payload: bytes, text: bool) -> None:
        self.last_used = time.monotonic()
        with self._send_lock:
            if text:
                self.ws.send(payload.decode("utf-8"))
            else:
                self.ws.send(payload)

    def recv_batch(self, timeout: float) -> tuple[list, bool]:
        """Return queued messages and whether the upstream socket has closed."""
        self.last_used = time.monotonic()
        with self._pending_lock:
            if self._pending is None:
                try:
                    first = self.queue.get(timeout=timeout)
                except queue.Empty:
                    return [], False
            else:
                first = self._pending
                self._pending = None
        if first is None:
            return [], True
        messages = [first]
        size = _message_size(first)
        closed = False
        while size < _BRIDGE_BATCH_BYTES:
            try:
                nxt = self.queue.get_nowait()
            except queue.Empty:
                break
            if nxt is None:
                closed = True
                break
            extra = _message_size(nxt)
            if size + extra > _BRIDGE_BATCH_BYTES:
                with self._pending_lock:
                    self._pending = nxt
                break
            messages.append(nxt)
            size += extra
        return messages, closed

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


def _bridge_protocols(body: bytes) -> list[str]:
    text = body.decode("utf-8", "replace")
    protocols = [part.strip() for part in text.split(",") if part.strip()]
    return protocols or ["streamlit"]


def _remember_bridge(bridge: _UpstreamBridge) -> str:
    bridge_id = uuid.uuid4().hex
    stale: list[_UpstreamBridge] = []
    now = time.monotonic()
    with _bridges_lock:
        for key, item in list(_bridges.items()):
            if now - item.last_used > _BRIDGE_IDLE_S:
                stale.append(_bridges.pop(key))
        while len(_bridges) >= _BRIDGE_LIMIT:
            oldest_id = min(_bridges, key=lambda key: _bridges[key].last_used)
            stale.append(_bridges.pop(oldest_id))
        _bridges[bridge_id] = bridge
    for item in stale:
        item.close()
    return bridge_id


def _take_bridge(bridge_id: str) -> _UpstreamBridge | None:
    with _bridges_lock:
        return _bridges.get(bridge_id)


def _drop_bridge(bridge_id: str) -> None:
    with _bridges_lock:
        bridge = _bridges.pop(bridge_id, None)
    if bridge is not None:
        bridge.close()


def _plain(start_response, status: str, body: bytes, extra: list | None = None):
    extra = extra or []
    headers = [
        ("cache-control", "no-store"),
        ("content-length", str(len(body))),
    ]
    if not any(name.lower() == "content-type" for name, _ in extra):
        headers.insert(0, ("content-type", "text/plain; charset=utf-8"))
    headers.extend(extra)
    start_response(status, headers)
    return [body]


def _same_site_request(environ) -> bool:
    """Allow the app's own pages to open a bridge. Refuse another site."""
    site = str(environ.get("HTTP_SEC_FETCH_SITE", "")).strip().lower()
    if site in {"same-origin", "none"}:
        return True
    if site:
        return False
    origin = str(environ.get("HTTP_ORIGIN", "")).strip()
    host = str(environ.get("HTTP_HOST", "")).strip()
    if not origin or origin == "null" or not host:
        return False
    return origin.endswith("://" + host)


def _bridge_http(environ, start_response):
    if str(environ.get("REQUEST_METHOD", "")).upper() != "POST":
        return _plain(start_response, "405 Method Not Allowed", b"")
    if not _same_site_request(environ):
        return _plain(start_response, "403 Forbidden", b"")
    ensure_streamlit()
    path = environ.get("PATH_INFO") or ""
    action = path[len(_BRIDGE_PREFIX) :].strip("/")
    length_raw = environ.get("CONTENT_LENGTH") or "0"
    try:
        length = int(length_raw)
    except ValueError:
        length = 0
    body = environ["wsgi.input"].read(length) if length else b""
    if action == "open":
        try:
            bridge = _UpstreamBridge(
                _bridge_protocols(body),
                str(environ.get("HTTP_COOKIE", "")),
                _viewer_headers_for_scope(_scope_from_environ(environ)),
            )
        except Exception:
            return _plain(start_response, "502 Bad Gateway", b"")
        return _plain(start_response, "200 OK", _remember_bridge(bridge).encode())
    bridge_id = ""
    for key, value in environ.items():
        if key == "HTTP_X_BRIDGE_ID":
            bridge_id = str(value)
            break
    bridge = _take_bridge(bridge_id)
    if bridge is None:
        return _plain(start_response, "404 Not Found", b"")
    if action == "close":
        _drop_bridge(bridge_id)
        return _plain(start_response, "204 No Content", b"")
    if action == "send":
        text = str(environ.get("HTTP_X_BRIDGE_TEXT", "")) == "1"
        try:
            bridge.send(body, text)
        except Exception:
            _drop_bridge(bridge_id)
            return _plain(start_response, "502 Bad Gateway", b"")
        return _plain(start_response, "204 No Content", b"")
    if action == "recv":
        batch, closed = bridge.recv_batch(20)
        extra = [("content-type", "application/octet-stream")]
        if closed:
            _drop_bridge(bridge_id)
            extra.append(("x-bridge-closed", "1"))
        return _plain(start_response, "200 OK", _frame_messages(batch), extra)
    return _plain(start_response, "404 Not Found", b"")


def _inject_stream_polyfill(payload: bytes, content_type: str) -> bytes:
    if "text/html" not in content_type.lower():
        return payload
    if b"/_stcore/http-bridge/open" in payload:
        return payload
    marker = b"<head>"
    index = payload.lower().find(marker)
    if index < 0:
        return payload
    at = index + len(marker)
    return payload[:at] + _POLYFILL + payload[at:]


def _session_document(path: str) -> bool:
    return not (
        path.startswith("/_stcore")
        or path.startswith("/static")
        or path.startswith("/component")
    )


def _http(environ, start_response):
    ensure_streamlit()
    scope = _scope_from_environ(environ)
    length_raw = environ.get("CONTENT_LENGTH") or "0"
    try:
        length = int(length_raw)
    except ValueError:
        length = 0
    body = environ["wsgi.input"].read(length) if length else b""
    with httpx.Client(timeout=60) as client:
        response = client.request(
            scope["method"],
            _upstream_url(scope, "http"),
            content=body,
            headers=_forward_headers(
                scope, include_viewer=_session_document(scope["path"])
            ),
        )
    content_type = response.headers.get("content-type", "")
    payload = _inject_stream_polyfill(response.content, content_type)
    try:
        phrase = http.HTTPStatus(response.status_code).phrase
    except ValueError:
        phrase = "OK" if response.status_code == 200 else "Error"
    headers = [
        (key.decode("latin1"), value.decode("latin1"))
        for key, value in _response_header_pairs(response)
    ]
    if _session_document(scope["path"]):
        headers = [
            (key, value) for key, value in headers if key.lower() != "cache-control"
        ]
        headers.append(("cache-control", "private, no-store"))
    headers.append(("content-length", str(len(payload))))
    start_response(f"{response.status_code} {phrase}", headers)
    return [payload]


def app(environ, start_response):
    """WSGI entrypoint. The host tunnels a websocket once 101 is written."""
    path = environ.get("PATH_INFO") or "/"
    if path.startswith(_BRIDGE_PREFIX):
        return _bridge_http(environ, start_response)
    if _environ_is_websocket(environ):
        client = _connection_socket(environ)
        if client is not None and _bridge_websocket(environ, client):
            return []
        start_response(
            "400 Bad Request",
            [("content-type", "text/plain; charset=utf-8"), ("content-length", "0")],
        )
        return [b""]
    return _http(environ, start_response)
