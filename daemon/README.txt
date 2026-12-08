gmessages-daemon - background engine for the BTSpeak Google Messages app
(app lives on the BTSpeak at /home/pi/BTSpeak/bt-code/Projects/google-messages)

Rebuilt 2026-11-20 from scratch because the original source was lost.
Uses go.mau.fi/mautrix-gmessages libgm v0.2611.0, which includes the
upstream fix for conversations/messages arriving without IDs (commit
b580a1a14, Nov 12 2026). Before that fix, every conversation came back
with an empty ID and the app's list collapsed into a single entry.

Build (any OS with Go 1.26+):
  go mod tidy
  GOOS=linux GOARCH=arm64 CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o gmessages-daemon

Windows build (run in this daemon folder; the .exe goes beside GoogleMessages.pyw):
  GOOS=windows GOARCH=amd64 CGO_ENABLED=0 go build -trimpath -ldflags="-s -w -H windowsgui" -o ..\gmessages-daemon.exe
The Windows app starts it with -listen 127.0.0.1:8767 -qr-listen 127.0.0.1:8768
-data %LOCALAPPDATA%\GoogleMessages and reads GET /events (long poll) for
announcements, since there is no notify.py there.

Deploy: copy gmessages-daemon into the project folder on the BTSpeak,
stop the running one (pkill -f gmessages-daemon) and run ./start-gmessages.

Data: ~/.local/share/gmessages/session.json (libgm AuthData JSON) and
settings.json. Log: ~/.gmessages-daemon.log.

If Google changes something again, first check for a newer
mautrix-gmessages release, bump the version in go.mod, and rebuild.
