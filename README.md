# Bambu Desk Widget

A small always-on-top desktop window with live stats for your Bambu Lab printer (built for the X2D, and it works with other models), using Bambu Cloud.

![Widget preview](preview.jpg)

## What it shows
- **Print progress:** status, percent, time left, "done at" time, layer count, file name, speed mode, and a thumbnail of the plate being printed (hover to enlarge). The thumbnail is the cover image Bambu Cloud stores with each job, so it only shows for jobs sent through Bambu Studio, Orca or Handy with the cloud.
- **Temperatures:** both nozzles on the X2D (a green dot marks the one in use), bed and chamber, current and target. Values still heating up show in amber.
- **Power (estimate):** approximate watts right now, split into nozzles, bed, chamber, and motors & fans, plus estimated energy for the current or last print. The printer doesn't report power, so this is worked out from heater temperatures and targets. The wattages it assumes are in `POWER_MODEL` at the top of `printer_state.py`. If you have a smart plug, compare its readings and adjust them. Energy is only counted while the widget is running.
- **Power graph:** estimated watts over the last 30 minutes, 2 hours or 8 hours (buttons at the top right of the Power section). Hover for the value at any moment. It records a point every 15 seconds while the widget runs and keeps 8 hours, saved in `%APPDATA%\BambuDeskWidget\power_history.json` so it survives restarts. Times the widget wasn't running show as gaps.
- **Filament:** every AMS slot with its color, type and estimated amount left (the active slot is outlined), AMS humidity and temperature, and the external spool
- **Alerts:** HMS error codes (click one to open it in the Bambu wiki), plus Windows notifications when a print starts, finishes, pauses or fails, or when a new error appears

## Install
1. You need Python 3.10 or newer ([python.org](https://www.python.org/downloads/)).
2. Download this repo (**Code › Download ZIP**, then unzip it) or `git clone` it.
3. In that folder, run:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install.ps1
   ```
4. Sign in with your Bambu Lab email and password. If Bambu emails you a code, or you use an authenticator app, the widget asks for the code next.

Signed up with Google or Apple? Set a password first in Bambu Handy: **Account Security › Change Password**.

## Using it
- **Move it:** drag the title bar.
- **Pin icon:** turns always-on-top on or off.
- **– button:** hides the widget to the tray. Click the tray icon to bring it back.
- **Tray menu:** Always on top, Print alerts, **Start with Windows**, Sign out, Quit.
- Hover over the tray icon to see progress while the widget is hidden.

## Privacy
- Your password goes only to Bambu's login server and is never written to disk.
- The widget saves a sign-in token, encrypted with Windows DPAPI so that only your Windows account can read it, in `%APPDATA%\BambuDeskWidget\settings.json`. **Sign out** deletes it.
- It only reads status. It never starts, stops or changes prints.

## Limits
- **No camera.** Bambu doesn't allow live video for third-party apps over the cloud. Use Bambu Handy or Bambu Studio to watch.
- Bambu can change or restrict cloud access for third-party tools at any time. If the widget stops connecting, check `%APPDATA%\BambuDeskWidget\widget.log`.

## For tinkering
- `python app.py --demo` runs it with fake X2D data, with no account needed.
- `python app.py --debug` opens the web inspector.
- `ui/index.html` holds all the styling. Opened in a browser on its own, it shows sample data.

## License
MIT. See [LICENSE](LICENSE). This is an unofficial project and isn't affiliated with Bambu Lab.
