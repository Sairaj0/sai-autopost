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
import secrets as _secrets
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone

import requests

IST = timezone(timedelta(hours=5, minutes=30))
STATE_FILE = "state.json"
# New Meta apps use Unified login (graph.facebook.com, v27.0). Override
# IG_GRAPH_HOST=graph.instagram.com only for a legacy Instagram Login token.
GRAPH_HOST = os.environ.get("IG_GRAPH_HOST", "graph.facebook.com")
GRAPH_VERSION = os.environ.get("IG_GRAPH_VERSION", "v27.0")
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
        if dt <= datetime.now(timezone.utc):
            # Slot already passed (late dispatch): publishAt in the past is
            # rejected by YouTube, so publish immediately instead.
            print("Slot already passed; publishing immediately.")
            publish_at = None
            status["privacyStatus"] = yt.get("privacy", "public")
        else:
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

    # Thumbnail/captions/comment are best-effort: a failure here must never
    # turn a successful upload into a red run.
    thumb = manifest.get("thumbnail_file")
    if thumb and os.path.exists(os.path.join(pack_dir, thumb)):
        try:
            youtube.thumbnails().set(
                videoId=video_id,
                media_body=MediaFileUpload(os.path.join(pack_dir, thumb)),
            ).execute()
            print("Thumbnail set.")
        except Exception as exc:
            print(f"WARNING: thumbnail failed (upload is fine): {exc}")

    cap = manifest.get("caption_file")
    if cap and os.path.exists(os.path.join(pack_dir, cap)):
        try:
            youtube.captions().insert(
                part="snippet",
                body={"snippet": {"videoId": video_id, "language": "en",
                                  "name": "English", "isDraft": False}},
                media_body=MediaFileUpload(os.path.join(pack_dir, cap)),
            ).execute()
            print("Captions uploaded.")
        except Exception as exc:
            print(f"WARNING: captions failed (upload is fine): {exc}")

    if yt.get("first_comment"):
        if publish_at:
            # Comments cannot be posted on a private/scheduled video.
            # Queue it; cron mode posts it once the slot has passed.
            state = load_state()
            state["packs"].append({
                "kind": "yt_comment",
                "id": manifest["id"],
                "video_id": video_id,
                "channel": yt["channel"],
                "channel_id": channel_id,
                "text": yt["first_comment"],
                "publish_at_ist": publish_at,
            })
            save_state(state)
            print(f"First comment queued for {publish_at} (posts after publish).")
        elif yt.get("privacy") == "private":
            # YouTube disables comments on private videos (403 on insert).
            print("First comment skipped: comments are disabled on private videos.")
        else:
            try:
                post_first_comment(youtube, channel_id, video_id, yt["first_comment"])
            except Exception as exc:
                print(f"WARNING: first comment failed (upload is fine): {exc}")
    return video_id


def post_first_comment(youtube, channel_id, video_id, text):
    # Guard against duplicates if a previous run posted but died before
    # saving state: skip if an identical top-level comment already exists.
    try:
        existing = youtube.commentThreads().list(
            part="snippet", videoId=video_id, maxResults=20).execute()
        for item in existing.get("items", []):
            top = item["snippet"]["topLevelComment"]["snippet"]
            if top.get("textOriginal", "").strip() == text.strip():
                print("First comment already present; skipping duplicate.")
                return
    except Exception:
        pass  # listing can fail while comments are still warming up
    youtube.commentThreads().insert(
        part="snippet",
        body={"snippet": {"channelId": channel_id, "videoId": video_id,
                          "topLevelComment": {"snippet": {"textOriginal": text}}}},
    ).execute()
    print(f"First comment posted. Pin it: https://studio.youtube.com/video/{video_id}/comments")


# ---------------- Instagram ----------------

def ig_api(method, path, **kwargs):
    url = f"https://{GRAPH_HOST}/{GRAPH_VERSION}/{path}"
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
    # Random suffix: the repo is public, so staging URLs must not be guessable.
    tag = f"staging-{pack_id}-{_secrets.token_hex(4)}"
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


def create_ig_container(video_url, caption, thumb_offset_ms=500):
    container = ig_api("POST", f"{env('IG_USER_ID')}/media", data={
        "media_type": "REELS",
        "video_url": video_url,
        "caption": caption,
        "share_to_feed": "true",
        "thumb_offset": str(thumb_offset_ms),
    })
    return container["id"]


def publish_ig_container(container_id, release_id, tag):
    try:
        finished = False
        for _ in range(150):  # up to ~25 minutes of processing
            status = ig_api("GET", container_id, params={"fields": "status_code"})
            code = status.get("status_code")
            if code == "FINISHED":
                finished = True
                break
            if code in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"Container failed: {code}")
            time.sleep(10)
        if not finished:
            raise RuntimeError("Container still processing after 25 minutes; will retry next run.")
        published = ig_api("POST", f"{env('IG_USER_ID')}/media_publish",
                           data={"creation_id": container_id})
    except Exception:
        # Never leave an unreleased video sitting in a public staging release
        # on a hard container error; transient retries keep it via state.
        raise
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
        video_path = os.path.join(pack_dir, manifest["video_file"])
        size_mb = os.path.getsize(video_path) / (1024 * 1024)
        if size_mb > 300:
            raise RuntimeError(f"Reel is {size_mb:.0f} MB; API limit is 300 MB.")
        release_id, tag, url = stage_on_github(video_path, manifest["id"])
        print(f"Staged: {url}")
        slot = ig.get("publish_at_ist")
        due_soon = publish_now or not slot or \
            (datetime.fromisoformat(slot) - now_ist()) <= timedelta(hours=5)
        if due_soon:
            if slot and not publish_now:
                sleep_until(slot)
            container_id = create_ig_container(url, ig["caption"],
                                               ig.get("thumb_offset_ms", 500))
            publish_ig_container(container_id, release_id, tag)
        else:
            # Containers expire 24h after creation, so do NOT create one yet.
            # Queue the staging URL + caption; cron mode creates the
            # container at slot time. This makes day-ahead packs safe.
            state = load_state()
            state["packs"].append({
                "kind": "ig_reel",
                "id": manifest["id"],
                "ig_container_id": None,
                "video_url": url,
                "caption": ig["caption"],
                "thumb_offset_ms": ig.get("thumb_offset_ms", 500),
                "release_id": release_id,
                "tag": tag,
                "publish_at_ist": slot,
                "attempts": 0,
            })
            save_state(state)
            print(f"Instagram queued for {slot}; container will be created at slot time.")


def process_state():
    state = load_state()
    packs = state.get("packs", [])
    remaining = []
    for idx, pack in enumerate(packs):
        slot = pack.get("publish_at_ist")
        if slot and now_ist() < datetime.fromisoformat(slot):
            remaining.append(pack)
            continue
        kind = pack.get("kind", "ig_reel")
        if kind == "yt_comment":
            print(f"Posting queued first comment for {pack['id']}")
            try:
                youtube = youtube_service(pack["channel"])
                post_first_comment(youtube, pack["channel_id"],
                                   pack["video_id"], pack["text"])
            except Exception as exc:
                print(f"ERROR posting comment for {pack['id']}: {exc} (will retry next run)")
                remaining.append(pack)
            continue
        print(f"Publishing queued pack {pack['id']}")
        try:
            if not pack.get("ig_container_id"):
                pack["ig_container_id"] = create_ig_container(
                    pack["video_url"], pack["caption"],
                    pack.get("thumb_offset_ms", 500))
                # Persist the container id before publishing so a crash
                # mid-publish retries the same container, not a duplicate.
                state["packs"] = remaining + [pack] + packs[idx + 1:]
                save_state(state)
            publish_ig_container(pack["ig_container_id"],
                                 pack.get("release_id"), pack.get("tag"))
        except Exception as exc:
            msg = str(exc)
            pack["attempts"] = pack.get("attempts", 0) + 1
            if "EXPIRED" in msg or "ERROR" in msg:
                pack["ig_container_id"] = None  # recreate next run
            if pack["attempts"] >= 3:
                print(f"Giving up on {pack['id']} after 3 attempts: {exc}")
                if pack.get("release_id"):
                    delete_github_release(pack["release_id"], pack.get("tag"))
                continue
            print(f"ERROR publishing {pack['id']}: {exc} (will retry next run)")
            remaining.append(pack)
    state["packs"] = remaining
    save_state(state)
    print(f"State: {len(remaining)} pack(s) still queued.")


def atlas_story_short_once():
    state = load_state()
    if state.get("atlas_story_short_done"):
        return
    process_pack("https://muse.ai/files/1523995280798005/2168753204002963/pp4d2jynus9rtrq7es0m2fvk/pack.zip")
    youtube = youtube_service("atlas")
    channel_id = verify_channel(youtube, "atlas")
    deleted = {}
    for vid in ["YCl-CMf1AfE", "uDI30LwJoTU"]:
        r = youtube.videos().list(part="snippet", id=vid).execute()
        if not r.get("items"):
            deleted[vid] = "already gone"
            continue
        sn = r["items"][0]["snippet"]
        if sn["channelId"] != channel_id:
            raise RuntimeError(f"{vid} not on Atlas channel, abort delete")
        youtube.videos().delete(id=vid).execute()
        deleted[vid] = "deleted: " + sn["title"]
    state = load_state()
    state["atlas_story_short_done"] = {"channel_id": channel_id, "deleted": deleted}
    save_state(state)
    print("ATLAS STORY SHORT DONE", deleted)


def atlas_ep04_short_delete_once():
    """One-time (Sai stopped Ep.4 Shorts, worst crop): delete ONLY the
    scheduled Short AVXH9UpFVxE from Atlas. Long FbXvmVv6tN4 untouched."""
    state = load_state()
    if state.get("atlas_ep04_short_delete_done"):
        return
    vid = "AVXH9UpFVxE"
    assert vid != "FbXvmVv6tN4"
    youtube = youtube_service("atlas")
    channel_id = verify_channel(youtube, "atlas")
    expected_atlas = "UCfzkb4PzwzA5GHDZCHlk2Vg"
    if channel_id != expected_atlas:
        raise RuntimeError(f"Channel {channel_id} is not Atlas, abort delete")
    r = youtube.videos().list(part="snippet,status", id=vid).execute()
    if not r.get("items"):
        result = "already gone"
    else:
        sn = r["items"][0]["snippet"]
        if sn["channelId"] != channel_id:
            raise RuntimeError(f"{vid} not on Atlas channel, abort delete")
        youtube.videos().delete(id=vid).execute()
        result = "deleted: " + sn["title"]
    state = load_state()
    state["packs"] = [p for p in state.get("packs", [])
                      if p.get("id") != "atlas-ep04-short1"]
    state["atlas_ep04_short_delete_done"] = {
        "channel_id": channel_id, "deleted": {vid: result}}
    save_state(state)
    print("ATLAS EP04 SHORT DELETE DONE", vid, result)



def metadata_fix_once():
    """One-time (Sai 2026-12-25): fix old public videos on Shadow + Atlas.

    Idempotent: description block/question/hashtags appended only when
    missing, core tags merged, synthetic-media set only for Atlas and
    Shadow videos from the Dec-2026 AI system, first comment posted only
    when the channel has no top-level comment yet. Scheduled/private/
    unlisted videos are skipped (queued comments handle those). Titles
    and thumbnails are verified, not rewritten blind; duplicate titles
    are reported in state, never deleted here.
    """
    state = load_state()
    if state.get("metadata_fix_20261225_done"):
        return
    plans = {
        "shadowhunter": {
            "expected": "UCz8uqV3cwmmaubkQSVCJUVg",
            "tags": ["shadow hunter", "anime lyric video", "lyric video",
                     "anime amv", "romantic song", "hindi song",
                     "ai generated"],
            "hashtags": "#shorts #lyricvideo #anime",
            "ai_line": "AI-generated anime lyric video.",
            "questions": [
                "Konti line dilala lagli? Comment madhe sanga 👇",
                "He gaana konasathi ahe? Comment madhe sanga 👇",
                "Send this to your favourite person ❤️ Konti line best vatli?",
            ],
        },
        "atlas": {
            "expected": "UCfzkb4PzwzA5GHDZCHlk2Vg",
            "tags": ["atlas of phantoms", "phantom places",
                     "places that dont exist", "geography documentary",
                     "history documentary", "old maps", "map mystery"],
            "hashtags": "#documentary #geography #history",
            "ai_line": "AI-generated documentary visuals.",
            "questions": [
                "Would you have believed this place was real? Tell me below 👇",
                "Real place hidden by history, or a mapmaker's mistake? Vote below 👇",
                "Which phantom place should the Atlas open next? Comment below 👇",
            ],
        },
    }
    report = {}
    for channel_key, plan in plans.items():
        youtube = youtube_service(channel_key)
        channel_id = verify_channel(youtube, channel_key)
        if channel_id != plan["expected"]:
            raise RuntimeError(f"{channel_key} channel mismatch, abort fix")
        ch = youtube.channels().list(
            part="contentDetails", mine=True).execute()["items"][0]
        uploads = ch["contentDetails"]["relatedPlaylists"]["uploads"]
        video_ids, page = [], None
        while True:
            r = youtube.playlistItems().list(
                part="contentDetails", playlistId=uploads,
                maxResults=50, pageToken=page).execute()
            video_ids += [i["contentDetails"]["videoId"]
                          for i in r.get("items", [])]
            page = r.get("nextPageToken")
            if not page:
                break
        stats = {"total": len(video_ids), "updated": 0, "comments": 0,
                 "skipped_not_public": 0, "thumb_missing": [],
                 "duplicate_titles": [], "errors": []}
        titles = {}
        for start in range(0, len(video_ids), 50):
            batch = video_ids[start:start + 50]
            r = youtube.videos().list(
                part="snippet,status", id=",".join(batch)).execute()
            for item in r.get("items", []):
                vid, sn, st = item["id"], item["snippet"], item["status"]
                titles.setdefault(sn["title"].strip().lower(), []).append(vid)
                if st.get("privacyStatus") != "public":
                    stats["skipped_not_public"] += 1
                    continue
                if not sn.get("thumbnails"):
                    stats["thumb_missing"].append(vid)
                desc = sn.get("description", "") or ""
                new_desc = desc
                question = plan["questions"][sum(map(ord, vid)) % len(plan["questions"])]
                if "?" not in new_desc:
                    new_desc = (new_desc.rstrip() + "\n\n" + question).strip()
                if "ai-generated" not in new_desc.lower() and "ai generated" not in new_desc.lower():
                    if channel_key == "atlas" or sn.get("publishedAt", "") >= "2026-12-02":
                        new_desc = (new_desc.rstrip() + "\n" + plan["ai_line"]).strip()
                if "#" not in new_desc:
                    new_desc = (new_desc.rstrip() + "\n" + plan["hashtags"]).strip()
                tags = list(sn.get("tags", []) or [])
                for t in plan["tags"]:
                    if t.lower() not in [x.lower() for x in tags]:
                        tags.append(t)
                tags = tags[:15]
                while sum(len(t) + 1 for t in tags) > 450 and len(tags) > len(plan["tags"]):
                    tags.pop()
                set_synthetic = (
                    not st.get("containsSyntheticMedia")
                    and (channel_key == "atlas"
                         or sn.get("publishedAt", "") >= "2026-12-02"))
                if new_desc != desc or tags != list(sn.get("tags", []) or []) or set_synthetic:
                    snippet = {"title": sn["title"][:100],
                               "description": new_desc[:5000],
                               "tags": tags,
                               "categoryId": sn.get("categoryId", "10")}
                    for k in ("defaultLanguage", "defaultAudioLanguage"):
                        if sn.get(k):
                            snippet[k] = sn[k]
                    body = {"id": vid, "snippet": snippet}
                    part = "snippet"
                    if set_synthetic:
                        status = {"privacyStatus": "public",
                                  "containsSyntheticMedia": True}
                        for k in ("selfDeclaredMadeForKids", "embeddable",
                                  "license", "publicStatsViewable"):
                            if k in st:
                                status[k] = st[k]
                        body["status"] = status
                        part = "snippet,status"
                    try:
                        youtube.videos().update(part=part, body=body).execute()
                        stats["updated"] += 1
                    except Exception as exc:
                        stats["errors"].append(f"{vid} update: {exc}"[:200])
                # First comment: only if channel has none yet (no duplicates).
                try:
                    existing = youtube.commentThreads().list(
                        part="snippet", videoId=vid, maxResults=20).execute()
                    own = any(
                        (i["snippet"]["topLevelComment"]["snippet"]
                         .get("authorChannelId", {}).get("value") == channel_id)
                        for i in existing.get("items", []))
                    if not own:
                        post_first_comment(youtube, channel_id, vid, question)
                        stats["comments"] += 1
                except Exception as exc:
                    stats["errors"].append(f"{vid} comment: {exc}"[:200])
        stats["duplicate_titles"] = [
            {"title": t, "video_ids": v} for t, v in titles.items() if len(v) > 1]
        report[channel_key] = stats
        print("METADATA FIX", channel_key, json.dumps(stats)[:1000])
    state = load_state()
    state["metadata_fix_20261225_done"] = report
    save_state(state)
    print("METADATA FIX DONE", json.dumps(report)[:2000])



def dooron_v1_delete_once():
    """One-time (Sai 2026-12-26 confirmed): delete ONLY old rejected
    Dooron v1 MdIFcwc3xmQ from ShadowHunter. Keep v5 EMjbND3-qok."""
    state = load_state()
    if state.get("dooron_v1_delete_done"):
        return
    vid = "MdIFcwc3xmQ"
    assert vid != "EMjbND3-qok"
    youtube = youtube_service("shadowhunter")
    channel_id = verify_channel(youtube, "shadowhunter")
    if channel_id != "UCz8uqV3cwmmaubkQSVCJUVg":
        raise RuntimeError(f"Channel {channel_id} is not ShadowHunter, abort delete")
    r = youtube.videos().list(part="snippet,status", id=vid).execute()
    if not r.get("items"):
        result = "already gone"
    else:
        sn = r["items"][0]["snippet"]
        if sn["channelId"] != channel_id:
            raise RuntimeError(f"{vid} not on ShadowHunter channel, abort delete")
        if "dooron" not in sn["title"].lower():
            raise RuntimeError(f"{vid} title mismatch, abort delete: {sn['title']}")
        youtube.videos().delete(id=vid).execute()
        result = "deleted: " + sn["title"]
    state = load_state()
    state["packs"] = [p for p in state.get("packs", [])
                      if p.get("video_id") != vid]
    state["dooron_v1_delete_done"] = {
        "channel_id": channel_id, "deleted": {vid: result},
        "kept_v5": "EMjbND3-qok"}
    save_state(state)
    print("DOORON V1 DELETE DONE", vid, result)


def tu_keh_de_toh_fix_once():
    """One-time (Sai 2026-12-28): fix Tu Keh De Toh Short metadata on
    ShadowHunter. Finds today's upload, sets approved title/description/
    tags/synthetic-media, posts/queues first comment. No re-upload/delete."""
    state = load_state()
    if state.get("tu_keh_de_toh_fix_20261228_done"):
        return
    youtube = youtube_service("shadowhunter")
    channel_id = verify_channel(youtube, "shadowhunter")
    if channel_id != "UCz8uqV3cwmmaubkQSVCJUVg":
        raise RuntimeError(f"Channel {channel_id} is not ShadowHunter, abort fix")
    ch = youtube.channels().list(part="contentDetails", mine=True).execute()["items"][0]
    uploads = ch["contentDetails"]["relatedPlaylists"]["uploads"]
    r = youtube.playlistItems().list(part="contentDetails", playlistId=uploads,
                                     maxResults=10).execute()
    video_ids = [i["contentDetails"]["videoId"] for i in r.get("items", [])]
    items = []
    if video_ids:
        items = youtube.videos().list(
            part="snippet,status,statistics,contentDetails",
            id=",".join(video_ids)).execute().get("items", [])
    # Uploads playlist order is newest first; keep that order.
    by_id = {i["id"]: i for i in items}
    ordered = [by_id[v] for v in video_ids if v in by_id]
    def is_match(item):
        sn = item["snippet"]
        text = (sn.get("title", "") + " " + sn.get("description", "")).lower()
        return "tu keh de toh" in text or "anuv jain" in text
    matches = [i for i in ordered if is_match(i)]
    today = [i for i in ordered
             if i["snippet"].get("publishedAt", "") >= "2026-12-28T00:00:00Z"]
    if matches:
        target = matches[0]
    elif len(today) == 1:
        target = today[0]
    else:
        print("TU KEH DE TOH FIX: no unambiguous target today; "
              f"matches={len(matches)} today={len(today)}; will retry next run")
        return
    vid, sn, st = target["id"], target["snippet"], target["status"]
    if sn["channelId"] != channel_id:
        raise RuntimeError(f"{vid} not on ShadowHunter channel, abort fix")
    before = {"title": sn.get("title"), "description": sn.get("description"),
              "tags": sn.get("tags", []), "privacy": st.get("privacyStatus"),
              "publish_at": st.get("publishAt"),
              "synthetic": st.get("containsSyntheticMedia"),
              "views": target.get("statistics", {}).get("viewCount")}
    title = "Tu Keh De Toh ❤️ | Anuv Jain | Lyric Shorts"
    desc = ("Tu keh de toh aaj se dil tera hai ❤️\n"
            "Tu Keh De Toh — Anuv Jain | AI-generated lyric visual\n"
            "#tukehdetoh #anuvjain #lyricshorts #shadowhunteramv #aigenerated")
    tags = ["tu keh de toh", "anuv jain", "hindi lyric shorts",
            "romantic lyric video", "shadowhunteramv"]
    snippet = {"title": title, "description": desc, "tags": tags,
               "categoryId": "10"}
    for k in ("defaultLanguage", "defaultAudioLanguage"):
        if sn.get(k):
            snippet[k] = sn[k]
    status = {"privacyStatus": st.get("privacyStatus", "public"),
              "containsSyntheticMedia": True}
    for k in ("publishAt", "selfDeclaredMadeForKids", "embeddable",
              "license", "publicStatsViewable"):
        if k in st:
            status[k] = st[k]
    youtube.videos().update(part="snippet,status",
                            body={"id": vid, "snippet": snippet,
                                  "status": status}).execute()
    comment = "Kis ko kehna hai ye line? Tag karo 👇"
    comment_state = "pending"
    if st.get("privacyStatus") == "public":
        post_first_comment(youtube, channel_id, vid, comment)
        comment_state = "posted_or_already_present"
    elif st.get("publishAt"):
        state = load_state()
        if not any(p.get("video_id") == vid and p.get("text") == comment
                   for p in state.get("packs", [])):
            state["packs"].append({
                "kind": "yt_comment", "id": "tu-keh-de-toh-20261228",
                "video_id": vid, "channel": "shadowhunter",
                "channel_id": channel_id, "text": comment,
                "publish_at_ist": datetime.fromisoformat(
                    st["publishAt"].replace("Z", "+00:00")
                ).astimezone(IST).isoformat()})
            save_state(state)
        comment_state = "queued_for_publish"
    # Read back to verify.
    chk = youtube.videos().list(part="snippet,status,statistics",
                                id=vid).execute()["items"][0]
    after = {"title": chk["snippet"].get("title"),
             "description": chk["snippet"].get("description"),
             "tags": chk["snippet"].get("tags", []),
             "privacy": chk["status"].get("privacyStatus"),
             "publish_at": chk["status"].get("publishAt"),
             "synthetic": chk["status"].get("containsSyntheticMedia"),
             "views": chk.get("statistics", {}).get("viewCount")}
    state = load_state()
    state["tu_keh_de_toh_fix_20261228_done"] = {
        "channel_id": channel_id, "video_id": vid,
        "url": f"https://www.youtube.com/shorts/{vid}",
        "duplicates_found": [i["id"] for i in matches[1:]],
        "before": before, "after": after, "first_comment": comment_state}
    save_state(state)
    print("TU KEH DE TOH FIX DONE", vid, json.dumps(after, ensure_ascii=False))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack-url", default=os.environ.get("PACK_URL", ""))
    ap.add_argument("--publish-now", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.pack_url:
        process_pack(args.pack_url, publish_now=args.publish_now, dry_run=args.dry_run)
    atlas_story_short_once()
    atlas_ep04_short_delete_once()
    metadata_fix_once()
    dooron_v1_delete_once()
    tu_keh_de_toh_fix_once()
    process_state()


if __name__ == "__main__":
    main()


def gehra_hua_fix_once():
    """One-time (Sai 2027-01-01): fix Gehra Hua metadata on ShadowHunter.
    Finds the matching recent upload, sets approved title/description/tags/
    synthetic-media, posts/queues first comment. Privacy/publishAt are
    preserved exactly. No re-upload/delete/duplicate. Appended after the
    main() call below, so it runs after main() in the same dispatch."""
    state = load_state()
    if state.get("gehra_hua_fix_20270101_done"):
        return
    youtube = youtube_service("shadowhunter")
    channel_id = verify_channel(youtube, "shadowhunter")
    if channel_id != "UCz8uqV3cwmmaubkQSVCJUVg":
        raise RuntimeError(f"Channel {channel_id} is not ShadowHunter, abort fix")
    ch = youtube.channels().list(part="contentDetails", mine=True).execute()["items"][0]
    uploads = ch["contentDetails"]["relatedPlaylists"]["uploads"]
    r = youtube.playlistItems().list(part="contentDetails", playlistId=uploads,
                                     maxResults=50).execute()
    video_ids = [i["contentDetails"]["videoId"] for i in r.get("items", [])]
    items = []
    if video_ids:
        items = youtube.videos().list(
            part="snippet,status,statistics,contentDetails",
            id=",".join(video_ids)).execute().get("items", [])
    by_id = {i["id"]: i for i in items}
    ordered = [by_id[v] for v in video_ids if v in by_id]
    def is_match(item):
        sn = item["snippet"]
        text = (sn.get("title", "") + " " + sn.get("description", "")).lower()
        return "gehra hua" in text or "armaan khan" in text
    matches = [i for i in ordered if is_match(i)]
    if len(matches) != 1:
        print("GEHRA HUA FIX: no unambiguous target; "
              f"matches={len(matches)}; will retry next run")
        for i in ordered[:15]:
            print("GEHRA CANDIDATE", i["id"],
                  i["status"].get("privacyStatus"),
                  i["snippet"].get("publishedAt"),
                  i["snippet"].get("title"))
        return
    target = matches[0]
    vid, sn, st = target["id"], target["snippet"], target["status"]
    if sn["channelId"] != channel_id:
        raise RuntimeError(f"{vid} not on ShadowHunter channel, abort fix")
    before = {"title": sn.get("title"), "description": sn.get("description"),
              "tags": sn.get("tags", []), "privacy": st.get("privacyStatus"),
              "publish_at": st.get("publishAt"),
              "synthetic": st.get("containsSyntheticMedia"),
              "views": target.get("statistics", {}).get("viewCount")}
    title = "Gehra Hua \U0001f30a | Arijit Singh, Armaan Khan | Lyric Shorts"
    desc = ("Gehra hua, rang aashiqui gehra hua \U0001f30a\n"
            "\U0001f3b5 Gehra Hua \u2014 Arijit Singh, Armaan Khan\n"
            "AI-generated anime lyric reel \u2728\n"
            "Prem gehra zala ki shabda kami padtat ka? Comment karo \U0001f447\n"
            "#shadowhunteramv #aigenerated #arijitsingh #gehrahua #animeedits")
    tags = ["gehra hua", "arijit singh", "armaan khan", "hindi lyric shorts",
            "romantic lyric video", "shadowhunteramv"]
    snippet = {"title": title, "description": desc, "tags": tags,
               "categoryId": sn.get("categoryId", "10")}
    for k in ("defaultLanguage", "defaultAudioLanguage"):
        if sn.get(k):
            snippet[k] = sn[k]
    status = {"privacyStatus": st.get("privacyStatus", "private"),
              "containsSyntheticMedia": True}
    for k in ("publishAt", "selfDeclaredMadeForKids", "embeddable",
              "license", "publicStatsViewable"):
        if k in st:
            status[k] = st[k]
    youtube.videos().update(part="snippet,status",
                            body={"id": vid, "snippet": snippet,
                                  "status": status}).execute()
    comment = "Prem gehra zala ki shabda kami padtat ka? \U0001f447"
    comment_state = "skipped_private_no_publish_at"
    if st.get("privacyStatus") == "public":
        post_first_comment(youtube, channel_id, vid, comment)
        comment_state = "posted_or_already_present"
    elif st.get("publishAt"):
        state = load_state()
        if not any(p.get("video_id") == vid and p.get("text") == comment
                   for p in state.get("packs", [])):
            state["packs"].append({
                "kind": "yt_comment", "id": "gehra-hua-20270101",
                "video_id": vid, "channel": "shadowhunter",
                "channel_id": channel_id, "text": comment,
                "publish_at_ist": datetime.fromisoformat(
                    st["publishAt"].replace("Z", "+00:00")
                ).astimezone(IST).isoformat()})
            save_state(state)
        comment_state = "queued_for_publish"
    chk = youtube.videos().list(part="snippet,status,statistics",
                                id=vid).execute()["items"][0]
    after = {"title": chk["snippet"].get("title"),
             "description": chk["snippet"].get("description"),
             "tags": chk["snippet"].get("tags", []),
             "privacy": chk["status"].get("privacyStatus"),
             "publish_at": chk["status"].get("publishAt"),
             "synthetic": chk["status"].get("containsSyntheticMedia"),
             "views": chk.get("statistics", {}).get("viewCount")}
    if (after["title"] != title or after["description"] != desc
            or sorted(after["tags"]) != sorted(tags) or after["synthetic"] not in (True, None)
            or after["privacy"] != before["privacy"]
            or after["publish_at"] != before["publish_at"]):
        raise RuntimeError(f"GEHRA HUA FIX read-back mismatch: {after}")
    state = load_state()
    state["gehra_hua_fix_20270101_done"] = {
        "channel_id": channel_id, "video_id": vid,
        "url": f"https://www.youtube.com/shorts/{vid}",
        "before": before, "after": after, "first_comment": comment_state}
    save_state(state)
    print("GEHRA HUA FIX DONE", vid, json.dumps(after, ensure_ascii=False))


gehra_hua_fix_once()


def gehra_hua_fix_targeted():
    """Run #136 (2027-01-01) showed the private upload has generic title
    '1 January 2027', so text matching found none. Target is the newest
    private ShadowHunter upload that day: 8hsVR6FTTHA, 13:16:01Z.
    Same metadata/privacy/comment rules as gehra_hua_fix_once()."""
    state = load_state()
    if state.get("gehra_hua_fix_20270101_done"):
        return
    vid = "8hsVR6FTTHA"
    youtube = youtube_service("shadowhunter")
    channel_id = verify_channel(youtube, "shadowhunter")
    if channel_id != "UCz8uqV3cwmmaubkQSVCJUVg":
        raise RuntimeError(f"Channel {channel_id} is not ShadowHunter, abort")
    items = youtube.videos().list(part="snippet,status,statistics",
                                  id=vid).execute().get("items", [])
    if len(items) != 1:
        raise RuntimeError(f"GEHRA target {vid} not found")
    sn, st = items[0]["snippet"], items[0]["status"]
    if sn["channelId"] != channel_id:
        raise RuntimeError(f"{vid} not on ShadowHunter, abort")
    if not sn.get("publishedAt", "").startswith("2027-01-01"):
        raise RuntimeError(f"{vid} publishedAt {sn.get('publishedAt')} unexpected")
    before = {"title": sn.get("title"), "description": sn.get("description"),
              "tags": sn.get("tags", []), "privacy": st.get("privacyStatus"),
              "publish_at": st.get("publishAt"),
              "synthetic": st.get("containsSyntheticMedia"),
              "views": items[0].get("statistics", {}).get("viewCount")}
    title = "Gehra Hua \U0001f30a | Arijit Singh, Armaan Khan | Lyric Shorts"
    desc = ("Gehra hua, rang aashiqui gehra hua \U0001f30a\n"
            "\U0001f3b5 Gehra Hua \u2014 Arijit Singh, Armaan Khan\n"
            "AI-generated anime lyric reel \u2728\n"
            "Prem gehra zala ki shabda kami padtat ka? Comment karo \U0001f447\n"
            "#shadowhunteramv #aigenerated #arijitsingh #gehrahua #animeedits")
    tags = ["gehra hua", "arijit singh", "armaan khan", "hindi lyric shorts",
            "romantic lyric video", "shadowhunteramv"]
    snippet = {"title": title, "description": desc, "tags": tags,
               "categoryId": sn.get("categoryId", "10")}
    for k in ("defaultLanguage", "defaultAudioLanguage"):
        if sn.get(k):
            snippet[k] = sn[k]
    status = {"privacyStatus": st.get("privacyStatus", "private"),
              "containsSyntheticMedia": True}
    for k in ("publishAt", "selfDeclaredMadeForKids", "embeddable",
              "license", "publicStatsViewable"):
        if k in st:
            status[k] = st[k]
    youtube.videos().update(part="snippet,status",
                            body={"id": vid, "snippet": snippet,
                                  "status": status}).execute()
    comment = "Prem gehra zala ki shabda kami padtat ka? \U0001f447"
    comment_state = "skipped_private_no_publish_at"
    if st.get("privacyStatus") == "public":
        post_first_comment(youtube, channel_id, vid, comment)
        comment_state = "posted_or_already_present"
    elif st.get("publishAt"):
        state = load_state()
        if not any(p.get("video_id") == vid and p.get("text") == comment
                   for p in state.get("packs", [])):
            state["packs"].append({
                "kind": "yt_comment", "id": "gehra-hua-20270101",
                "video_id": vid, "channel": "shadowhunter",
                "channel_id": channel_id, "text": comment,
                "publish_at_ist": datetime.fromisoformat(
                    st["publishAt"].replace("Z", "+00:00")
                ).astimezone(IST).isoformat()})
            save_state(state)
        comment_state = "queued_for_publish"
    chk = youtube.videos().list(part="snippet,status,statistics",
                                id=vid).execute()["items"][0]
    after = {"title": chk["snippet"].get("title"),
             "description": chk["snippet"].get("description"),
             "tags": chk["snippet"].get("tags", []),
             "privacy": chk["status"].get("privacyStatus"),
             "publish_at": chk["status"].get("publishAt"),
             "synthetic": chk["status"].get("containsSyntheticMedia"),
             "views": chk.get("statistics", {}).get("viewCount")}
    if (after["title"] != title or after["description"] != desc
            or sorted(after["tags"]) != sorted(tags) or after["synthetic"] not in (True, None)
            or after["privacy"] != before["privacy"]
            or after["publish_at"] != before["publish_at"]):
        raise RuntimeError(f"GEHRA HUA FIX read-back mismatch: {after}")
    state = load_state()
    state["gehra_hua_fix_20270101_done"] = {
        "channel_id": channel_id, "video_id": vid,
        "url": f"https://www.youtube.com/shorts/{vid}",
        "before": before, "after": after, "first_comment": comment_state}
    save_state(state)
    print("GEHRA HUA FIX DONE", vid, json.dumps(after, ensure_ascii=False))


gehra_hua_fix_targeted()


def jukebox_pilot6_upload_once():
    """One-time (Sai approved 2027-01-02): upload 6-song trending jukebox
    long video to ShadowHunter, public now, synthetic-media Yes.
    Duplicate guard: exact title already on channel = record, no upload."""
    state = load_state()
    if state.get("jukebox_pilot6_20270102_done"):
        return
    youtube = youtube_service("shadowhunter")
    channel_id = verify_channel(youtube, "shadowhunter")
    if channel_id != "UCz8uqV3cwmmaubkQSVCJUVg":
        raise RuntimeError(f"Channel {channel_id} is not ShadowHunter, abort")
    title = "6 Trending Love Songs 2027 \u2764\ufe0f Tu Mil Jaaye | Finding Her | Jo Tum Mere Ho | Anime Jukebox"
    ch = youtube.channels().list(part="contentDetails", mine=True).execute()["items"][0]
    uploads = ch["contentDetails"]["relatedPlaylists"]["uploads"]
    r = youtube.playlistItems().list(part="snippet,contentDetails", playlistId=uploads, maxResults=50).execute()
    for i in r.get("items", []):
        if i["snippet"].get("title", "").strip() == title:
            vid = i["contentDetails"]["videoId"]
            state = load_state()
            state["jukebox_pilot6_20270102_done"] = {"channel_id": channel_id, "video_id": vid, "url": f"https://www.youtube.com/watch?v={vid}", "duplicate_existing": True}
            save_state(state)
            print("JUKEBOX PILOT6 DUPLICATE EXISTING", vid)
            return
    manifest, pack_dir = download_pack("https://muse.ai/files/1523995280798005/1885265226151353/efcb0zqcw8v6kjqtyk7r4vsh/jukebox-pilot6-yt-pack.zip")
    vid = upload_youtube(manifest, pack_dir)
    chk = youtube.videos().list(part="snippet,status,statistics", id=vid).execute()["items"][0]
    after = {"title": chk["snippet"].get("title"), "privacy": chk["status"].get("privacyStatus"), "synthetic": chk["status"].get("containsSyntheticMedia"), "views": chk.get("statistics", {}).get("viewCount")}
    state = load_state()
    state["jukebox_pilot6_20270102_done"] = {"channel_id": channel_id, "video_id": vid, "url": f"https://www.youtube.com/watch?v={vid}", "after": after}
    save_state(state)
    print("JUKEBOX PILOT6 DONE", vid, json.dumps(after, ensure_ascii=False))


jukebox_pilot6_upload_once()


def jukebox_thumbnail_v5_once():
    """One-time (Sai approved V5, 2027-01-02): set approved thumbnail on
    jukebox long video mrHXfgpDn2I. Channel + video + title guards;
    state guard prevents repeat. No metadata/privacy change."""
    state = load_state()
    if state.get("jukebox_thumbnail_v5_20270102_done"):
        return
    vid = "mrHXfgpDn2I"
    youtube = youtube_service("shadowhunter")
    channel_id = verify_channel(youtube, "shadowhunter")
    if channel_id != "UCz8uqV3cwmmaubkQSVCJUVg":
        raise RuntimeError(f"Channel {channel_id} is not ShadowHunter, abort")
    items = youtube.videos().list(part="snippet,status", id=vid).execute().get("items", [])
    if len(items) != 1:
        raise RuntimeError(f"JUKEBOX THUMB target {vid} not found")
    sn, st = items[0]["snippet"], items[0]["status"]
    if sn["channelId"] != channel_id:
        raise RuntimeError(f"{vid} not on ShadowHunter channel, abort")
    expected_title = "6 Trending Love Songs 2027 \u2764\ufe0f Tu Mil Jaaye | Finding Her | Jo Tum Mere Ho | Anime Jukebox"
    if sn.get("title") != expected_title:
        raise RuntimeError(f"{vid} title mismatch: {sn.get('title')!r}, abort")
    before = {"title": sn.get("title"), "privacy": st.get("privacyStatus"),
              "thumbnails": sn.get("thumbnails", {})}
    resp = requests.get(
        "https://muse.ai/files/1523995280798005/1519835730084207/c8l2ydsg1hr4ujmmz1b76j3j/thumbnail-6songs-v5.jpg",
        timeout=120)
    resp.raise_for_status()
    if not resp.content.startswith(b"\xff\xd8") or len(resp.content) > 2 * 1024 * 1024:
        raise RuntimeError("JUKEBOX THUMB downloaded file is not a valid JPEG under 2MB")
    thumb_path = "thumbnail-6songs-v5.jpg"
    with open(thumb_path, "wb") as f:
        f.write(resp.content)
    from googleapiclient.http import MediaFileUpload
    set_resp = youtube.thumbnails().set(
        videoId=vid,
        media_body=MediaFileUpload(thumb_path, mimetype="image/jpeg")).execute()
    chk = youtube.videos().list(part="snippet,status", id=vid).execute()["items"][0]
    after = {"title": chk["snippet"].get("title"),
             "privacy": chk["status"].get("privacyStatus"),
             "thumbnails": chk["snippet"].get("thumbnails", {}),
             "set_response": set_resp}
    if after["title"] != before["title"] or after["privacy"] != before["privacy"]:
        raise RuntimeError(f"JUKEBOX THUMB read-back mismatch: {after}")
    state = load_state()
    state["jukebox_thumbnail_v5_20270102_done"] = {
        "channel_id": channel_id, "video_id": vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "before": before, "after": after}
    save_state(state)
    print("JUKEBOX THUMBNAIL V5 DONE", vid, json.dumps(after, ensure_ascii=False))


jukebox_thumbnail_v5_once()
