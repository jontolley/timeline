"""Fill the App Store review account with sample moments.

Apple's reviewers sign in to an empty account otherwise. This signs in as the
review account (DEMO_LOGIN_EMAIL, using its fixed DEMO_LOGIN_CODE, so no email
is involved) and adds a few people and moments through the normal API, so
they're embedded for Chat like any other moment.

Usage:
    DEMO_LOGIN_CODE=123456 python tools/seed_demo.py \\
        --target https://hindsite.app --email review@example.com \\
        [--photos mobile/store/demo-photos] [--dry-run]

The account must already be invited (Settings → Users). It never doubles up:
if the account already has moments, it only attaches photos (with --photos)
to sample moments that have none yet. Uses two of the per-IP login-code
requests (5 an hour).

The sample photos in mobile/store/demo-photos are free Unsplash photos (see
CREDITS.md there). Uploading them needs Pillow, for the thumbnails.
"""

import argparse
import io
import os
import sys

import requests

PEOPLE = [
    {"key": "maya", "name": "Maya", "color": "rose"},
    {"key": "leo", "name": "Leo", "color": "blue"},
    {"key": "grandma", "name": "Grandma Ruth", "color": "amber"},
]

MOMENTS = [
    {
        "title": "Leo's first day of kindergarten",
        "photo": "kindergarten.jpg",
        "date": "2023-08-28",
        "description": "Leo insisted on wearing the dinosaur backpack even though it was bigger than him. "
        "He waved once at the door and didn't look back. Maya cried more than he did.",
        "people": ["leo", "maya"],
        "tags": ["school", "milestone"],
        "location": {"name": "Maple Street Elementary", "lat": 45.5231, "lng": -122.6765},
    },
    {
        "title": "Camping at Silver Falls",
        "photo": "silver-falls.jpg",
        "date": "2023-07-14",
        "end_date": "2023-07-16",
        "description": "Two nights in the tent. Rain the first night, then perfect weather. "
        "We hiked the Trail of Ten Falls and Leo counted every one out loud.",
        "people": ["maya", "leo"],
        "tags": ["trip", "outdoors"],
        "location": {"name": "Silver Falls State Park", "lat": 44.8786, "lng": -122.6526},
    },
    {
        "title": "Grandma Ruth's 80th birthday",
        "photo": "lemon-cake.jpg",
        "date": "2024-03-09",
        "description": "Everyone came for lunch. She told the story about meeting Grandpa at the county fair "
        "again, and this time we recorded it. Lemon cake, her favourite.",
        "people": ["grandma", "maya", "leo"],
        "tags": ["family", "birthday"],
        "location": {"name": "Ruth's house"},
    },
    {
        "title": "Maya ran her first half marathon",
        "photo": "half-marathon.jpg",
        "date": "2024-05-19",
        "description": "Finished in 2:04. She'd been training since January. Leo made a sign that said GO MOM GO "
        "and held it upside down the whole time.",
        "people": ["maya", "leo"],
        "tags": ["running", "milestone"],
        "location": {"name": "Waterfront Park", "lat": 45.5152, "lng": -122.6704},
    },
    {
        "title": "Moved into the new house",
        "photo": "new-house.jpg",
        "date": "2022-10-01",
        "description": "Finally. The kitchen still needs work and the boxes will take months, "
        "but the backyard has a big oak tree and Leo already wants a tree house.",
        "people": ["maya", "leo"],
        "tags": ["home"],
        "location": {"name": "Home"},
    },
    {
        "title": "Leo lost his first tooth",
        "photo": "corn.jpg",
        "date": "2024-11-02",
        "description": "Bottom front tooth, during dinner, in a piece of corn on the cob. "
        "The tooth fairy left a gold coin and a very small note.",
        "people": ["leo"],
        "tags": ["milestone"],
    },
    {
        "title": "Thanksgiving at Grandma Ruth's",
        "photo": "thanksgiving.jpg",
        "date": "2024-11-28",
        "description": "Twelve people around a table built for eight. Grandma taught Leo her pie crust, "
        "and he was very serious about it.",
        "people": ["grandma", "maya", "leo"],
        "tags": ["family", "holiday"],
        "location": {"name": "Ruth's house"},
    },
    {
        "title": "Beach day at Cannon Beach",
        "photo": "cannon-beach.jpg",
        "date": "2025-06-21",
        "description": "First warm day of summer. Built a sandcastle with a moat, watched the tide take it, "
        "built another one. Saw puffins near Haystack Rock.",
        "people": ["maya", "leo"],
        "tags": ["trip", "beach"],
        "location": {"name": "Cannon Beach", "lat": 45.8918, "lng": -123.9615},
    },
]


FULL_MAX_DIM = 2000  # same sizes the iPhone app uploads (mobile/src/api/uploads.ts)
THUMB_MAX_DIM = 400


def _jpeg(img, max_dim, quality):
    img = img.copy()
    img.thumbnail((max_dim, max_dim))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue(), img.size


def _put(s, api, data):
    r = s.post(f"{api}/uploads/presign", json={"content_type": "image/jpeg"}, timeout=30)
    r.raise_for_status()
    up = r.json()
    requests.put(up["upload_url"], data=data, headers={"Content-Type": "image/jpeg"}, timeout=120).raise_for_status()
    return up["key"]


def attach_photo(s, api, event_id, path):
    from PIL import Image, ImageOps

    img = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    full, (w, h) = _jpeg(img, FULL_MAX_DIM, 85)
    thumb, _ = _jpeg(img, THUMB_MAX_DIM, 80)
    body = {
        "kind": "photo",
        "key": _put(s, api, full),
        "thumb_key": _put(s, api, thumb),
        "content_type": "image/jpeg",
        "width": w,
        "height": h,
    }
    s.post(f"{api}/events/{event_id}/media", json=body, timeout=60).raise_for_status()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--target", default="https://hindsite.app")
    parser.add_argument("--email", required=True)
    parser.add_argument("--photos", help="folder with the sample photos (mobile/store/demo-photos)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.dry_run:
        print(f"Would add {len(PEOPLE)} people and {len(MOMENTS)} moments to {args.email} on {args.target}")
        return

    code = os.environ.get("DEMO_LOGIN_CODE", "").strip()
    if not code:
        sys.exit("Set DEMO_LOGIN_CODE to the review account's fixed code.")

    api = args.target.rstrip("/") + "/api"
    r = requests.post(f"{api}/auth/request-code", json={"email": args.email}, timeout=30)
    r.raise_for_status()
    r = requests.post(f"{api}/auth/exchange-code", json={"email": args.email, "code": code}, timeout=30)
    if r.status_code != 200:
        sys.exit(f"Sign-in failed ({r.status_code}). Is the account invited and DEMO_LOGIN_* set on the server?")
    s = requests.Session()
    s.headers["Authorization"] = f"Bearer {r.json()['token']}"

    existing = s.get(f"{api}/events", timeout=30)
    existing.raise_for_status()
    body = existing.json()
    items = body.get("items", body) if isinstance(body, dict) else body
    if items:
        if not args.photos:
            sys.exit("This account already has moments; not adding more.")
        # Already seeded: only add photos to sample moments that lack one.
        by_title = {m["title"]: m for m in MOMENTS}
        for ev in items:
            m = by_title.get(ev.get("title"))
            if m and m.get("photo") and not ev.get("media"):
                attach_photo(s, api, ev["_id"], os.path.join(args.photos, m["photo"]))
                print(f"photo: {m['photo']} -> {ev['title']}")
        s.post(f"{api}/auth/logout", timeout=30)
        print("Done.")
        return

    ids = {}
    for p in PEOPLE:
        r = s.post(f"{api}/people", json={"name": p["name"], "color": p["color"]}, timeout=30)
        r.raise_for_status()
        ids[p["key"]] = r.json()["_id"]
        print(f"person: {p['name']}")

    for m in MOMENTS:
        payload = {k: v for k, v in m.items() if k not in ("people", "photo")}
        payload["date"] = f"{m['date']}T00:00:00Z"
        if m.get("end_date"):
            payload["end_date"] = f"{m['end_date']}T00:00:00Z"
        payload["people"] = [ids[k] for k in m.get("people", [])]
        r = s.post(f"{api}/events", json=payload, timeout=60)
        r.raise_for_status()
        print(f"moment: {m['date']}  {m['title']}")
        if args.photos and m.get("photo"):
            attach_photo(s, api, r.json()["_id"], os.path.join(args.photos, m["photo"]))
            print(f"  photo: {m['photo']}")

    # Leave this session behind cleanly; the reviewer signs in on their own.
    s.post(f"{api}/auth/logout", timeout=30)
    print("Done.")


if __name__ == "__main__":
    main()
