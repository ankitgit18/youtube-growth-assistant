# Google Cloud, YouTube Data API v3 and OAuth setup

You need two credentials:

| Credential | Used for | Where it goes |
|---|---|---|
| **API key** | Read-only discovery (`search.list`, `videos.list`, `channels.list`) | `YOUTUBE_API_KEY` in `.env` |
| **OAuth 2.0 client (Desktop app)** | Acting *as* your channel: publishing approved comments, reading your own comment threads | `secrets/client_secret.json` |

Both are free. Neither is ever committed: `.env` and `secrets/` are in `.gitignore`.

> Google renames Cloud Console menus from time to time. Older guides call the OAuth pages "APIs & Services →
> OAuth consent screen"; newer consoles show them as **Google Auth Platform** (Branding, Audience, Clients,
> Data Access). The steps are the same.

## 1. Create a project

1. Open <https://console.cloud.google.com/> and sign in with the Google account that owns (or manages) your channels.
2. Project picker → **New project** → name it e.g. `youtube-growth-assistant` → **Create** and select it.

## 2. Enable the YouTube Data API v3

1. **APIs & Services → Library**.
2. Search **YouTube Data API v3** → **Enable**.

## 3. Create an API key (discovery)

1. **APIs & Services → Credentials → Create credentials → API key**.
2. Click the new key → **Edit**:
   * *API restrictions* → **Restrict key** → select only **YouTube Data API v3**.
   * *Application restrictions*: for a home PC, "None" is acceptable with the API restriction above; "IP addresses"
     is stricter if you have a static IP.
3. Copy the key into `.env`:

   ```ini
   YOUTUBE_API_KEY=AIza...your-key...
   ```

If you leave `YOUTUBE_API_KEY` empty, discovery falls back to the channel's OAuth token — it works, but the
API key keeps read traffic separate from your channel identity.

## 4. Configure the OAuth consent screen

1. **Google Auth Platform → Branding** (or *OAuth consent screen*): app name (e.g. "YouTube Growth Assistant"),
   your support email, developer contact email. Save.
2. **Audience**: User type **External** (unless you have a Google Workspace org and all channel owners are in it).
   Leave the publishing status as **Testing**.
3. **Test users → Add users**: add every Google account that owns or manages one of your channels
   (Brand Account channels are authorised through the Google account that manages them).
4. **Data Access → Add or remove scopes** → add
   `https://www.googleapis.com/auth/youtube.force-ssl` ("See, edit, and permanently delete your YouTube videos,
   ratings, comments and captions"). This is the single scope the app requests; it is required by
   `commentThreads.insert`.

### Testing vs. production

* In **Testing** mode only listed test users can authorise, and Google shows an "unverified app" warning
  (click *Continue*) — fine for personal use.
* **Refresh tokens issued to External apps in Testing mode expire after 7 days.** When that happens the app reports
  `AuthRequiredError: Token refresh failed` and you simply run `python -m ytga auth <slug>` again.
* To avoid weekly re-authorisation, publish the app (**Audience → Publish app**). Because `youtube.force-ssl` is a
  sensitive scope, Google will ask for verification before removing the warning screen for other users.

## 5. Create the OAuth client (Desktop app)

1. **Google Auth Platform → Clients** (or *Credentials → Create credentials → OAuth client ID*).
2. Application type: **Desktop app**, name it e.g. "ytga-desktop" → **Create**.
3. **Download JSON** and save it as `secrets/client_secret.json` in the project folder
   (or point `GOOGLE_OAUTH_CLIENT_SECRETS` in `.env` to wherever you keep it).

The desktop flow uses a temporary `http://localhost:<random-port>` redirect, which Desktop clients allow by
default — no redirect URI configuration is needed.

## 6. Authorise each channel

Each channel gets its **own** token, stored separately from the channel configuration:

```powershell
python -m ytga auth beyond-your-screen
python -m ytga auth culture-of-india
```

A browser opens. Sign in, and **when Google asks which account or channel to use, pick the matching YouTube
channel** (Brand Accounts appear as separate choices). After consent the tool:

1. stores the token in `secrets/tokens/<slug>.json` (owner-only permissions) — or in Windows Credential Manager when
   `YTGA_TOKEN_BACKEND=keyring` and `pip install keyring`;
2. calls `channels.list(mine=true)` and records the YouTube channel ID on the channel;
3. on every later publish, re-checks that the token still belongs to that channel and refuses to post if not
   (`channelMismatch`).

Check or reset a token:

```powershell
python -m ytga whoami culture-of-india
python -m ytga revoke culture-of-india     # deletes the local token
```

To revoke Google-side access too, visit <https://myaccount.google.com/permissions>.

Access tokens expire after about an hour; they are refreshed automatically with the stored refresh token and the
refreshed token is saved back.

## 7. Quota

New projects get **10,000 units/day**, reset at midnight Pacific Time. Costs used by this app:

| Call | Units | Used by |
|---|---|---|
| `search.list` | 100 per page | discovery, insights |
| `videos.list` | 1 per 50 videos | discovery enrichment, publish pre-check |
| `channels.list`, `playlistItems.list`, `commentThreads.list` | 1 | identity check, own uploads, metrics |
| `commentThreads.insert` | 50 | publishing |

The app budgets every call before making it (`api_quota_usage` table), stops discovery when the budget is spent,
and keeps `YTGA_QUOTA_RESERVE_FOR_PUBLISHING` units (default 1,000) available for human-approved publishing.
Check usage with `python -m ytga quota` or on the dashboard. The real figures are also under
**APIs & Services → YouTube Data API v3 → Quotas**.

A typical day — 10 keywords per channel for 2 channels — costs about 2,000 units for discovery plus 50 per comment.
Higher quotas require Google's YouTube API Services audit / quota extension form.

## 8. Policies

Use of the API is governed by the
[YouTube API Services Terms of Service](https://developers.google.com/youtube/terms/api-services-terms-of-service)
and [Developer Policies](https://developers.google.com/youtube/terms/developer-policies), and comments must follow the
[YouTube Community Guidelines on spam](https://support.google.com/youtube/answer/2801973). This tool is built
around those rules: every comment is reviewed and published by a person, one at a time, with per-channel daily caps,
spacing, one comment per video, no automatic link insertion and no scheduled publishing. Keep the limits
conservative; YouTube may hold, hide or remove comments it considers spammy and can restrict accounts that behave
like bots.
