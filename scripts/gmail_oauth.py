"""Get a Gmail OAuth refresh token for the pilot's mailbox (run once, on your own computer).

1. Google Cloud console -> APIs & Services -> enable the Gmail API.
2. OAuth consent screen: External, add your Gmail address as a test user, add the scope https://mail.google.com/
3. Credentials -> Create credentials -> OAuth client ID -> Application type "Desktop app".
4. Put the client ID and secret in .env as GMAIL_OAUTH_CLIENT_ID and GMAIL_OAUTH_CLIENT_SECRET, then run:
       python scripts/gmail_oauth.py
   Sign in with the Gmail account the system will use. The script prints GMAIL_OAUTH_REFRESH_TOKEN:
   put it in .env and in Vercel's environment variables.

While the consent screen is in "Testing", Google expires the refresh token after 7 days, so switch the
consent screen to "In production" first and create the token after switching (the 17-24 Dec pilot is longer
than 7 days from setup). An app password (MAIL_APP_PASSWORD) never expires and also works.
"""
import http.server
import os
import secrets
import sys
import threading
import urllib.parse
import webbrowser

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

SCOPE = "https://mail.google.com/"  # the scope IMAP and SMTP accept for XOAUTH2
PORT = 8765
REDIRECT = f"http://127.0.0.1:{PORT}/"

client_id = os.environ.get("GMAIL_OAUTH_CLIENT_ID", "").strip()
client_secret = os.environ.get("GMAIL_OAUTH_CLIENT_SECRET", "").strip()
if not client_id or not client_secret:
    sys.exit("Set GMAIL_OAUTH_CLIENT_ID and GMAIL_OAUTH_CLIENT_SECRET in .env first (see the steps at the top).")

state = secrets.token_urlsafe(16)
result: dict = {}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if q.get("state", [""])[0] == state:
            result["code"] = q.get("code", [""])[0]
            result["error"] = q.get("error", [""])[0]
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write("Done. You can close this tab and go back to the terminal.".encode())

    def log_message(self, *args):
        pass


server = http.server.HTTPServer(("127.0.0.1", PORT), Handler)
threading.Thread(target=server.handle_request, daemon=True).start()

url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
    "client_id": client_id, "redirect_uri": REDIRECT, "response_type": "code", "scope": SCOPE,
    "access_type": "offline", "prompt": "consent", "state": state})
print("Opening Google sign-in. If the browser does not open, paste this link into it:\n\n" + url + "\n")
webbrowser.open(url)

while "code" not in result and "error" not in result:
    threading.Event().wait(0.5)
server.server_close()
if not result.get("code"):
    sys.exit(f"Sign-in did not complete: {result.get('error') or 'no code returned'}")

r = httpx.post("https://oauth2.googleapis.com/token", timeout=20, data={
    "code": result["code"], "client_id": client_id, "client_secret": client_secret,
    "redirect_uri": REDIRECT, "grant_type": "authorization_code"})
if r.status_code != 200 or "refresh_token" not in r.json():
    sys.exit(f"Token exchange failed ({r.status_code}): {r.text[:300]}")

print("Add this to .env and to Vercel's environment variables (keep it secret):\n")
print("GMAIL_OAUTH_REFRESH_TOKEN=" + r.json()["refresh_token"])
print("\nThen leave MAIL_APP_PASSWORD empty and run: python scripts/check_setup.py --send-test")
