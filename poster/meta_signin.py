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

Without typing anything (and without the App secret):
  python poster/meta_signin.py nosycupboard --token-file token.tmp [--page-id 123] | gh secret set NC_META ...
token.tmp holds a user token that was already extended in developers.facebook.com/tools/debug/accesstoken
("Extend Access Token"). The file is deleted once it has worked. --page-id is for a new Page that Meta leaves out of
the account's Page list (the id is under the Page's About, Page transparency).
"""
import argparse, getpass, json, os, sys
import requests

G = "https://graph.facebook.com/v27.0"  # same as run.py
FIELDS = "id,name,access_token,instagram_business_account{id,username}"
ap = argparse.ArgumentParser()
ap.add_argument("instagram")
ap.add_argument("--token-file")
ap.add_argument("--page-id")
args = ap.parse_args()
want = args.instagram.lstrip("@").lower()


def get(path, token=None, **params):
    try:
        return requests.get(f"{G}/{path}", params=params, timeout=30,
                            headers={"Authorization": f"OAuth {token}"} if token else {}).json()
    except (requests.RequestException, ValueError) as err:   # their messages can carry the token: don't print them
        sys.exit(f"couldn't reach Meta ({type(err).__name__}); try again")


if args.token_file:
    with open(args.token_file, "rb") as f:   # PowerShell may write UTF-16 or add a byte order mark
        raw = f.read()
    user = raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig").strip()
else:
    app_id = getpass.getpass("App ID: ").strip()
    app_secret = getpass.getpass("App secret (hidden): ").strip()
    short = getpass.getpass("Graph API Explorer user token (hidden): ").strip()
    long = get("oauth/access_token", grant_type="fb_exchange_token", client_id=app_id, client_secret=app_secret,
               fb_exchange_token=short)
    if "access_token" not in long:
        sys.exit(f"Meta didn't accept that: {long.get('error', {}).get('message', long)}")
    user = long["access_token"]
listed = get("me/accounts", user, fields=FIELDS, limit=100)
if "error" in listed:
    sys.exit(f"Meta didn't accept that token: {listed['error'].get('message')}")
pages = listed.get("data", [])
if args.page_id and args.page_id not in [p["id"] for p in pages]:
    page = get(args.page_id, user, fields=FIELDS)
    if "error" in page:
        sys.exit(f"Meta won't show Page {args.page_id}: {page['error'].get('message')}")
    pages.append(page)
linked = [p for p in pages if p.get("instagram_business_account")]
print("Pages with Instagram linked: " + (", ".join(f"{p['name']} → @{p['instagram_business_account'].get('username')}"
                                                    for p in linked) or "none"), file=sys.stderr)
match = [p for p in linked if (p["instagram_business_account"].get("username") or "").lower() == want]
if not match:
    sys.exit(f"no Facebook Page is linked to @{want}: link it in Instagram (Edit profile → Page), then run this again")
p = match[0]
if not p.get("access_token"):
    sys.exit("that token can't manage the Page: make it again and tick the Page when Facebook asks")
if args.token_file:   # a token that was never extended would give a Page token that stops working within hours
    info = get("debug_token", user, input_token=p["access_token"]).get("data", {})
    if info.get("expires_at"):   # 0 means it never expires
        sys.exit("that token runs out: extend it in the Access Token Debugger first, then run this again")
    if not info:
        print("note: couldn't check when the token expires", file=sys.stderr)
print(f"@{want} via the Page \"{p['name']}\"", file=sys.stderr)
print(json.dumps({"page_token": p["access_token"], "ig_user_id": p["instagram_business_account"]["id"], "page_id": p["id"]}))
if args.token_file:
    os.remove(args.token_file)
