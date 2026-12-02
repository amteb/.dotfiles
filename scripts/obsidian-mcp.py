#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.9,<2", "pyyaml"]
# ///
"""MCP server over an Obsidian vault (Streamable HTTP, OAuth 2.1).

Read tools (whole vault): list_notes, read_note, search_notes, read_frontmatter, read_backlinks.
Write tools (only inside OBSIDIAN_MCP_WRITE_DIR, comma separated, default
20-efforts/worldbuilding,10-journal/daily):
create_note, update_note. No deletes, no renames. Writes are atomic (hidden temp
file + rename, invisible to iCloud and git), and the previous version of an
updated note is copied to ~/.local/state/obsidian-mcp/backups/.

  obsidian-mcp.py serve       run the server (default)
  obsidian-mcp.py install     write and load the launchd agent
  obsidian-mcp.py uninstall

Auth: the server is its own OAuth authorization server (dynamic client
registration + PKCE), which is what Claude custom connectors speak. The
authorize step shows a password page; the password lives in
~/.config/obsidian-mcp/login (created on first run, mode 600). Clients may
only register claude.ai / claude.com / localhost redirect URIs.
Binds 127.0.0.1; expose it through a tunnel that sets the Host header.

Env: OBSIDIAN_MCP_VAULT, OBSIDIAN_MCP_PORT (8765), OBSIDIAN_MCP_WRITE_DIR,
     OBSIDIAN_MCP_ISSUER (public https base URL, e.g. https://vault.example.com),
     OBSIDIAN_MCP_HOSTS (extra allowed Host headers, comma separated).
"""
import asyncio
import hmac
import html
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import yaml

HOME = Path.home()
PORT = int(os.environ.get("OBSIDIAN_MCP_PORT", 8765))
ISSUER = os.environ.get("OBSIDIAN_MCP_ISSUER", f"http://localhost:{PORT}").rstrip("/")
LABEL = "local.obsidian-mcp"
CONF = HOME / ".config/obsidian-mcp"
LOGIN_FILE = CONF / "login"
STORE_FILE = CONF / "oauth.json"
SCOPES = ["vault:read", "vault:write"]
REDIRECT_HOSTS = {"claude.ai", "claude.com", "localhost", "127.0.0.1"}
STATE = Path(os.environ.get("XDG_STATE_HOME", HOME / ".local/state")) / "obsidian-mcp"
MAX_READ = 200_000
MAX_WRITE = 200_000
WRITE_DIRS = [d.strip().strip("/") for d in os.environ.get(
    "OBSIDIAN_MCP_WRITE_DIR", "20-efforts/worldbuilding,10-journal/daily").split(",") if d.strip()]
WRITE_DIR = ", ".join(WRITE_DIRS)
BACKUPS = STATE / "backups"
WRITE_LOCK = threading.Lock()
# names the vault's .gitignore skips (would never reach the git backup), plus iCloud conflict copies
UNBACKED_NAME = re.compile(r" \d\.md$|\.tmp$|\.temp$|~$")
SECRET_NAME = re.compile(r"credentials|secret|keys\.md$|^\.env", re.I)  # mirrors the vault's .gitignore


def vault_path():
    if os.environ.get("OBSIDIAN_MCP_VAULT"):
        return Path(os.environ["OBSIDIAN_MCP_VAULT"]).resolve()
    cfg = HOME / "Library/Application Support/obsidian/obsidian.json"
    vaults = sorted(json.loads(cfg.read_text())["vaults"].values(), key=lambda v: not v.get("open"))
    return Path(vaults[0]["path"]).resolve()


VAULT = vault_path()


def visible(rel: Path) -> bool:
    """Markdown notes only; no hidden folders, no secret-looking names."""
    return (rel.suffix == ".md"
            and not any(p.startswith(".") for p in rel.parts)
            and not any(SECRET_NAME.search(p) for p in rel.parts))


def resolve(path: str) -> Path:
    p = (VAULT / path).resolve()
    if not p.is_relative_to(VAULT) or not visible(p.relative_to(VAULT)) or not p.is_file():
        raise ValueError(f"no such note: {path}")
    return p


def writable_path(path: str) -> Path:
    roots = [(VAULT / d).resolve() for d in WRITE_DIRS]
    p = (VAULT / path).resolve()
    rel = p.relative_to(VAULT) if p.is_relative_to(VAULT) else None
    if (rel is None or not any(p.is_relative_to(r) and p != r for r in roots) or not visible(rel)
            or UNBACKED_NAME.search(p.name) or len(p.name) > 120
            or any(ord(c) < 32 or c in '\\:*?"<>|' for c in str(rel))):
        raise ValueError(f"writes are limited to .md notes under {WRITE_DIR} (got: {path})")
    return p


def atomic_write(p: Path, text: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.tmp")  # dotfile: ignored by iCloud, Obsidian and git
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


def backup(p: Path):
    BACKUPS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    (BACKUPS / f"{stamp}-{p.name}").write_bytes(p.read_bytes())


def notes():
    for p in sorted(VAULT.rglob("*.md")):
        rel = p.relative_to(VAULT)
        if visible(rel) and p.is_file():
            yield rel


def frontmatter_of(text: str) -> dict:
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    if not m:
        return {}
    data = yaml.safe_load(m.group(1))
    return json.loads(json.dumps(data, default=str)) if isinstance(data, dict) else {}


class VaultOAuth:
    """Single-user OAuth authorization server; state persisted to STORE_FILE."""

    def __init__(self):
        from mcp.shared.auth import OAuthClientInformationFull
        self.client_cls = OAuthClientInformationFull
        self.codes, self.pending = {}, {}
        self.fails, self.locked_until = 0, 0.0
        raw = json.loads(STORE_FILE.read_text()) if STORE_FILE.exists() else {}
        self.clients = {k: self.client_cls.model_validate(v) for k, v in raw.get("clients", {}).items()}
        self.access, self.refresh = raw.get("access", {}), raw.get("refresh", {})

    def save(self):
        now = time.time()
        self.access = {k: v for k, v in self.access.items() if v["expires_at"] > now}
        self.refresh = {k: v for k, v in self.refresh.items() if v["expires_at"] > now}
        CONF.mkdir(parents=True, exist_ok=True)
        tmp = STORE_FILE.with_suffix(".tmp")
        tmp.touch(mode=0o600)
        tmp.write_text(json.dumps({
            "clients": {k: v.model_dump(mode="json") for k, v in self.clients.items()},
            "access": self.access, "refresh": self.refresh}))
        tmp.replace(STORE_FILE)

    async def get_client(self, client_id):
        return self.clients.get(client_id)

    async def register_client(self, client_info):
        from urllib.parse import urlparse
        from mcp.server.auth.provider import RegistrationError
        for uri in client_info.redirect_uris or []:
            if urlparse(str(uri)).hostname not in REDIRECT_HOSTS:
                raise RegistrationError("invalid_redirect_uri", "redirect host not allowed")
        self.clients[client_info.client_id] = client_info
        self.save()

    async def authorize(self, client, params):
        req = secrets.token_urlsafe(24)
        self.pending[req] = {"client": client, "params": params, "exp": time.time() + 600}
        return f"{ISSUER}/login?req={req}"

    async def load_authorization_code(self, client, authorization_code):
        c = self.codes.get(authorization_code)
        return c if c and c.client_id == client.client_id and c.expires_at > time.time() else None

    def issue(self, client_id, scopes, resource):
        from mcp.shared.auth import OAuthToken
        now = time.time()
        a, r = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.access[a] = {"client_id": client_id, "scopes": scopes, "resource": resource,
                          "expires_at": int(now + 3600)}
        self.refresh[r] = {"client_id": client_id, "scopes": scopes, "resource": resource,
                           "expires_at": int(now + 30 * 86400)}
        self.save()
        return OAuthToken(access_token=a, token_type="Bearer", expires_in=3600,
                          scope=" ".join(scopes), refresh_token=r)

    async def exchange_authorization_code(self, client, authorization_code):
        self.codes.pop(authorization_code.code, None)
        return self.issue(client.client_id, authorization_code.scopes, authorization_code.resource)

    async def load_refresh_token(self, client, refresh_token):
        from mcp.server.auth.provider import RefreshToken
        d = self.refresh.get(refresh_token)
        if not d or d["client_id"] != client.client_id or d["expires_at"] < time.time():
            return None
        return RefreshToken(token=refresh_token, **d)

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        self.refresh.pop(refresh_token.token, None)
        return self.issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token):
        from mcp.server.auth.provider import AccessToken
        d = self.access.get(token)
        if not d or d["expires_at"] < time.time():
            return None
        return AccessToken(token=token, **d)

    async def revoke_token(self, token):
        self.access.pop(token.token, None)
        self.refresh.pop(token.token, None)
        self.save()

    # ---- login page (the only place the password is checked)

    def page(self, req, client_name, error=""):
        err = f"<p style='color:#b00'>{html.escape(error)}</p>" if error else ""
        return (
            "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            "<title>Vault login</title><body style='font:16px system-ui;max-width:24rem;margin:4rem auto;padding:0 1rem'>"
            f"<h1 style='font-size:1.2rem'>Obsidian vault</h1><p>{html.escape(client_name)} requests read access to the vault and write access to {html.escape(WRITE_DIR)} (no deletes).</p>{err}"
            f"<form method=post><input type=hidden name=req value='{html.escape(req)}'>"
            "<input type=password name=password placeholder=Password autofocus required style='width:100%;padding:.5rem'>"
            "<button style='margin-top:.75rem;padding:.5rem 1rem'>Allow</button></form>")

    async def login(self, request):
        from starlette.responses import HTMLResponse, RedirectResponse
        from mcp.server.auth.provider import AuthorizationCode, construct_redirect_uri
        hdr = {"X-Frame-Options": "DENY", "Cache-Control": "no-store"}
        form = await request.form() if request.method == "POST" else request.query_params
        req = form.get("req", "")
        ctx = self.pending.get(req)
        if not ctx or ctx["exp"] < time.time():
            return HTMLResponse("Expired. Start again from Claude.", 400, hdr)
        name = ctx["client"].client_name or ctx["client"].client_id
        if request.method == "GET":
            return HTMLResponse(self.page(req, name), headers=hdr)
        if time.time() < self.locked_until:
            return HTMLResponse(self.page(req, name, "Too many attempts. Wait a few minutes."), 429, hdr)
        expected = LOGIN_FILE.read_text().strip().encode()
        if not hmac.compare_digest(str(form.get("password", "")).encode(), expected):
            self.fails += 1
            if self.fails >= 5:
                self.fails, self.locked_until = 0, time.time() + 300
            await asyncio.sleep(2)
            return HTMLResponse(self.page(req, name, "Wrong password."), 401, hdr)
        self.fails = 0
        del self.pending[req]
        p = ctx["params"]
        code = secrets.token_urlsafe(32)
        self.codes[code] = AuthorizationCode(
            code=code, scopes=SCOPES, expires_at=time.time() + 300,
            client_id=ctx["client"].client_id, code_challenge=p.code_challenge,
            redirect_uri=p.redirect_uri, redirect_uri_provided_explicitly=p.redirect_uri_provided_explicitly,
            resource=p.resource)
        return RedirectResponse(construct_redirect_uri(str(p.redirect_uri), code=code, state=p.state),
                                303, hdr)


def login_password():
    if not LOGIN_FILE.exists():
        CONF.mkdir(parents=True, exist_ok=True)
        LOGIN_FILE.touch(mode=0o600)
        LOGIN_FILE.write_text(secrets.token_urlsafe(18))


def build_app():
    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
    from mcp.server.fastmcp import FastMCP
    from mcp.server.transport_security import TransportSecuritySettings

    login_password()
    oauth = VaultOAuth()

    hosts = [f"127.0.0.1:{PORT}", f"localhost:{PORT}"]
    hosts += [h.strip() for h in os.environ.get("OBSIDIAN_MCP_HOSTS", "").split(",") if h.strip()]
    mcp = FastMCP(
        "obsidian-vault", stateless_http=True, json_response=True, host="127.0.0.1", port=PORT,
        auth_server_provider=oauth,
        auth=AuthSettings(
            issuer_url=ISSUER, resource_server_url=f"{ISSUER}/mcp", required_scopes=SCOPES,
            validate_token_resource=False,  # one resource, and clients may omit RFC 8707 `resource`
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=SCOPES, default_scopes=SCOPES)),
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=hosts,
            allowed_origins=[f"http://{h}" for h in hosts]))

    @mcp.custom_route("/login", methods=["GET", "POST"])
    async def login(request):
        return await oauth.login(request)

    @mcp.tool()
    def list_notes(folder: str = "", limit: int = 200) -> list[str]:
        """List note paths (relative to the vault root), optionally under a folder."""
        prefix = folder.strip("/")
        out = [str(r) for r in notes() if not prefix or str(r).lower().startswith(prefix.lower() + "/")]
        return out[:limit]

    @mcp.tool()
    def read_note(path: str) -> str:
        """Read a note's full markdown by its vault-relative path."""
        return resolve(path).read_text(errors="replace")[:MAX_READ]

    @mcp.tool()
    def read_frontmatter(path: str) -> dict:
        """Parse a note's YAML frontmatter (empty dict if none)."""
        return frontmatter_of(resolve(path).read_text(errors="replace"))

    @mcp.tool()
    def search_notes(query: str, limit: int = 20) -> list[dict]:
        """Case-insensitive full-text search. All words must appear in the note; best matches first."""
        terms = query.lower().split()
        if not terms:
            return []
        hits = []
        for rel in notes():
            text = (VAULT / rel).read_text(errors="replace")
            low = text.lower()
            if not all(t in low for t in terms):
                continue
            lines = [ln.strip()[:200] for ln in text.splitlines() if any(t in ln.lower() for t in terms)]
            hits.append({"path": str(rel), "matches": len(lines), "snippets": lines[:3]})
        hits.sort(key=lambda h: -h["matches"])
        return hits[:limit]

    @mcp.tool()
    def read_backlinks(path: str) -> list[dict]:
        """Notes that contain a wikilink to the given note."""
        target = resolve(path).relative_to(VAULT)
        names = {re.escape(target.stem), re.escape(str(target.with_suffix("")))}
        link = re.compile(r"\[\[\s*(?:%s)\s*(?:[#|^\]])" % "|".join(names), re.I)
        out = []
        for rel in notes():
            if rel == target:
                continue
            lines = [ln.strip()[:200] for ln in (VAULT / rel).read_text(errors="replace").splitlines()
                     if link.search(ln)]
            if lines:
                out.append({"path": str(rel), "lines": lines[:3]})
        return out

    @mcp.tool()
    def create_note(path: str, content: str) -> dict:
        """Create a new markdown note under the writable folder (path relative to the vault root,
        e.g. 20-efforts/worldbuilding/Name.md). Fails if it exists. Missing frontmatter is added."""
        p = writable_path(path)
        if len(content) > MAX_WRITE:
            raise ValueError("content too large")
        if not content.startswith("---\n"):
            kind = "daily" if p.is_relative_to((VAULT / "10-journal/daily").resolve()) else "worldbuilding"
            tags = "" if kind == "daily" else "tags: [worldbuilding]\n"
            content = (f"---\n{tags}type: {kind}\n"
                       f"created: {datetime.now():%Y-%m-%d}\ncreated_by: claude\n---\n{content}")
        with WRITE_LOCK:
            if p.exists():
                raise ValueError(f"already exists: {path}; use update_note")
            atomic_write(p, content)
        return {"path": str(p.relative_to(VAULT)), "bytes": len(content.encode())}

    @mcp.tool()
    def update_note(path: str, content: str, mode: str = "replace") -> dict:
        """Update an existing note under the writable folder. mode: 'replace' (whole file,
        include frontmatter) or 'append' (add to the end). The previous version is backed up."""
        p = writable_path(path)
        if mode not in ("replace", "append") or len(content) > MAX_WRITE:
            raise ValueError("mode must be replace or append; content under 200KB")
        with WRITE_LOCK:
            if not p.is_file():
                raise ValueError(f"no such note: {path}; use create_note")
            old = p.read_text(encoding="utf-8")
            backup(p)
            new = content if mode == "replace" else old.rstrip("\n") + "\n\n" + content.strip("\n") + "\n"
            if len(new) > MAX_WRITE * 2:
                raise ValueError("resulting note too large")
            atomic_write(p, new)
        return {"path": str(p.relative_to(VAULT)), "bytes": len(new.encode()), "mode": mode}

    return mcp.streamable_http_app()


def serve():
    import uvicorn
    uvicorn.run(build_app(), host="127.0.0.1", port=PORT, log_level="warning")


def install():
    target = HOME / f"Library/LaunchAgents/{LABEL}.plist"
    STATE.mkdir(parents=True, exist_ok=True)
    uv = subprocess.run(["which", "uv"], capture_output=True, text=True).stdout.strip()
    log = STATE / "server.log"
    env = "".join(f"<key>{k}</key><string>{os.environ[k]}</string>"
                  for k in ("OBSIDIAN_MCP_ISSUER", "OBSIDIAN_MCP_HOSTS") if k in os.environ)
    target.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>{LABEL}</string>
<key>ProgramArguments</key><array><string>{uv}</string><string>run</string><string>--script</string><string>{Path(__file__).resolve()}</string><string>serve</string></array>
<key>EnvironmentVariables</key><dict><key>PATH</key><string>{HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>{env}</dict>
<key>RunAtLoad</key><true/>
<key>KeepAlive</key><true/>
<key>ThrottleInterval</key><integer>30</integer>
<key>StandardOutPath</key><string>{log}</string>
<key>StandardErrorPath</key><string>{log}</string>
</dict></plist>
""")
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", domain, str(target)], check=True)
    print(f"installed {target}; log: {log}; login password: {LOGIN_FILE}")


def uninstall():
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    (HOME / f"Library/LaunchAgents/{LABEL}.plist").unlink(missing_ok=True)


if __name__ == "__main__":
    {"serve": serve, "install": install, "uninstall": uninstall}[sys.argv[1] if len(sys.argv) > 1 else "serve"]()
