# Local installation on Windows

Tested with Windows 10/11, Python 3.11–3.13, PowerShell.

## 1. Install Python

1. Download Python 3.11 or newer from <https://www.python.org/downloads/windows/>.
2. In the installer tick **"Add python.exe to PATH"**, then *Install Now*.
3. Open a new **PowerShell** window and check:

   ```powershell
   python --version     # Python 3.11.x or newer
   ```

## 2. Get the project

```powershell
cd $HOME\Documents
git clone <your-repo-url> youtube-growth-assistant     # or unzip the project folder here
cd youtube-growth-assistant
```

## 3. Create a virtual environment and install dependencies

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

If PowerShell refuses to run the activation script ("running scripts is disabled"), run once:

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

(or use `.\.venv\Scripts\activate.bat` from `cmd.exe`).

## 4. Initialise configuration and database

```powershell
python -m ytga init
```

This creates (all git-ignored):

* `.env` — copy of `.env.example`; open it in Notepad and set `YOUTUBE_API_KEY`
* `config\channels.yaml` — your channels, topics, campaigns and keywords (edit freely)
* `data\ytga.db` — the SQLite database
* `secrets\tokens\` — where OAuth tokens will be stored

Follow [GOOGLE_CLOUD_SETUP.md](GOOGLE_CLOUD_SETUP.md) to create the API key and OAuth client, and save the client
file as `secrets\client_secret.json`.

After editing `config\channels.yaml`, load it with:

```powershell
python -m ytga sync-channels
```

## 5. Authorise your channels (needed for publishing)

```powershell
python -m ytga auth beyond-your-screen
python -m ytga auth culture-of-india
```

Optional — store tokens in **Windows Credential Manager** instead of files:

```powershell
pip install keyring
# in .env:
#   YTGA_TOKEN_BACKEND=keyring
```

## 6. Run

Dashboard (opens <http://localhost:8501>):

```powershell
python -m ytga dashboard
# or: streamlit run dashboard\app.py
```

Command line:

```powershell
python -m ytga pipeline --max-keywords 5     # discover → score → draft (uses ~500 units per channel)
python -m ytga queue                          # see drafts waiting for review
python -m ytga publish 12                     # publish ONE approved draft after confirmation
python -m ytga insights culture-of-india      # competitor & content report
python -m ytga quota
```

## 7. Scheduled discovery with Task Scheduler (optional)

Scheduled runs only discover, score and draft. **They never publish.**

1. Open **Task Scheduler → Create Basic Task…**, name it "YTGA discovery", trigger *Daily* (or repeat every 6 hours
   via *Properties → Triggers → Repeat task every*).
2. Action **Start a program**:
   * Program/script: `C:\Users\<you>\Documents\youtube-growth-assistant\.venv\Scripts\python.exe`
   * Add arguments: `-m ytga pipeline --max-keywords 10`
   * Start in: `C:\Users\<you>\Documents\youtube-growth-assistant`
3. Finish. Logs go to `logs\ytga.log`.

Alternatively keep a terminal open with the built-in scheduler:

```powershell
python -m ytga schedule --interval-minutes 360 --max-keywords 10
```

## 8. Run the tests

```powershell
python -m pytest -q
```

The tests use an in-memory fake of the YouTube API — no keys or network needed.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `OAuth client secrets file not found` | Save the downloaded JSON as `secrets\client_secret.json` |
| `No OAuth token for channel` / `Token refresh failed` | Run `python -m ytga auth <slug>` (Testing-mode tokens expire after 7 days) |
| `channelMismatch` | The token belongs to another channel; re-run `auth` and choose the correct channel on Google's screen |
| `Local quota budget exhausted` / `quotaExceeded` | Wait until midnight Pacific Time or lower `--max-keywords` |
| `ZoneInfoNotFoundError` | `pip install tzdata` (included in requirements.txt) |
| Browser doesn't open during `auth` | Copy the URL printed in the terminal into a browser on the same PC |
| `commentsDisabled` on publish | The creator disabled comments after discovery; reject the draft |
