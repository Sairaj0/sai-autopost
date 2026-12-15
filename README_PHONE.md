# Phone Edition — max 3 taps per video, no PC needed

You asked: no PC, everything on phone — is it 1 tap or max 3 taps?
**Answer: 3 taps per video after a one-time setup.** Here is the
exact flow.

## Your 3 taps (per video)

1. **Tap** the pack link Muse sends in chat → Copy link.
2. **Tap** open the GitHub app → your repo → Actions → Autopost.
3. **Tap** "Run workflow", paste the link, tap Run. Done.

Everything after that is automatic:
- **YouTube** uploads immediately and YouTube itself publishes at
  your exact slot (12:30 / 19:30 IST, or Atlas times) — exact to
  the minute, even with your phone off and internet off.
- **Instagram** publishes at your slot from the cloud runner —
  typically within a few minutes of the slot. Your phone does not
  need to be on.

Optional 1-tap extras after publish (your choice, not required):
- Pin the first YouTube comment in Studio (the API cannot pin).
- Flip Instagram's AI label if it doesn't show.
- For a lyric Reel where you want the 1% library-music reach
  trick: skip API posting for that Reel and do the in-app 3 taps
  instead (Muse puts the track name + start time in the pack).
  YouTube still automates fully.

## Where the "computer" lives

GitHub Actions — free cloud computers attached to **your** GitHub
account. On a public repository, standard runners are free with no
minute cap. Your tokens sit in GitHub Secrets (encrypted, only your
account can use them, Muse never sees them). The repo itself holds
only code and a small state file — no secrets, no videos.

Honest timing note: GitHub's scheduled runs can start a few minutes
late under load. The workflow works around this two ways: when you
run it, it stays awake and publishes Instagram itself at the slot
when the slot is within 5 hours; for later slots, scheduled checks
run every 10 minutes around your slot windows. Expect Instagram
within ~5 minutes of slot, rarely a bit more. YouTube is always
exact because YouTube does the scheduling.

## One-time setup (about 30–40 minutes, all on your phone, no card)

Done once, in your phone browser, with Muse guiding you live in
chat step by step (say "guide me" and we do it together):

1. Create a free GitHub account + repository, upload these files.
2. Create your free Google Cloud project + OAuth client
   (publish consent to Production so tokens don't expire in 7 days).
3. Use Google's OAuth Playground twice (ShadowHunter login, Atlas
   login) to mint two refresh tokens → paste into GitHub Secrets.
4. Create your Meta app token for Instagram → GitHub Secret.
5. One test run with a private test video.
   (Instagram video staging uses a temporary GitHub Release in
   your own repo — no storage account, no card.)

After that: 3 taps per video, forever, ₹0.

## Alternatives if you dislike GitHub

- **Termux (phone as the computer):** install Termux, run the
  original pack on your phone, one-tap home-screen widget to post.
  Setup ~20 min. Catch: your phone must be on and online at the
  Instagram slot (your slots are daytime, so this mostly works).
- **Buffer app (no setup, more taps):** connect Instagram +
  YouTube Shorts in the Buffer app; per video ~4–6 taps
  (pick video, paste caption, schedule). No Atlas long-form.
  Buffer holds your tokens (official OAuth, revocable) — a company
  you trust instead of your own cloud runner.

**Recommendation:** GitHub autopilot. It is the only phone option
that is truly 3 taps, posts while your phone is off, and keeps
every token under your own accounts.
