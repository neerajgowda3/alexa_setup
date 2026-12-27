# Alexa YouTube Playlist Relay

Play **all your YouTube / YouTube Music playlists** directly on your **Amazon Echo** over Wi-Fi (**no Bluetooth**, **no Spotify/Soundiiz dependency**).

- **Syncs once daily at 11:00 PM IST (`23:00 Asia/Kolkata`)** — no 60-second polling!
- **Multiple playlists supported** — add/remove playlists right from the web dashboard (e.g., `saturday`, `monday`, `workout`, `evening`).
- **Instant morning routines** — plays straight from the 11:00 PM cache and transitions song-by-song seamlessly via Alexa `AudioPlayer`.
- **Auto-skips removed/unavailable videos** (copyright takedowns, deleted or private tracks).

---

## Step 1: Make Sure Playlists Are Public or Unlisted
Each YouTube / YouTube Music playlist must be **Public** or **Unlisted** (unless you configure `YT_COOKIES_B64`).

---

## Step 2: Check That It Works (Before Touching Alexa)
1. Double-click **`start.bat`** (runs on `http://localhost:8000`).
2. Open **`http://localhost:8000`** in your browser:
   - You'll see **Daily Sync Schedule: Daily at 23:00 (Asia/Kolkata)**, **Last Sync**, and **Next Scheduled Sync**.
   - Click **+ Add Playlist** to add your other playlists (give each a short spoken name like `monday`, `friday`, `morning`).
   - Click **Test** next to any song to hear it play directly through the relay proxy.
   - Click **Check Alexa** next to any playlist to see the exact `AudioPlayer.Play` JSON Alexa will receive.

*(For 24/7 playback with your PC turned off, deploy this folder to **Render / Railway / Fly.io** using the included `Dockerfile` + `render.yaml`.)*

---

## Step 3: One-Time Setup in Amazon Developer Console
*(Stays private in Development Mode — no certification needed, works immediately on your Echo speakers.)*

1. Go to the [Amazon Developer Alexa Console](https://developer.amazon.com/alexa/console/ask) and sign in with the **same Amazon account** as your Echo.
2. Click **Create Skill**:
   - **Name:** `My YouTube Playlist`
   - **Primary Locale:** `English (IN)` (or your Echo's language)
   - **Experience:** `Other` → **Custom**
   - **Hosting:** **Provision your own**
   - Choose **Start from Scratch** → **Create Skill**.
3. **Interaction Model → JSON Editor:**
   - Paste the full contents of `alexa/interaction_model.json` → **Save Model**.
4. **Interfaces:**
   - Turn **Audio Player** → **ON** → **Save Interfaces**.
5. **Endpoint:**
   - Choose **HTTPS**.
   - Under **Default Region**, enter: `https://YOUR-SERVER-DOMAIN/alexa`
   - SSL certificate option: **`My development endpoint is a sub-domain of a domain that has a wildcard certificate from a certificate authority`**.
   - Copy **Your Skill ID** (`amzn1.ask.skill....`) into `ALEXA_SKILL_ID` in your server's env vars.
   - Click **Save Endpoints**.
6. Click **Build Skill** (top bar) and wait until it succeeds.
7. Open the **Test** tab → switch **"Skill testing is enabled in:"** to **`Development`**.

---

## Step 4: Set Up Your Daily Alexa Routines
1. Open the **Alexa app** on your phone → **More** → **Routines** → **`+`**.
2. **When this happens:** **Schedule** → pick the day(s) & time (e.g., Saturdays at 7:00 AM).
3. **Add action:** **Custom** *(make it the last action in the routine)*:
   - Default playlist (`saturday`):
     ```text
     open my youtube playlist
     ```
   - Any other playlist you added (e.g., `monday`, `morning`, `workout`):
     ```text
     ask my youtube playlist to play monday playlist
     ```
   *(The web dashboard shows the exact copy-paste command next to every playlist!)*
4. **From:** choose your Echo device → **Save**.

---

## Voice Commands Anytime
- *"Alexa, open my youtube playlist"* — plays your default playlist
- *"Alexa, ask my youtube playlist to play monday playlist"* — plays any named playlist
- *"Alexa, ask my youtube playlist to refresh playlist"* — forces an immediate sync outside 11 PM
- *"Alexa, ask my youtube playlist to play the latest song"*
- *"Alexa, next"* / *"previous"* / *"pause"* / *"resume"* / *"shuffle on"* / *"loop on"*
