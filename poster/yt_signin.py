"""One-time YouTube sign-in for a channel's <CHANNEL>_YT secret (run on your computer, not in the cloud).

  pip install google-auth-oauthlib
  python poster/yt_signin.py client_secret.json

client_secret.json is the OAuth client (type "Desktop app") from the same Google Cloud project as your other
channels' sign-ins, with the YouTube Data API turned on. A browser opens: sign in, and when Google asks which
channel, pick the one this secret is for (Dharmic Whys for DW_YT, पौराणिक क्यों for PK_YT).

It prints one line of JSON. Paste it as the value of the GitHub secret (Settings → Secrets and variables → Actions →
New repository secret), then close the terminal. It isn't saved anywhere else.
"""
import json, sys
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.force-ssl"]
creds = InstalledAppFlow.from_client_secrets_file(sys.argv[1], SCOPES).run_local_server(port=0, access_type="offline", prompt="consent")
print(json.dumps({"client_id": creds.client_id, "client_secret": creds.client_secret, "refresh_token": creds.refresh_token,
                  "token_uri": creds.token_uri}))
