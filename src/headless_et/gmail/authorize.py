"""One-time Gmail authorization on the user's machine (read-only).

    uv run python -m headless_et.gmail.authorize --client-secrets client_secret.json

Opens Google's consent page in the browser, receives the code on a loopback address (PKCE, the
flow Google recommends for desktop apps) and writes the refresh token to
``secrets/gmail_token.json`` with owner-only permissions. Nothing is printed or logged that
contains a token. Add ``--pubsub`` to also allow pulling Gmail's push notifications from Pub/Sub.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import secrets
import sys
import threading
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from .api import GMAIL_READONLY_SCOPE, PUBSUB_SCOPE, TOKEN_URL, OAuthCredentials

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"


def _load_client(path: Path) -> tuple[str, str]:
    data = json.loads(path.read_text())
    section = data.get("installed") or data.get("web") or data
    return section["client_id"], section["client_secret"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--client-secrets", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=Path("secrets/gmail_token.json"))
    parser.add_argument("--pubsub", action="store_true", help="also request the Pub/Sub scope")
    args = parser.parse_args(argv)

    client_id, client_secret = _load_client(args.client_secrets)
    scopes = [GMAIL_READONLY_SCOPE] + ([PUBSUB_SCOPE] if args.pubsub else [])
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    state = secrets.token_urlsafe(16)
    received: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            query = parse_qs(urlparse(self.path).query)
            if query.get("state", [""])[0] == state:
                received.update({k: v[0] for k, v in query.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("Listo. Puedes cerrar esta pestaña.".encode())

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    redirect_uri = f"http://127.0.0.1:{server.server_port}"
    url = f"{AUTH_URL}?" + urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(scopes),
            "access_type": "offline",
            "prompt": "consent",
            "code_challenge": challenge.decode(),
            "code_challenge_method": "S256",
            "state": state,
        }
    )
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    print("Abre este enlace si el navegador no se abre solo:\n" + url)
    webbrowser.open(url)
    thread.join(timeout=300)
    server.server_close()
    if "code" not in received:
        print("No se recibió la autorización (¿cancelada o expiró?).", file=sys.stderr)
        return 1

    response = httpx.post(
        TOKEN_URL,
        data={
            "code": received["code"],
            "code_verifier": verifier,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=30,
    )
    if response.status_code != 200 or "refresh_token" not in response.json():
        print(
            f"Google rechazó el intercambio del código ({response.status_code}).", file=sys.stderr
        )
        return 1
    OAuthCredentials(client_id, client_secret, response.json()["refresh_token"]).save(args.out)
    print(f"Autorización guardada en {args.out}. Scopes: {', '.join(scopes)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
