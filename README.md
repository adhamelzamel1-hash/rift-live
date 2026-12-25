# Rift Live

**A second screen for League of Legends** — live stats, timers, coaching tips, minimap mirror, loud voice callouts and after-match analytics on your phone, tablet, TV and PC. English and Egyptian Arabic.

[![Rift Live on PC/TV](docs/screenshots/desktop.jpg)](docs/screenshots/desktop.jpg)

<p>
  <img src="docs/screenshots/phone-en.jpg" alt="Rift Live on phone, English" width="32%">
  <img src="docs/screenshots/themes.jpg" alt="Themes: Hextech Gold, Neon Purple, AMOLED Black" width="32%">
  <img src="docs/screenshots/phone-ar.jpg" alt="Rift Live on phone, Arabic" width="32%">
</p>

> Arabic README: [README.ar.md](README.ar.md)  
> Screenshots are taken from the built-in demo mode (`--mock`), so the header says "test data".

## What it does

- **Live lane duel** — your champion vs your lane opponent: CS (farm), CS/min, gold, CS difference, level difference and gold difference, updating every second.
- **Team & objectives** — kills, both rosters, Dragon / Baron / Herald / Blue / Red timers, turrets and grubs tally.
- **Items & enemy timers** — what you and your opponent have built, plus tappable summoner-spell timers ("tap when used").
- **What to do** — short coaching tips that change with the game state (push, reset, ward, dragon, farm…).
- **Enemy ult tracker & teamfight readiness** — tap an enemy's **R** button in *Enemy timers* when they cast their ultimate: it starts a cooldown estimate (ring + timer, red when nearly back) and calls it out when it is up again. The readiness card shows alive teammates, the next objective with an animated countdown ring, and the tracked spells that are ready.
- **Enemy threats & gold lead** — enemies who are fed are marked with a 🔥, and the most dangerous enemy gets a warning. A small graph shows the estimated team gold lead over the match.
- **Objective prep & shopping** — vision and prep reminders at 90 / 60 / 30 seconds before Dragon and Baron, a call when you have enough gold to shop, and a louder "you are falling behind on farm" warning.
- **Voice callouts (English + Egyptian Arabic)** — kills, multikills, deaths, objectives, finished enemy items, missing enemies and more, plus Egyptian Arabic coach lines (missing jungler, 30s to Dragon, enough gold to shop, behind on farm, strongest enemy). Every line ships as a small bundled recording, so voice works even on devices with no TTS engine. Press **SND** to mute/unmute.
- **After-match analytics** — the finish screen shows your match score out of 100. Open **Stats & history** from the menu: games, win rate, average/best score, performance trend, personal records, most-played champions, improvement, and a per-match breakdown with CS, gold and team gold lead graphs. History is stored on your PC only and can be cleared with two taps.
- **Look & feel** — open the menu (☰): switch themes (Default, Hextech Gold, Neon Purple, AMOLED Black), show/hide dashboard widgets, toggle animated champion portraits, enter fullscreen gaming mode, or pop out a small always-on-top PC mini window.
- **Smart warnings from the minimap**
  - enemy heading into your lane, or standing right outside it;
  - enemy jungler spotted at (or walking into) the dragon pit before it spawns;
  - "need to take more farm" when you fall 12+ CS behind your lane opponent after 4:00, or drop under 5 CS/min after 5:00.
- **Minimap mirror** — the bridge copies the corner of your League screen so the minimap shows on your phone/tablet/TV. On wide screens it docks on the side; **FULL** fills the screen.
- **Works everywhere** — any browser on the same Wi-Fi, the Android app (phones, tablets, Google TV), and the PC itself. Layout adapts from narrow portrait phones to 16:9 TVs, with drag-to-rearrange cards on tablets.
- **Two languages** — switch between English and Egyptian Arabic from the header; the whole page flips right-to-left.
- **Update icon** — the circular-arrow icon in the header checks GitHub Releases. When a newer version exists it lights up green; tap it and the PC bridge downloads the new installer and opens it for you.

| Dragon warning | Farm warning |
| --- | --- |
| ![Dragon warning](docs/screenshots/dragon-alert.jpg) | ![Farm warning](docs/screenshots/farm-alert.jpg) |

| Look & feel | Stats & history | Match breakdown |
| --- | --- | --- |
| <img src="docs/screenshots/look.jpg" alt="Look and feel menu" width="100%"> | <img src="docs/screenshots/stats.jpg" alt="Stats and history" width="100%"> | <img src="docs/screenshots/match.jpg" alt="Match detail with charts" width="100%"> |

| Update icon | Updating |
| --- | --- |
| ![Update icon](docs/screenshots/update-icon.jpg) | ![Update ready](docs/screenshots/update.jpg) |

## How it works

```
League of Legends  ──►  RiftLive.exe (bridge on your PC)  ──►  phone / tablet / TV / PC browser
 official live API      reads + re-publishes state on        http://<your-pc-ip>:8080
 + minimap on screen    your local Wi-Fi (port 8080)
```

- Stats come from Riot's **official Live Client Data API** (`https://127.0.0.1:2999/liveclientdata/allgamedata`).
- The minimap image is a screen grab of the game window's minimap corner, done by the bridge only while the League window is in front.
- **Nothing reads League's process memory and nothing is injected into the game.** No DLLs, no overlays, no keystrokes.
- The only internet traffic is fetching champion/item art from Riot's Data Dragon when missing, and the optional update check against GitHub Releases (once every 6 hours).

## Install (players)

1. Download **`RiftLive-Setup.exe`** from [Releases](https://github.com/adhamelzamel1-hash/rift-live/releases).
2. Run it. Rift Live installs to `%LOCALAPPDATA%\Programs\Rift Live` and can add Desktop / Start-menu shortcuts and start with Windows. The installer also opens firewall port 8080 on your private network.
3. Start **Rift Live** on the PC. A console window shows an address such as `http://192.168.1.20:8080/`.
4. On the same Wi-Fi, open that address in any browser — or install **`RiftLive.apk`** (Android phone, tablet, Google TV) from the same release. The app finds the PC by itself over the network; if it asks, type the address shown on the PC.
5. Play League. The page switches to the live dashboard automatically and returns to "Waiting for a game" when the match ends.

The installer also puts `Install to phone.bat` and `How to connect your phone.txt` next to the app, for installing the APK over USB with adb.

## Build from source

Requirements: Windows, Python 3.10+, Git Bash or any shell.

```bash
# Python packages used by the bridge and build tools
pip install pillow pyinstaller edge-tts

# 1) Re-record the voice lines (only needed after changing text in web/index.html)
#    Local AI voice: needs a CUDA GPU (tested on RTX 3070 Ti) and downloads the free
#    open-source VoxCPM2 model (~4.7 GB) on first run. Output goes to cache/voice_ai_out;
#    add --publish to copy the new clips into web/voice.
python tools/make_voice_ai.py          # --refs-only / --limit 10 / --lang en|ar / --publish
# Older lightweight fallback voices (Microsoft Edge, CPU-only, no model download):
python tools/make_voice.py            # add --force to regenerate every clip

# 2) Build RiftLive.exe (PyInstaller one-file, web/ bundled inside)
build-exe.bat
# or manually:
python -m PyInstaller --noconfirm --clean --onefile --console --name RiftLive \
  --icon icon/riftlive.ico --add-data "web;web" bridge.py

# 3) Build the installer (Inno Setup 7)
installer\build-installer.bat         # produces RiftLive-Setup.exe in the project root
```

Run the bridge without packaging:

```bash
python bridge.py                      # real game data
python bridge.py --mock --port 8097   # demo game for testing (as in the screenshots)
```

Android app (optional, only if you change `android/`): see `android/build.sh` — it needs `aapt2`, `d8`, `zipalign`, `apksigner` and `android.jar` from an Android SDK, and a JDK. The shipped APK is already in `android/riftlive.apk`; the bridge and the web page work on any device without rebuilding it.

## Project layout

| File | What it is |
| --- | --- |
| `bridge.py` | The PC bridge: polls Riot's live API, tracks map warnings, serves the page on port 8080, runs the update check. |
| `web/index.html` | The whole UI: layout, live rendering, Arabic/English text, voice playback, alerts, update icon. |
| `web/voice/` | Pre-recorded voice clips (`en` + `ar`) used by the page. |
| `tools/make_voice_ai.py` | Re-records `web/voice/` from the lines in `web/index.html` with the free open-source VoxCPM2 model running locally (GPU); keeps old clips as fallback for any line that fails. |
| `tools/make_voice.py` | Older CPU-only generator using Microsoft Edge voices (`edge-tts`). |
| `android/` | Android WebView wrapper (phone / tablet / TV) and its build script. |
| `installer/` | Inno Setup script, wizard art, phone instructions, bundled adb. |
| `icon/` | App icon. |
| `docs/screenshots/` | README screenshots. |

## Privacy

Everything stays on your local network. There are no accounts, no analytics, no telemetry and no cloud server. Match history and settings stay on your own devices (`%LOCALAPPDATA%\Rift Live\history.json` on the PC, browser storage for themes and widget choices). The bridge only talks to `127.0.0.1:2999` (Riot's local API), `ddragon.leagueoflegends.com` (art assets) and `api.github.com` (update check).

## License / disclaimer

Rift Live isn't endorsed by Riot Games and doesn't reflect the views or opinions of Riot Games or anyone officially involved in producing or managing Riot Games properties. Riot Games and all associated properties are trademarks or registered trademarks of Riot Games, Inc.
