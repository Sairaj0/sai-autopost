#!/usr/bin/env python3
"""Phone-edition autopost runner. Runs on GitHub Actions (Sai's account).

Dispatch mode (--pack-url): download the pack zip Muse sent, upload to
YouTube immediately (scheduled server-side via publishAt), stage the
Instagram Reel, and publish it at the slot (sleeping in-job when the
slot is within 5 hours, otherwise leaving it to the cron checks).
Cron mode (no args): publish any Instagram Reels in state.json whose
slot has arrived.

All credentials come from environment variables (GitHub Secrets).
Nothing secret is ever written to the repo.
"""
import argparse
import io
import json
import os
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone

import requests

IST = timezone(timedelta(hours=5, minutes=30))
STATE_FILE = "state.json"
GRAPH_VERSION = os.environ.get("IG_GRAPH_VERSION", "v26.0")
YT_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",
]


def now_ist():
    return datetime.now(IST)


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"packs": []}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def env(name, required=True):
    value = os.environ.get(name, "").strip()
    if required and not value:
        sys.exit(f"Missing secret: {name}. Add it in GitHub repo Settings -> Secrets.")
    return value


# ---------------- YouTube ----------------

def youtube_service(channel_key):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    refresh = env(f"YT_REFRESH_{channel_key.upper()}")
    creds = Credentials(
        token=None,
        refresh_token=refresh,
        client_id=env("YT_CLIENT_ID"),
        client_secret=env("YT_CLIENT_SECRET"),
        token_uri="https://oauth2.googleapis.com/token",
        scopes=YT_SCOPES,
    )
    creds.refresh(Request())
    return build("youtube", "v3", credentials=creds)


def verify_channel(youtube, channel_key):
    resp = youtube.channels().list(part="snippet", mine=True).execute()
    items = resp.get("items", [])
    if not items:
        sys.exit("No channel found for this YouTube login.")
    actual = items[0]["id"]
    print(f"Channel: {items[0]['snippet']['title']} ({actual})")
    expected = env(f"EXPECTED_{channel_key.upper()}_ID", required=False)
    if expected and expected != actual:
        sys.exit(f"Channel mismatch: expected {expected}, got {actual}. Refusing.")
    return actual


def upload_youtube(manifest, pack_dir, dry_run=False):
    yt = manifest["youtube"]
    publish_at = yt.get("publish_at_ist")
    status = {
        "privacyStatus": "private" if publish_at else yt.get("privacy", "public"),
        "selfDeclaredMadeForKids": False,
        "containsSyntheticMedia": bool(manifest.get("synthetic_media", True)),
    }
    if publish_at:
        dt = datetime.fromisoformat(publish_at).astimezone(timezone.utc)
        status["publishAt"] = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    body = {
        "snippet": {
            "title": yt["title"][:100],
            "description": yt.get("description", "")[:5000],
            "tags": yt.get("tags", []),
            "categoryId": str(yt.get("category_id", "10")),
        },
        "status": status,
    }
    print(json.dumps(body, indent=2, ensure_ascii=False))
    if dry_run:
        print("DRY RUN: YouTube upload skipped.")
        return "dry-run"

    from googleapiclient.http import MediaFileUpload

    youtube = youtube_service(yt["channel"])
    channel_id = verify_channel(youtube, yt["channel"])
    video_path = os.path.join(pack_dir, manifest["video_file"])
    media = MediaFileUpload(video_path, chunksize=8 * 1024 * 1024, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        progress, response = request.next_chunk()
        if progress:
            print(f"YouTube upload {int(progress.progress() * 100)}%")
    video_id = response["id"]
    print(f"YouTube: https://youtu.be/{video_id}")

    thumb = manifest.get("thumbnail_file")
    if thumb and os.path.exists(os.path.join(pack_dir, thumb)):
        youtube.thumbnails().set(
            videoId=video_id,
            media_body=MediaFileUpload(os.path.join(pack_dir, thumb)),
        ).execute()
        print("Thumbnail set.")

    cap = manifest.get("caption_file")
    if cap and os.path.exists(os.path.join(pack_dir, cap)):
        youtube.captions().insert(
            part="snippet",
            body={"snippet": {"videoId": video_id, "language": "en",
                              "name": "English", "isDraft": False}},
            media_body=MediaFileUpload(os.path.join(pack_dir, cap)),
        ).execute()
        print("Captions uploaded.")

    if yt.get("first_comment"):
        youtube.commentThreads().insert(
            part="snippet",
            body={"snippet": {"channelId": channel_id, "videoId": video_id,
                              "topLevelComment": {"snippet": {"textOriginal": yt["first_comment"]}}}},
        ).execute()
        print(f"First comment posted. Pin it: https://studio.youtube.com/video/{video_id}/comments")
    return video_id


# ---------------- Instagram ----------------

def ig_api(method, path, **kwargs):
    url = f"https://graph.instagram.com/{GRAPH_VERSION}/{path}"
    kwargs.setdefault("params", {})["access_token"] = env("IG_TOKEN")
    resp = requests.request(method, url, timeout=60, **kwargs)
    data = resp.json()
    if resp.status_code >= 400 or "error" in data:
        raise RuntimeError(f"Instagram API error: {json.dumps(data)[:400]}")
    return data


def gh_headers():
    return {
        "Authorization": f"Bearer {env('GH_TOKEN')}",
        "Accept": "application/vnd.github+json",
    }


def stage_on_github(video_path, pack_id):
    """Stage the Reel as a temporary GitHub Release asset (public URL,
    no card, no extra account). Deleted right after Instagram publishes."""
    repo = env("GITHUB_REPOSITORY")
    tag = f"staging-{pack_id}"
    resp = requests.post(
        f"https://api.github.com/repos/{repo}/releases",
        headers=gh_headers(),
        json={"tag_name": tag, "name": f"Staging {pack_id}",
              "prerelease": True,
              "body": "Temporary staging for Instagram publishing. Auto-deleted."},
        timeout=60,
    )
    resp.raise_for_status()
    release = resp.json()
    with open(video_path, "rb") as f:
        payload = f.read()
    up = requests.post(
        f"https://uploads.github.com/repos/{repo}/releases/{release['id']}/assets",
        headers={**gh_headers(), "Content-Type": "video/mp4"},
        params={"name": f"{pack_id}.mp4"},
        data=payload,
        timeout=600,
    )
    up.raise_for_status()
    asset = up.json()
    return release["id"], tag, asset["browser_download_url"]


def delete_github_release(release_id, tag):
    repo = env("GITHUB_REPOSITORY")
    requests.delete(f"https://api.github.com/repos/{repo}/releases/{release_id}",
                    headers=gh_headers(), timeout=60)
    requests.delete(f"https://api.github.com/repos/{repo}/git/refs/tags/{tag}",
                    headers=gh_headers(), timeout=60)


def create_ig_container(manifest, pack_dir):
    ig = manifest["instagram"]
    video_path = os.path.join(pack_dir, manifest["video_file"])
    size_mb = os.path.getsize(video_path) / (1024 * 1024)
    if size_mb > 300:
        raise RuntimeError(f"Reel is {size_mb:.0f} MB; API limit is 300 MB.")
    release_id, tag, url = stage_on_github(video_path, manifest["id"])
    print(f"Staged: {url}")
    container = ig_api("POST", f"{env('IG_USER_ID')}/media", data={
        "media_type": "REELS",
        "video_url": url,
        "caption": ig["caption"],
        "share_to_feed": "true",
        "thumb_offset": str(ig.get("thumb_offset_ms", 500)),
    })
    return container["id"], release_id, tag


def publish_ig_container(container_id, release_id, tag):
    for _ in range(60):
        status = ig_api("GET", container_id, params={"fields": "status_code"})
        code = status.get("status_code")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Container failed: {code}")
        time.sleep(10)
    published = ig_api("POST", f"{env('IG_USER_ID')}/media_publish",
                       data={"creation_id": container_id})
    media_id = published["id"]
    info = ig_api("GET", media_id, params={"fields": "permalink"})
    print(f"Instagram published: {info.get('permalink', media_id)}")
    if release_id:
        delete_github_release(release_id, tag)
        print("Staging release deleted.")
    return media_id


def sleep_until(target_iso):
    target = datetime.fromisoformat(target_iso)
    while True:
        remaining = (target - now_ist()).total_seconds()
        if remaining <= 0:
            return
        print(f"Waiting for Instagram slot {target_iso} ({int(remaining)}s left)")
        time.sleep(min(remaining, 60))


# ---------------- Pack handling ----------------

def download_pack(url):
    print(f"Downloading pack: {url[:80]}...")
    resp = requests.get(url, timeout=300)
    resp.raise_for_status()
    pack_dir = "pack"
    os.makedirs(pack_dir, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        zf.extractall(pack_dir)
    # Support zips with a single top folder.
    entries = os.listdir(pack_dir)
    if len(entries) == 1 and os.path.isdir(os.path.join(pack_dir, entries[0])):
        pack_dir = os.path.join(pack_dir, entries[0])
    with open(os.path.join(pack_dir, "manifest.json"), encoding="utf-8") as f:
        manifest = json.load(f)
    return manifest, pack_dir


def process_pack(url, publish_now=False, dry_run=False):
    manifest, pack_dir = download_pack(url)
    print(f"== Pack {manifest['id']} ==")
    if manifest.get("youtube"):
        upload_youtube(manifest, pack_dir, dry_run=dry_run)

    ig = manifest.get("instagram") or {}
    if ig.get("enabled"):
        if dry_run:
            print(f"DRY RUN: Instagram caption:\n{ig['caption']}")
            return
        container_id, release_id, tag = create_ig_container(manifest, pack_dir)
        slot = ig.get("publish_at_ist")
        due_soon = publish_now or not slot or \
            (datetime.fromisoformat(slot) - now_ist()) <= timedelta(hours=5)
        if due_soon:
            if slot and not publish_now:
                sleep_until(slot)
            publish_ig_container(container_id, release_id, tag)
        else:
            state = load_state()
            state["packs"].append({
                "id": manifest["id"],
                "ig_container_id": container_id,
                "release_id": release_id,
                "tag": tag,
                "publish_at_ist": slot,
            })
            save_state(state)
            print(f"Instagram queued for {slot}; cron checks will publish it.")


def process_state():
    state = load_state()
    remaining = []
    for pack in state.get("packs", []):
        slot = pack.get("publish_at_ist")
        if slot and now_ist() < datetime.fromisoformat(slot):
            remaining.append(pack)
            continue
        print(f"Publishing queued pack {pack['id']}")
        try:
            publish_ig_container(pack["ig_container_id"],
                                 pack.get("release_id"), pack.get("tag"))
        except Exception as exc:
            print(f"ERROR publishing {pack['id']}: {exc} (will retry next run)")
            remaining.append(pack)
    state["packs"] = remaining
    save_state(state)
    print(f"State: {len(remaining)} pack(s) still queued.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack-url", default=os.environ.get("PACK_URL", ""))
    ap.add_argument("--publish-now", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.pack_url:
        process_pack(args.pack_url, publish_now=args.publish_now, dry_run=args.dry_run)
    process_state()


if __name__ == "__main__":
    main()
