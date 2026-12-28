package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"mime"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"

	"go.mau.fi/mautrix-gmessages/pkg/libgm"
	"go.mau.fi/mautrix-gmessages/pkg/libgm/gmproto"
)

const (
	maxAttachment = 100 << 20
	// how long to wait for the phone to upload the full picture when it has only sent a preview
	fullSizeWait = 25 * time.Second
	// uploading to and downloading from Google can be slow, so these requests get longer than the rest
	transferTimeout = 10 * time.Minute
)

// mimeTypes covers what people send, because Windows' own list (which mime.TypeByExtension
// reads from the registry) varies from one computer to the next.
var mimeTypes = map[string]string{
	".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".jfif": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
	".bmp": "image/bmp", ".webp": "image/webp", ".heic": "image/heic", ".heif": "image/heif", ".avif": "image/avif",
	".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".3gp": "video/3gpp",
	".webm": "video/webm", ".mkv": "video/x-matroska",
	".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".amr": "audio/amr", ".ogg": "audio/ogg",
	".oga": "audio/ogg", ".opus": "audio/ogg", ".wav": "audio/x-wav", ".flac": "audio/flac",
	".vcf": "text/vcard", ".ics": "text/calendar", ".txt": "text/plain", ".html": "text/html", ".htm": "text/html",
	".pdf": "application/pdf", ".zip": "application/zip", ".doc": "application/msword",
	".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
	".xls":  "application/vnd.ms-excel",
	".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
	".ppt":  "application/vnd.ms-powerpoint",
	".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}

func mimeForFile(name string) string {
	ext := strings.ToLower(filepath.Ext(name))
	if t := mimeTypes[ext]; t != "" {
		return t
	}
	if t, _, err := mime.ParseMediaType(mime.TypeByExtension(ext)); err == nil && t != "" {
		return t
	}
	return "application/octet-stream"
}

func mediaMime(mc *gmproto.MediaContent) string {
	if t := mc.GetMimeType(); t != "" {
		return t
	}
	return libgm.FormatToMediaType[mc.GetFormat()].Format
}

// ------------------------------------------------------------------ received files

type mediaPart struct {
	content  *gmproto.MediaContent
	actionID string
}

// mediaCache remembers how to download the attachments of messages that have been listed.
var (
	mediaMu    sync.Mutex
	mediaCache = map[string][]mediaPart{}
)

func rememberMedia(msg *gmproto.Message) []mediaPart {
	var parts []mediaPart
	for _, info := range msg.GetMessageInfo() {
		if d, ok := info.GetData().(*gmproto.MessageInfo_MediaContent); ok {
			parts = append(parts, mediaPart{d.MediaContent, info.GetActionMessageID()})
		}
	}
	if len(parts) > 0 && msg.GetMessageID() != "" {
		mediaMu.Lock()
		mediaCache[msg.GetMessageID()] = parts
		mediaMu.Unlock()
	}
	return parts
}

func cachedMedia(messageID string, part int) (mediaPart, bool) {
	mediaMu.Lock()
	defer mediaMu.Unlock()
	parts := mediaCache[messageID]
	if part < 0 || part >= len(parts) {
		return mediaPart{}, false
	}
	return parts[part], true
}

type apiAttachment struct {
	Kind string `json:"kind"`
	Name string `json:"name"`
	Mime string `json:"mime"`
	Size int64  `json:"size"`
}

func toAPIAttachments(m *gmproto.Message) []apiAttachment {
	out := []apiAttachment{}
	for _, p := range rememberMedia(m) {
		out = append(out, apiAttachment{
			Kind: mediaKind(p.content), Name: p.content.GetMediaName(),
			Mime: mediaMime(p.content), Size: p.content.GetSize(),
		})
	}
	return out
}

func readMedia(ctx context.Context, c *libgm.Client, id string, key []byte) ([]byte, error) {
	r, err := c.DownloadMedia(ctx, id, key)
	if err != nil {
		return nil, err
	}
	defer r.Close()
	data, err := io.ReadAll(io.LimitReader(r, maxAttachment+1))
	if err == nil && len(data) > maxAttachment {
		err = errors.New("the attachment is too big")
	}
	return data, err
}

// fetchAttachment downloads one attachment. preview is true when only the small version could be had.
func fetchAttachment(ctx context.Context, c *libgm.Client, messageID string, part int) (data []byte, preview bool, err error) {
	p, ok := cachedMedia(messageID, part)
	if !ok {
		return nil, false, errors.New("that attachment was not found; refresh and try again")
	}
	if p.content.GetMediaID() == "" && p.actionID != "" {
		// The phone keeps big pictures to itself until asked; the full one then arrives as an update.
		if msg, err := c.GetFullSizeImage(ctx, messageID, p.actionID); err != nil {
			log.Warn().Err(err).Msg("asking the phone for a full size attachment")
		} else {
			rememberMedia(msg) // sometimes the answer already has it
			p = waitForFullSize(ctx, messageID, part, p, fullSizeWait)
		}
	}
	switch {
	case p.content.GetMediaID() != "":
		data, err = readMedia(ctx, c, p.content.GetMediaID(), p.content.GetDecryptionKey())
	case p.content.GetThumbnailMediaID() != "":
		preview = true
		data, err = readMedia(ctx, c, p.content.GetThumbnailMediaID(), p.content.GetThumbnailDecryptionKey())
	case len(p.content.GetMediaData()) > 0:
		preview = p.content.GetSize() > int64(len(p.content.GetMediaData()))
		data = p.content.GetMediaData()
	default:
		err = errors.New("the phone has not finished downloading this attachment yet; try again in a moment")
	}
	return data, preview, err
}

func waitForFullSize(ctx context.Context, messageID string, part int, p mediaPart, wait time.Duration) mediaPart {
	deadline := time.Now().Add(wait)
	for time.Now().Before(deadline) && ctx.Err() == nil {
		if now, ok := cachedMedia(messageID, part); ok {
			p = now
			if p.content.GetMediaID() != "" {
				break
			}
		}
		time.Sleep(200 * time.Millisecond)
	}
	return p
}

func handleGetAttachment(w http.ResponseWriter, r *http.Request) {
	c, err := readyClient()
	if err != nil {
		fail(w, 409, err)
		return
	}
	q := r.URL.Query()
	part, err := strconv.Atoi(q.Get("part"))
	if err != nil {
		fail(w, 400, errors.New("which attachment?"))
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), transferTimeout)
	defer cancel()
	data, preview, err := fetchAttachment(ctx, c, q.Get("message"), part)
	if err != nil {
		fail(w, 502, err)
		return
	}
	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("Content-Length", strconv.Itoa(len(data)))
	if preview {
		w.Header().Set("X-Attachment-Preview", "1")
	}
	_, _ = io.Copy(w, bytes.NewReader(data))
}

// ------------------------------------------------------------------ sending files

// uploadFile sends a file on this computer to Google, encrypted, ready to go in a message.
func uploadFile(ctx context.Context, c *libgm.Client, path string) (*gmproto.MediaContent, error) {
	name := filepath.Base(path)
	info, err := os.Stat(path)
	switch {
	case err != nil:
		return nil, fmt.Errorf("could not read %s", name)
	case !info.Mode().IsRegular():
		return nil, fmt.Errorf("%s is not a file", name)
	case info.Size() == 0:
		return nil, fmt.Errorf("%s is empty", name)
	case info.Size() > maxAttachment:
		return nil, fmt.Errorf("%s is bigger than 100 megabytes", name)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("could not read %s", name)
	}
	mc, err := c.UploadMedia(ctx, data, name, mimeForFile(name))
	if err != nil {
		return nil, fmt.Errorf("could not upload %s: %w", name, err)
	}
	return mc, nil
}
