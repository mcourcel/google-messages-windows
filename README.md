# Google Messages for Windows

**[Download Google Messages for Windows (zip)](https://github.com/mcourcel/google-messages-windows/releases/latest/download/GoogleMessages-windows.zip)**. Unzip the whole folder and run `GoogleMessages.exe`. You don't need Python.

A screen-reader-friendly Windows client for Google Messages. It reads and sends the SMS, MMS and RCS messages on your Android phone, the same way Google Messages for Web does, in a plain keyboard-driven window built for JAWS and NVDA.

New messages are spoken through your screen reader (via Tolk), with an optional sound, even when the window is hidden in the notification area. The app also tells you when your phone's battery gets low, and when it has recovered.

## Download

Get [GoogleMessages-windows.zip](https://github.com/mcourcel/google-messages-windows/releases/latest/download/GoogleMessages-windows.zip), unzip the whole folder anywhere, and run `GoogleMessages.exe` inside it. No installation is needed, but keep the files together: the program needs the ones beside it.

GitHub's own "Download ZIP" and "Source code" downloads hold only the source code, not the program.

The program is not code-signed, so Windows may warn that it doesn't recognize it. If so, choose More info, then Run anyway.

The first time, choose Pair with your phone from the Phone menu. Signing in with Google in a Chrome or Edge window is the recommended way. The app then tells you which emoji or number to tap on your phone. Press F1 in the app for the full help, which is also in `help.txt`.

## Keys

| Key | Action |
| --- | --- |
| Tab, or Alt+C, Alt+M, Alt+R | Move between conversations, messages and the reply box |
| Enter | Open a conversation, open the web link in a message, read a whole message that has no link, or send the reply |
| Shift+Enter | New line in the reply box |
| Escape | Step back from reply to messages to conversations |
| Ctrl+N | New message |
| F5 | Refresh |
| Ctrl+1 / Ctrl+2 | Inbox / archived conversations |
| Ctrl+I | Conversation details |
| Ctrl+E | Archive, or move back to the inbox |
| Delete | Move the conversation to the trash |
| Ctrl+O | Load older messages |
| Ctrl+Shift+A, or Alt+A | Attach files to your reply |
| Ctrl+V in the reply box | Attach files or a picture copied to the clipboard |
| Shift+Enter | Open the attachment of the message you are on |
| Ctrl+S | Save the attachment |
| Ctrl+H | Hide to the notification area |
| Ctrl+Alt+Shift+M | Bring the window back from anywhere |
| Ctrl+Q | Exit |
| F1 | Help |

## Sounds

In Settings (Tools menu), use Browse new sound and Browse sent sound to pick any WAV files. Or put your own `receive.wav` and `send.wav` in a `sounds` folder beside `GoogleMessages.exe`; those are the defaults. Without either, the app plays the standard Windows beep.

## Updates

Google Messages looks for a newer version on GitHub when it starts, and says nothing unless there is one. Then Update now downloads it, installs it and starts the program again, keeping your pairing, settings and sounds. You can turn the check off, or check at any time, from the Help menu. Versions before 1.8 have to be updated by hand once.

## How it works

- `gmessages-daemon.exe` is a small Go program, with its source in `daemon/`. It uses the libgm library from [mautrix-gmessages](https://github.com/mautrix/gmessages) to stay connected to your phone. It serves a local API on 127.0.0.1:8767, protected by a random token that it writes to `%LOCALAPPDATA%\GoogleMessages` each time it starts.
- `GoogleMessages.pyw` is the wxPython window. It starts the engine, talks to it over that API, and waits on `GET /events` for new messages.
- Your pairing and settings are kept in `%LOCALAPPDATA%\GoogleMessages`.

This is not an official Google product. When Google changes its protocol, the engine usually needs a newer mautrix-gmessages version: update `daemon/go.mod` and rebuild.

## Building

Requirements: Python 3.13 with wxPython, requests and PyInstaller, and Go 1.26 or later.

```
cd daemon
go mod tidy
set GOOS=windows& set GOARCH=amd64& set CGO_ENABLED=0
go build -trimpath -ldflags="-s -w -H windowsgui" -o ..\gmessages-daemon.exe
cd ..
python build.py
```

`build.py` puts the program in `dist\GoogleMessages` and the zip in `dist\GoogleMessages-windows.zip`. To run from source instead, run `GoogleMessages.pyw` with the engine built beside it.

## License

GNU Affero General Public License v3.0, because the engine is built on mautrix-gmessages, which is AGPL-3.0. Tolk (`Tolk.dll`) is LGPL-3.0; see `Tolk-LICENSE.txt`.
