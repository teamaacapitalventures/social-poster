"""One-time Instagram sign-in for a channel's <CHANNEL>_META secret (run on your computer, not in the cloud).

  pip install requests
  python poster/meta_signin.py dharmicwhys  | gh secret set DW_META -R teamaacapitalventures/social-poster
  python poster/meta_signin.py pauranikkyun | gh secret set PK_META -R teamaacapitalventures/social-poster

Before running it: the Instagram account is Professional (Creator or Business) and linked to a Facebook Page.
It asks, without showing what you type, for:
  - the App ID and App secret of the same Meta app as your other channels (developers.facebook.com → My Apps →
    the app → App settings → Basic);
  - a user token from the Graph API Explorer (developers.facebook.com/tools/explorer) for that app, with the
    permissions pages_show_list, pages_read_engagement, pages_manage_posts, business_management,
    instagram_basic and instagram_content_publish.
It turns the token into a lasting Page token and prints only the secret's JSON to standard output.
"""
import getpass, json, sys
import requests

G = "https://graph.facebook.com/v27.1"  # same as run.py
want = sys.argv[1].lstrip("@").lower()
app_id = getpass.getpass("App ID: ").strip()
app_secret = getpass.getpass("App secret (hidden): ").strip()
short = getpass.getpass("Graph API Explorer user token (hidden): ").strip()
long = requests.get(f"{G}/oauth/access_token", params={"grant_type": "fb_exchange_token", "client_id": app_id,
                    "client_secret": app_secret, "fb_exchange_token": short}, timeout=30).json()
if "access_token" not in long:
    sys.exit(f"Meta didn't accept that: {long.get('error', {}).get('message', long)}")
pages = requests.get(f"{G}/me/accounts", params={"fields": "id,name,access_token,instagram_business_account{id,username}",
                     "access_token": long["access_token"], "limit": 100}, timeout=30).json().get("data", [])
linked = [p for p in pages if p.get("instagram_business_account")]
print("Pages with Instagram linked: " + (", ".join(f"{p['name']} → @{p['instagram_business_account'].get('username')}"
                                                    for p in linked) or "none"), file=sys.stderr)
match = [p for p in linked if (p["instagram_business_account"].get("username") or "").lower() == want]
if not match:
    sys.exit(f"no Facebook Page is linked to @{want}: link it in Instagram (Edit profile → Page), then run this again")
p = match[0]
print(f"@{want} via the Page \"{p['name']}\"", file=sys.stderr)
print(json.dumps({"page_token": p["access_token"], "ig_user_id": p["instagram_business_account"]["id"], "page_id": p["id"]}))
