# Phone-only setup (30–40 min, once, no card anywhere)

Every service here is free with no payment method: GitHub (public
repo Actions), Google YouTube API, Meta Instagram API. Instagram
video staging uses a temporary GitHub Release in your own repo,
auto-deleted after publish — no storage account, no card.

Everything below is done in your phone browser. Muse guides you
live in chat — say "guide me" and do one step at a time. Never paste
any token or secret into chat; secrets go only into GitHub's
Secrets screen.

## Step 1 — GitHub (10 min)

1. github.com → Sign up (free). Install the GitHub app too.
2. New repository → name `sai-autopost` → **Public** (public repos
   get free, uncapped Actions minutes; the repo holds no secrets).
3. Upload the pack files: repo → Add file → Upload files → pick
   `autopost.py`, `requirements.txt`, `state.json`, and the
   workflow file. The workflow must land at
   `.github/workflows/autopost.yml` — easiest: Add file → Create
   new file → type the path `.github/workflows/autopost.yml` →
   paste the file content Muse sends you.
4. Repo → Settings → Actions → General → Workflow permissions →
   **Read and write permissions** (lets the bot save queue state).

## Step 2 — Google Cloud + YouTube tokens (15 min)

Use Chrome with "Desktop site" on for console pages.

1. console.cloud.google.com → create project `sai-autopost`.
2. APIs & Services → Library → enable **YouTube Data API v3**.
3. Google Auth Platform → Audience → User type External →
   **Publish app to Production**. (Testing mode kills refresh
   tokens every 7 days; production unverified is fine for your
   own channels, up to 100 users.)
4. Data Access → add scopes:
   `https://www.googleapis.com/auth/youtube.upload` and
   `https://www.googleapis.com/auth/youtube.force-ssl`.
5. Clients → Create client → **Web application** → Authorized
   redirect URI: `https://developers.google.com/oauthplayground`
   → copy Client ID + Client Secret.
6. Open developers.google.com/oauthplayground:
   - Gear icon → tick **Use your own OAuth credentials** → paste
     Client ID + Secret. Access type: Offline.
   - Step 1: enter both YouTube scopes → Authorize APIs →
     sign in as **ShadowHunter072's Google account** → Allow
     (Advanced → Go to app if warned).
   - Step 2: Exchange authorization code for tokens → copy the
     **Refresh token**.
   - Repeat the authorize step signed in as the **Atlas secondary
     account** → second refresh token.
7. GitHub repo → Settings → Secrets and variables → Actions →
   add: `YT_CLIENT_ID`, `YT_CLIENT_SECRET`,
   `YT_REFRESH_SHADOWHUNTER`, `YT_REFRESH_ATLAS`,
   `EXPECTED_ATLAS_ID` = `UCfzkb4PzwzA5GHDZCHlk2Vg`,
   `EXPECTED_SHADOWHUNTER_ID` = your channel ID (YouTube Studio
   app → Settings → Channel → Advanced settings).

## Step 3 — Instagram token (10 min)

1. Confirm @shadowhunter.amv is Creator/Business (Instagram app →
   Settings → Account type and tools).
2. developers.facebook.com → My Apps → Create App → add the
   **Instagram** product → Instagram API with Instagram Login.
3. Add your Instagram account, generate a token with
   `instagram_business_basic` + `instagram_business_content_publish`.
4. Note your Instagram user ID from the dashboard.
5. GitHub Secrets: `IG_TOKEN`, `IG_USER_ID`.
   Token lasts ~60 days — set a monthly phone reminder to
   regenerate it in the Meta dashboard and update the secret
   (2 minutes).

## Step 4 — Test (5 min)

1. Muse sends a test pack (private YouTube, Instagram disabled).
2. GitHub app → Actions → Autopost → Run workflow → paste link.
3. Watch it go green; check the private video in YouTube Studio.
4. Then one real pack at a slot. From here: 3 taps per video.

## Daily use

1. Muse sends the pack link in chat. Tap → Copy link.
2. GitHub app → Actions → Autopost → Run workflow → paste → Run.
3. Done. Optional after publish: pin the YouTube comment
   (1 tap), flip the Instagram AI label if needed (1 tap).

## If something fails

- Red run in Actions → open it, the log names the exact error
  (missing secret, expired token, channel mismatch).
- Instagram token expired → regenerate in Meta dashboard, update
  `IG_TOKEN` secret.
- YouTube token error → redo Step 2.6 for that channel.
- A missed Instagram slot → open Actions and Run workflow with
  "Publish Instagram immediately" ticked; queued packs publish.
- Schedules pause if the repo is inactive for 60 days — your
  regular runs count as activity, so this won't bite.
