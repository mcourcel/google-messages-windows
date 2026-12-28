package main

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
	"time"

	"go.mau.fi/mautrix-gmessages/pkg/libgm"
	"go.mau.fi/mautrix-gmessages/pkg/libgm/gmproto"
)

func mediaMessage(id, text string, media ...*gmproto.MediaContent) *gmproto.Message {
	m := &gmproto.Message{MessageID: id}
	if text != "" {
		m.MessageInfo = append(m.MessageInfo, messagePart(text))
	}
	action := "part"
	for _, mc := range media {
		m.MessageInfo = append(m.MessageInfo, &gmproto.MessageInfo{
			ActionMessageID: &action, Data: &gmproto.MessageInfo_MediaContent{MediaContent: mc}})
	}
	return m
}

func TestListedAttachments(t *testing.T) {
	m := toAPIMessage(nil, mediaMessage("m1", "",
		&gmproto.MediaContent{MimeType: "image/jpeg", MediaName: "a.jpg", Size: 5, MediaID: "x"},
		&gmproto.MediaContent{Format: gmproto.MediaFormats_APP_PDF, MediaName: "b.pdf"}))
	if m.Text != "Picture, attachment b.pdf" || len(m.Attachments) != 2 || m.Attachments[1].Mime != "application/pdf" {
		t.Fatalf("%+v", m)
	}
	raw, _ := json.Marshal(toAPIMessage(nil, mediaMessage("m2", "hello")))
	var got map[string]any
	_ = json.Unmarshal(raw, &got)
	if a, ok := got["attachments"].([]any); !ok || len(a) != 0 {
		t.Fatalf("no attachments should be an empty list: %s", raw)
	}
}

func TestFullSizeArrivesAsUpdate(t *testing.T) {
	rememberMedia(mediaMessage("m3", "", &gmproto.MediaContent{ThumbnailMediaID: "small"}))
	p, _ := cachedMedia("m3", 0)
	go func() {
		time.Sleep(300 * time.Millisecond)
		handleIncoming(nil, &libgm.WrappedMessage{IsOld: true,
			Message: mediaMessage("m3", "", &gmproto.MediaContent{ThumbnailMediaID: "small", MediaID: "full"})})
	}()
	if got := waitForFullSize(context.Background(), "m3", 0, p, 3*time.Second); got.content.GetMediaID() != "full" {
		t.Fatal("update not seen")
	}
	rememberMedia(mediaMessage("m4", "", &gmproto.MediaContent{ThumbnailMediaID: "small"}))
	p, _ = cachedMedia("m4", 0)
	if got := waitForFullSize(context.Background(), "m4", 0, p, 300*time.Millisecond); got.content.GetThumbnailMediaID() != "small" {
		t.Fatal("preview lost")
	}
}

func TestInlineAndMissing(t *testing.T) {
	m := mediaMessage("m5", "", &gmproto.MediaContent{MediaData: []byte("abc"), Size: 3}, &gmproto.MediaContent{})
	for _, i := range m.MessageInfo {
		i.ActionMessageID = nil
	}
	rememberMedia(m)
	if d, preview, err := fetchAttachment(context.Background(), nil, "m5", 0); err != nil || preview || string(d) != "abc" {
		t.Fatal(d, preview, err)
	}
	for _, part := range []int{1, 2, -1} {
		if _, _, err := fetchAttachment(context.Background(), nil, "m5", part); err == nil {
			t.Fatal("expected an error for part", part)
		}
	}
}

func TestUploadRefusals(t *testing.T) {
	dir := t.TempDir()
	empty := filepath.Join(dir, "empty.jpg")
	_ = os.WriteFile(empty, nil, 0o600)
	big := filepath.Join(dir, "big.mp4")
	f, _ := os.Create(big)
	_ = f.Truncate(maxAttachment + 1)
	_ = f.Close()
	for _, p := range []string{empty, big, dir, filepath.Join(dir, "missing.jpg")} {
		if _, err := uploadFile(context.Background(), nil, p); err == nil {
			t.Fatal("expected a refusal for", p)
		} else {
			t.Log(err)
		}
	}
	for name, want := range map[string]string{"A.JPG": "image/jpeg", "x.m4a": "audio/mp4", "noext": "application/octet-stream"} {
		if got := mimeForFile(name); got != want {
			t.Fatal(name, got)
		}
	}
}
