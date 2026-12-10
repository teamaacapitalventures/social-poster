"""One-time YouTube sign-in for a channel's <CHANNEL>_YT secret (run on your computer, not in the cloud).

  pip install google-auth-oauthlib
  python poster/yt_signin.py client_secret.json UCY1Hk1NFQigdVKB0WYss0GQ | gh secret set DW_YT -R teamaacapitalventures/social-poster
  python poster/yt_signin.py client_secret.json UCNINnpt3Clr3_piyr1NXg4w | gh secret set PK_YT -R teamaacapitalventures/social-poster

client_secret.json is the OAuth client (type "Desktop app") from the same Google Cloud project as your other
channels' sign-ins, with the YouTube Data API turned on. A browser opens: sign in, and when Google asks which
channel, pick the one this secret is for (Dharmic Whys for DW_YT, पौराणिक क्यों for PK_YT).

Only the secret's JSON goes to standard output; messages go to the terminal. If the optional channel ID is given
and you picked a different channel, it prints nothing and exits with an error, so the wrong sign-in is never saved.
"""
import contextlib, json, sys
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import AuthorizedSession

SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.force-ssl"]
with contextlib.redirect_stdout(sys.stderr):
    creds = InstalledAppFlow.from_client_secrets_file(sys.argv[1], SCOPES).run_local_server(
        port=0, access_type="offline", prompt="consent")
items = AuthorizedSession(creds).get("https://www.googleapis.com/youtube/v3/channels",
                                     params={"part": "snippet", "mine": "true"}).json().get("items", [])
got = [(c["id"], c["snippet"]["title"]) for c in items]
print(f"signed in to: {got}", file=sys.stderr)
if len(sys.argv) > 2 and sys.argv[2] not in [g[0] for g in got]:
    sys.exit(f"that sign-in is not for channel {sys.argv[2]}; run it again and pick the right channel")
if not creds.refresh_token:
    sys.exit("Google gave no refresh token; remove the app's access at myaccount.google.com/permissions and run it again")
print(json.dumps({"client_id": creds.client_id, "client_secret": creds.client_secret, "refresh_token": creds.refresh_token,
                  "token_uri": creds.token_uri}))
