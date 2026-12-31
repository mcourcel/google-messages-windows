// gmessages-daemon: the background engine for the BTSpeak Google Messages app.
//
// It keeps a Google Messages for Web session to the user's Android phone open
// (using mautrix-gmessages' libgm), announces new messages through notify.py,
// and serves a small JSON API on 127.0.0.1:8767 that main.py uses for menus.
// Every API request must carry X-Api-Token, a random password written to
// <data>/api-token (mode 0600) each time the daemon starts.
// A pairing QR page is served on the local network (port 8766) for QR pairing.
//
// Build for the BTSpeak (64-bit Raspberry Pi OS):
//
//	GOOS=linux GOARCH=arm64 CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o gmessages-daemon
package main

import (
	"context"
	"crypto/ecdh"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"html"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/gorilla/websocket"
	"github.com/rs/zerolog"
	"github.com/skip2/go-qrcode"
	"go.mau.fi/util/exhttp"
	"golang.org/x/crypto/hkdf"
	"google.golang.org/protobuf/proto"

	"go.mau.fi/mautrix-gmessages/pkg/libgm"
	"go.mau.fi/mautrix-gmessages/pkg/libgm/events"
	"go.mau.fi/mautrix-gmessages/pkg/libgm/gmproto"
	"go.mau.fi/mautrix-gmessages/pkg/libgm/util"
)

const (
	statusSignIn      = "waiting for Google sign-in" // main.py compares against this exact text
	statusWaitScan    = "waiting for scan"
	statusContacting  = "contacting Google"
	statusCheck       = "doing Google's security check in the browser"
	statusChooseEmoji = "waiting for you to choose the emoji on your phone"
	qrRefreshEvery    = 30 * time.Second
	qrMaxRefreshes    = 20
	signInTimeout     = 15 * time.Minute
)

var log zerolog.Logger

// ------------------------------------------------------------------ state

type Settings struct {
	Announce  bool `json:"announce"`
	SpeakText bool `json:"speak_text"`
	PlaySound bool `json:"play_sound"`
	// PhoneAlerts keeps the phone alerting while this app is connected.  When a message
	// arrives the phone sends a browser presence check and silences its own notification if
	// the browser answers, so this leaves those checks unanswered (third_party libgm patch).
	// It also spaces out the "web user is active" pings (NOTIFY_DITTO_ACTIVITY), which libgm
	// otherwise sends every minute to check the phone is reachable.
	PhoneAlerts bool `json:"phone_alerts"`
}

// Ping spacing: libgm's default, and the longest it accepts (it refuses 4 hours or more).
const (
	normalPingInterval = 1 * time.Minute
	quietPingInterval  = 3 * time.Hour
)

func pingInterval(phoneAlerts bool) time.Duration {
	if phoneAlerts {
		return quietPingInterval
	}
	return normalPingInterval
}

type PairingState struct {
	Active bool   `json:"active"`
	Emoji  string `json:"emoji"`
	Number string `json:"number"`
	QRData string `json:"qr_data"`
	QRPage string `json:"qr_page"`
	Status string `json:"status"`
}

var (
	dataDir      string
	notifyScript string
	qrListen     string

	mu              sync.Mutex
	cli             *libgm.Client
	listenOK        bool
	phoneResponding = true
	batteryLow      bool // the phone's battery, as it last told us
	lastError       string
	sims            []*gmproto.SIMCard
	settings        = Settings{Announce: true, SpeakText: true, PlaySound: true}
	pairing         PairingState
	pairCancel      context.CancelFunc
	convCache       = map[string]*gmproto.Conversation{}
	announced       = map[string]time.Time{}
	startedAt       = time.Now()

	notifyMu sync.Mutex
)

func authPath() string     { return filepath.Join(dataDir, "session.json") }
func settingsPath() string { return filepath.Join(dataDir, "settings.json") }

func writeAtomic(path string, data []byte) error {
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, data, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

var apiToken string

// makeToken creates a new random password each time the daemon starts and saves it where only
// this user can read it (writeAtomic uses 0600).  Without it, any program or web page on the
// BTSpeak could use the API to read and send messages.
func makeToken() error {
	b := make([]byte, 32)
	if _, err := rand.Read(b); err != nil {
		return err
	}
	apiToken = hex.EncodeToString(b)
	return writeAtomic(filepath.Join(dataDir, "api-token"), []byte(apiToken))
}

// requireToken turns away any request that doesn't carry the password.
func requireToken(h http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if subtle.ConstantTimeCompare([]byte(r.Header.Get("X-Api-Token")), []byte(apiToken)) != 1 {
			fail(w, http.StatusForbidden, errors.New("not allowed"))
			return
		}
		h.ServeHTTP(w, r)
	})
}

func loadAuth() *libgm.AuthData {
	data, err := os.ReadFile(authPath())
	if err != nil {
		return nil
	}
	ad := &libgm.AuthData{}
	if err := json.Unmarshal(data, ad); err != nil {
		log.Err(err).Msg("saved session is unreadable")
		return nil
	}
	if ad.TachyonAuthToken == nil {
		return nil
	}
	return ad
}

func saveAuth(ad *libgm.AuthData) {
	// libgm replaces cookies from Google's Set-Cookie replies on its own goroutines
	ad.CookiesLock.RLock()
	data, err := json.Marshal(ad)
	ad.CookiesLock.RUnlock()
	if err == nil {
		err = writeAtomic(authPath(), data)
	}
	if err != nil {
		log.Err(err).Msg("save session")
	}
}

func loadSettings() {
	if data, err := os.ReadFile(settingsPath()); err == nil {
		_ = json.Unmarshal(data, &settings)
	}
}

func saveSettings() {
	data, _ := json.Marshal(settings)
	if err := writeAtomic(settingsPath(), data); err != nil {
		log.Err(err).Msg("save settings")
	}
}

// ------------------------------------------------------------------ announcements

// apiEvent is what GET /events hands to a client that waits for news, such as the Windows app:
// "announce" carries text to speak, "update" names a conversation that changed.
type apiEvent struct {
	Seq          int64  `json:"seq"`
	Kind         string `json:"kind"`
	Text         string `json:"text,omitempty"`
	Sound        bool   `json:"sound,omitempty"`
	Conversation string `json:"conversation,omitempty"`
	// Data is the conversation as it is now, when the phone sent it along. It saves the app from
	// fetching the whole list, which takes the phone about ten seconds for a hundred conversations.
	Data *apiConversation `json:"data,omitempty"`
	// BatteryLow goes with kind "battery", sent when the phone's battery gets low or recovers.
	BatteryLow bool `json:"battery_low,omitempty"`
}

var (
	evMu   sync.Mutex
	evList []apiEvent
	evSeq  int64
	evWake = make(chan struct{})
)

func pushEvent(e apiEvent) {
	evMu.Lock()
	defer evMu.Unlock()
	evSeq++
	e.Seq = evSeq
	evList = append(evList, e)
	if len(evList) > 200 {
		evList = evList[len(evList)-200:]
	}
	close(evWake)
	evWake = make(chan struct{})
}

func notify(text string, sound bool) {
	pushEvent(apiEvent{Kind: "announce", Text: text, Sound: sound})
	if notifyScript == "" {
		return
	}
	go func() {
		notifyMu.Lock()
		defer notifyMu.Unlock()
		args := []string{notifyScript}
		if !sound {
			args = append(args, "--no-sound")
		}
		args = append(args, text)
		cmd := exec.Command("python3", args...)
		cmd.Stdout, cmd.Stderr = io.Discard, io.Discard
		if err := cmd.Run(); err != nil {
			log.Warn().Err(err).Msg("notifier failed")
		}
	}()
}

// ------------------------------------------------------------------ client lifecycle

func newClient(ad *libgm.AuthData) *libgm.Client {
	c := libgm.NewClient(ad, nil, log.With().Str("component", "libgm").Logger(), exhttp.SensibleClientSettings)
	mu.Lock()
	c.SetPingInterval(pingInterval(settings.PhoneAlerts))
	c.SkipPresenceAck.Store(settings.PhoneAlerts)
	mu.Unlock()
	return c
}

// keepCookiesSaved writes session.json again whenever Google has renewed the sign-in cookies.
// libgm only keeps renewed cookies in memory, so without this a restart would bring back the
// ones from pairing day, which Google may no longer accept.
func keepCookiesSaved(c *libgm.Client) {
	cookieText := func() string {
		c.AuthData.CookiesLock.RLock()
		defer c.AuthData.CookiesLock.RUnlock()
		data, _ := json.Marshal(c.AuthData.Cookies)
		return string(data)
	}
	saved := cookieText()
	for {
		time.Sleep(5 * time.Minute)
		mu.Lock()
		current := cli == c
		mu.Unlock()
		if !current {
			return
		}
		if now := cookieText(); now != saved && c.AuthData.HasCookies() {
			saveAuth(c.AuthData)
			saved = now
		}
	}
}

// signInRejected reports whether Google turned down the saved Google sign-in cookies.  libgm
// gives that as a bare HTTP 401 ("SESSION_COOKIE_INVALID"), not as ErrInvalidCredentials.
func signInRejected(err error) bool {
	var he events.HTTPError
	return errors.As(err, &he) && he.Resp != nil && he.Resp.StatusCode == http.StatusUnauthorized
}

// connectSaved starts a client from session.json, retrying while the network is down.
func connectSaved() {
	ad := loadAuth()
	if ad == nil {
		log.Info().Msg("no saved session, waiting for pairing")
		return
	}
	c := newClient(ad)
	c.SetEventHandler(func(evt any) { handleEvent(c, evt) })
	mu.Lock()
	cli = c
	listenOK = false
	mu.Unlock()
	go keepCookiesSaved(c)
	go func() {
		for attempt := 0; ; attempt++ {
			mu.Lock()
			current := cli == c
			mu.Unlock()
			if !current {
				return
			}
			if err := c.FetchConfig(context.Background()); err != nil {
				log.Warn().Err(err).Msg("fetch config")
			}
			err := c.Connect(context.Background())
			if err == nil {
				log.Info().Msg("client ready")
				mu.Lock()
				listenOK, lastError = true, ""
				mu.Unlock()
				return
			}
			log.Err(err).Msg("connect failed")
			mu.Lock()
			lastError = "could not reach Google: " + err.Error()
			mu.Unlock()
			if errors.Is(err, events.ErrInvalidCredentials) || errors.Is(err, events.ErrRequestedEntityNotFound) {
				sessionGone("Google Messages session expired. Please pair again.")
				return
			}
			time.Sleep(min(time.Duration(attempt+1)*15*time.Second, 5*time.Minute))
		}
	}()
}

// forgetSession drops the client and deletes the saved session.
func forgetSession() {
	mu.Lock()
	c := cli
	cli = nil
	listenOK = false
	batteryLow = false
	sims = nil
	convCache = map[string]*gmproto.Conversation{}
	mu.Unlock()
	if c != nil {
		c.SetEventHandler(func(any) {})
		c.Disconnect()
	}
	_ = os.Remove(authPath())
}

func sessionGone(announcement string) {
	forgetSession()
	mu.Lock()
	lastError = announcement
	mu.Unlock()
	notify(announcement, settings.PlaySound)
}

func readyClient() (*libgm.Client, error) {
	mu.Lock()
	defer mu.Unlock()
	if cli == nil {
		return nil, errors.New("not paired with a phone yet")
	}
	return cli, nil
}

func handleEvent(c *libgm.Client, raw any) {
	mu.Lock()
	if cli != c {
		mu.Unlock()
		return
	}
	mu.Unlock()
	switch evt := raw.(type) {
	case *events.ClientReady:
		mu.Lock()
		listenOK, lastError = true, ""
		for _, conv := range evt.Conversations {
			convCache[conv.ConversationID] = conv
		}
		mu.Unlock()
	case *events.AuthTokenRefreshed:
		saveAuth(c.AuthData)
	case *events.ListenFatalError:
		log.Err(evt.Error).Msg("listen fatal error")
		if errors.Is(evt.Error, events.ErrInvalidCredentials) || errors.Is(evt.Error, events.ErrRequestedEntityNotFound) {
			go sessionGone("Google Messages session expired. Please pair again.")
			return
		}
		if signInRejected(evt.Error) {
			go sessionGone("Your Google sign-in expired. Please pair again.")
			return
		}
		reason := evt.Error.Error()
		if errors.Is(evt.Error, libgm.ErrPairingPermissionDenied) || errors.Is(evt.Error, libgm.ErrPairingKeysRejected) {
			// it may pass, so the pairing is kept and the user decides
			reason = "The pairing with your phone has stopped working. If this goes on, choose Unpair phone, then pair again."
			go notify(reason, settings.PlaySound)
		}
		mu.Lock()
		listenOK, lastError = false, reason
		mu.Unlock()
	case *events.ListenTemporaryError:
		mu.Lock()
		listenOK, lastError = false, evt.Error.Error()
		mu.Unlock()
	case *events.ListenRecovered:
		mu.Lock()
		listenOK, lastError = true, ""
		mu.Unlock()
	case *events.PhoneNotResponding:
		mu.Lock()
		phoneResponding = false
		mu.Unlock()
	case *events.PhoneRespondingAgain:
		mu.Lock()
		phoneResponding = true
		mu.Unlock()
	case *gmproto.UserAlertEvent:
		handleBattery(evt.GetAlertType())
	case *gmproto.RevokePairData, *events.GaiaLoggedOut:
		log.Info().Msg("phone unpaired this device")
		go sessionGone("Google Messages was unpaired from your phone.")
	case *gmproto.Settings:
		mu.Lock()
		sims = evt.GetSIMCards()
		mu.Unlock()
		own := map[string]bool{}
		for _, sc := range evt.GetSIMCards() {
			if d := lastDigits(sc.GetSIMData().GetFormattedPhoneNumber()); d != "" {
				own[d] = true
			}
		}
		ownNumbers.Store(own)
	case *gmproto.Conversation:
		mu.Lock()
		if evt.ConversationID != "" {
			convCache[evt.ConversationID] = evt
		}
		mu.Unlock()
		if evt.ConversationID != "" {
			data := toAPIConversation(evt)
			pushEvent(apiEvent{Kind: "update", Conversation: evt.ConversationID, Data: &data})
		}
	case *libgm.WrappedMessage:
		handleIncoming(c, evt)
	}
}

// handleBattery passes on the phone's battery alerts.  The phone only says low or recovered, not how
// full the battery is, and may repeat itself, so only a change is passed on.
func handleBattery(alert gmproto.AlertType) {
	if alert != gmproto.AlertType_MOBILE_BATTERY_LOW && alert != gmproto.AlertType_MOBILE_BATTERY_RESTORED {
		return
	}
	low := alert == gmproto.AlertType_MOBILE_BATTERY_LOW
	log.Info().Bool("low", low).Msg("phone battery alert")
	mu.Lock()
	changed := batteryLow != low
	batteryLow = low
	mu.Unlock()
	if changed {
		pushEvent(apiEvent{Kind: "battery", BatteryLow: low})
	}
}

func handleIncoming(c *libgm.Client, msg *libgm.WrappedMessage) {
	rememberMedia(msg.Message) // also when old: a full size picture we asked for comes this way
	if msg.IsOld || msg.GetMessageID() == "" {
		return
	}
	pushEvent(apiEvent{Kind: "update", Conversation: msg.GetConversationID()})
	if msg.GetMessageStatus().GetStatus() != gmproto.MessageStatusType_INCOMING_COMPLETE {
		return
	}
	// Don't read out the backlog the phone sends right after connecting.
	if time.UnixMicro(msg.GetTimestamp()).Before(startedAt.Add(-2 * time.Minute)) {
		return
	}
	mu.Lock()
	if _, seen := announced[msg.MessageID]; seen {
		mu.Unlock()
		return
	}
	announced[msg.MessageID] = time.Now()
	for id, t := range announced {
		if time.Since(t) > 24*time.Hour {
			delete(announced, id)
		}
	}
	s := settings
	mu.Unlock()
	if !s.Announce {
		return
	}
	go func() {
		conv := getConv(c, msg.GetConversationID())
		if isFromMe(conv, msg.Message) {
			return
		}
		who := participantName(conv, msg.Message)
		if conv != nil && conv.GetIsGroupChat() && conv.GetName() != "" {
			who += " in " + conv.GetName()
		}
		text := "Message from " + who
		if s.SpeakText {
			if body, media := messageText(msg.Message); body != "" {
				text += ": " + body
				if len(media) > 0 {
					text += ", with " + strings.Join(media, ", ")
				}
			} else if len(media) > 0 {
				text += ": " + strings.Join(media, ", ")
			}
		}
		notify(text, s.PlaySound)
	}()
}

// ------------------------------------------------------------------ conversions

func getConv(c *libgm.Client, id string) *gmproto.Conversation {
	if id == "" {
		return nil
	}
	mu.Lock()
	conv := convCache[id]
	mu.Unlock()
	if conv != nil {
		return conv
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	conv, err := c.GetConversation(ctx, id)
	if err != nil || conv == nil {
		return nil
	}
	if conv.ConversationID == "" {
		conv.ConversationID = id
	}
	mu.Lock()
	convCache[id] = conv
	mu.Unlock()
	return conv
}

func findParticipant(conv *gmproto.Conversation, msg *gmproto.Message) *gmproto.Participant {
	if p := msg.GetSenderParticipant(); p != nil {
		return p
	}
	for _, p := range conv.GetParticipants() {
		if p.GetID().GetParticipantID() == msg.GetParticipantID() {
			return p
		}
	}
	return nil
}

func isFromMe(conv *gmproto.Conversation, msg *gmproto.Message) bool {
	if strings.HasPrefix(msg.GetMessageStatus().GetStatus().String(), "OUTGOING") {
		return true
	}
	if p := findParticipant(conv, msg); p != nil {
		return p.GetIsMe()
	}
	return false
}

func participantName(conv *gmproto.Conversation, msg *gmproto.Message) string {
	p := findParticipant(conv, msg)
	switch {
	case p == nil:
		if conv.GetName() != "" && !conv.GetIsGroupChat() {
			return conv.GetName()
		}
		return "Unknown"
	case p.GetFullName() != "":
		return p.GetFullName()
	case p.GetFormattedNumber() != "":
		return p.GetFormattedNumber()
	case p.GetID().GetNumber() != "":
		return p.GetID().GetNumber()
	}
	return "Unknown"
}

func mediaKind(mc *gmproto.MediaContent) string {
	mime := mediaMime(mc)
	switch {
	case strings.HasPrefix(mime, "image/"):
		return "picture"
	case strings.HasPrefix(mime, "video/"):
		return "video"
	case strings.HasPrefix(mime, "audio/"):
		return "audio message"
	case strings.Contains(mime, "vcard"):
		return "contact card"
	}
	if mc.GetMediaName() != "" {
		return "attachment " + mc.GetMediaName()
	}
	return "attachment"
}

// messageText returns the text parts and a description of each attachment.
func messageText(msg *gmproto.Message) (string, []string) {
	var texts, media []string
	for _, info := range msg.GetMessageInfo() {
		switch d := info.GetData().(type) {
		case *gmproto.MessageInfo_MessageContent:
			if t := strings.TrimSpace(d.MessageContent.GetContent()); t != "" {
				texts = append(texts, t)
			}
		case *gmproto.MessageInfo_MediaContent:
			media = append(media, mediaKind(d.MediaContent))
		}
	}
	return strings.Join(texts, "\n"), media
}

type apiConversation struct {
	ID            string           `json:"id"`
	Name          string           `json:"name"`
	Unread        bool             `json:"unread"`
	IsGroup       bool             `json:"is_group"`
	Pinned        bool             `json:"pinned"`
	ReadOnly      bool             `json:"read_only"`
	Snippet       string           `json:"snippet"`
	SnippetFromMe bool             `json:"snippet_from_me"`
	SnippetFrom   string           `json:"snippet_from"`
	Timestamp     int64            `json:"timestamp"`
	Numbers       []string         `json:"numbers"`
	Type          string           `json:"type"`
	Folder        string           `json:"folder"` // inbox, archive, other, or empty when the phone didn't say
	Participants  []apiParticipant `json:"participants"`
}

type apiParticipant struct {
	Name       string `json:"name"`
	Number     string `json:"number"`
	InContacts bool   `json:"in_contacts"`
}

func folderOf(c *gmproto.Conversation) string {
	switch c.GetStatus() {
	case gmproto.ConversationStatus_UNKNOWN_CONVERSATION_STATUS:
		return ""
	case gmproto.ConversationStatus_ACTIVE:
		return "inbox"
	case gmproto.ConversationStatus_ARCHIVED, gmproto.ConversationStatus_KEEP_ARCHIVED:
		return "archive"
	}
	return "other" // trash, spam, blocked
}

func toAPIConversation(c *gmproto.Conversation) apiConversation {
	numbers := []string{}
	people := []apiParticipant{}
	for _, p := range c.GetParticipants() {
		if isSelf(c, p) {
			continue
		}
		n := p.GetFormattedNumber()
		if n == "" {
			n = p.GetID().GetNumber()
		}
		if n != "" {
			numbers = append(numbers, n)
		}
		people = append(people, apiParticipant{Name: p.GetFullName(), Number: n, InContacts: p.GetContactID() != ""})
	}
	typ := "SMS"
	if c.GetType() == gmproto.ConversationType_RCS {
		typ = "RCS"
	}
	lm := c.GetLatestMessage()
	return apiConversation{
		ID:            c.GetConversationID(),
		Name:          c.GetName(),
		Unread:        c.GetUnread(),
		IsGroup:       c.GetIsGroupChat(),
		Pinned:        c.GetPinned(),
		ReadOnly:      c.GetReadOnly(),
		Snippet:       lm.GetDisplayContent(),
		SnippetFromMe: lm.GetFromMe() == 1,
		SnippetFrom:   lm.GetDisplayName(),
		Timestamp:     c.GetLastMessageTimestamp() / 1_000_000,
		Numbers:       numbers,
		Type:          typ,
		Folder:        folderOf(c),
		Participants:  people,
	}
}

type apiMessage struct {
	ID        string   `json:"id"`
	Sender    string   `json:"sender"`
	Text      string   `json:"text"`
	Timestamp int64    `json:"timestamp"`
	FromMe    bool     `json:"from_me"`
	Status    string   `json:"status"`
	Media     []string `json:"media"`

	Attachments []apiAttachment `json:"attachments"`
}

func toAPIMessage(conv *gmproto.Conversation, m *gmproto.Message) apiMessage {
	text, media := messageText(m)
	if text == "" && len(media) > 0 {
		text = strings.Join(media, ", ")
		text = strings.ToUpper(text[:1]) + text[1:]
	}
	fromMe := isFromMe(conv, m)
	sender := "You"
	if !fromMe {
		sender = participantName(conv, m)
	}
	if media == nil {
		media = []string{}
	}
	return apiMessage{
		ID:        m.GetMessageID(),
		Sender:    sender,
		Text:      text,
		Timestamp: m.GetTimestamp() / 1_000_000,
		FromMe:    fromMe,
		Status:    m.GetMessageStatus().GetStatus().String(),
		Media:     media,

		Attachments: toAPIAttachments(m),
	}
}

// pickSIM chooses the SIM to send from: the conversation's own, else the first one.
func pickSIM(conv *gmproto.Conversation) *gmproto.SIMPayload {
	if p := conv.GetSimCard().GetSIMData().GetSIMPayload(); p != nil {
		return p
	}
	mu.Lock()
	defer mu.Unlock()
	for _, s := range sims {
		if p := s.GetSIMData().GetSIMPayload(); p != nil {
			return p
		}
	}
	return nil
}

func messagePart(text string) *gmproto.MessageInfo {
	return &gmproto.MessageInfo{
		Data: &gmproto.MessageInfo_MessageContent{MessageContent: &gmproto.MessageContent{Content: text}},
	}
}

func sendParts(ctx context.Context, c *libgm.Client, conv *gmproto.Conversation, parts ...*gmproto.MessageInfo) error {
	tmpID := util.GenerateTmpID()
	req := &gmproto.SendMessageRequest{
		ConversationID: conv.GetConversationID(),
		MessagePayload: &gmproto.MessagePayload{
			TmpID:          tmpID,
			ConversationID: conv.GetConversationID(),
			ParticipantID:  conv.GetDefaultOutgoingID(),
			TmpID2:         tmpID,
			MessageInfo:    parts,
		},
		SIMPayload: pickSIM(conv),
		TmpID:      tmpID,
	}
	resp, err := c.SendMessage(ctx, req)
	if err != nil {
		return err
	}
	if resp.GetStatus() != gmproto.SendMessageResponse_SUCCESS {
		return fmt.Errorf("the phone reported %s", resp.GetStatus())
	}
	return nil
}

// otherNumber is the other person's number in a one-to-one conversation, which the phone wants
// for deleting and blocking; empty for groups.
// ownNumbers holds the last ten digits of each of the user's SIM numbers, set from the phone's settings.
var ownNumbers atomic.Value

// lastDigits returns the last ten digits of a phone number, for comparing numbers written differently.
func lastDigits(n string) string {
	var b strings.Builder
	for _, r := range n {
		if r >= '0' && r <= '9' {
			b.WriteRune(r)
		}
	}
	d := b.String()
	if len(d) > 10 {
		d = d[len(d)-10:]
	}
	if len(d) < 7 {
		return ""
	}
	return d
}

// isSelf reports whether p is the user. The phone does not always set IsMe, so a participant whose
// number is one of the user's own SIM numbers, or who is the conversation's sending identity, counts too.
func isSelf(conv *gmproto.Conversation, p *gmproto.Participant) bool {
	if p.GetIsMe() {
		return true
	}
	if id := p.GetID().GetParticipantID(); id != "" && id == conv.GetDefaultOutgoingID() {
		return true
	}
	own, _ := ownNumbers.Load().(map[string]bool)
	for _, n := range []string{p.GetID().GetNumber(), p.GetFormattedNumber()} {
		if d := lastDigits(n); d != "" && own[d] {
			return true
		}
	}
	return false
}

func otherNumber(conv *gmproto.Conversation) string {
	if conv.GetIsGroupChat() {
		return ""
	}
	for _, p := range conv.GetParticipants() {
		if p.GetIsVisible() && !isSelf(conv, p) && p.GetID().GetNumber() != "" {
			return p.GetID().GetNumber()
		}
	}
	return ""
}

// conversationAction archives, unarchives, trashes or reports a conversation as spam.
func conversationAction(ctx context.Context, c *libgm.Client, conv *gmproto.Conversation, action string) error {
	id := conv.GetConversationID()
	req := &gmproto.UpdateConversationRequest{ConversationID: id}
	// The conversation reference goes in field 6, which libgm calls DeleteData though archiving uses it too.
	ref := func(withPhone bool) {
		data := &gmproto.DeleteConversationData{ConversationID: id}
		if n := otherNumber(conv); withPhone && n != "" {
			data.Phone = &n
		}
		req.Data = &gmproto.UpdateConversationRequest_DeleteData{DeleteData: data}
	}
	switch action {
	case "archive":
		// Unnamed in libgm; these are what Messages for Web's Archive button sends.  A status update
		// (UpdateData) is accepted by the phone but does nothing.
		req.Action = gmproto.ConversationActionStatus(4)
		ref(false)
	case "unarchive":
		req.Action = gmproto.ConversationActionStatus(3)
		ref(false)
	case "trash":
		req.Action = gmproto.ConversationActionStatus_DELETE
		ref(true)
	case "spam":
		// Google Messages has no spam report without blocking: this is its "Block and report spam"
		req.Action = gmproto.ConversationActionStatus_BLOCK_AND_REPORT
		req.Action5 = &gmproto.ConversationAction5{Field2: true}
		ref(true)
	default:
		return fmt.Errorf("unknown action %q", action)
	}
	resp, err := c.UpdateConversation(ctx, req)
	if err != nil {
		return err
	}
	if !resp.GetSuccess() {
		return errors.New("the phone did not accept the change")
	}
	mu.Lock()
	switch action {
	case "archive":
		conv.Status = gmproto.ConversationStatus_ARCHIVED
	case "unarchive":
		conv.Status = gmproto.ConversationStatus_ACTIVE
	default:
		delete(convCache, id)
	}
	mu.Unlock()
	return nil
}

// ------------------------------------------------------------------ pairing

func setPairing(f func(p *PairingState)) {
	mu.Lock()
	f(&pairing)
	mu.Unlock()
}

func cancelPairing() {
	mu.Lock()
	cancel := pairCancel
	pairCancel = nil
	mu.Unlock()
	if cancel != nil {
		cancel()
	}
}

func beginPairing() (context.Context, error) {
	mu.Lock()
	defer mu.Unlock()
	if cli != nil {
		return nil, errors.New("already paired; unpair first")
	}
	if pairCancel != nil {
		pairCancel()
	}
	ctx, cancel := context.WithCancel(context.Background())
	pairCancel = cancel
	pairing = PairingState{Active: true}
	return ctx, nil
}

func pairingFailed(ctx context.Context, reason string) {
	if ctx.Err() != nil && reason != "cancelled" {
		reason = "cancelled"
	}
	log.Warn().Str("reason", reason).Msg("pairing failed")
	setPairing(func(p *PairingState) { *p = PairingState{Status: reason} })
	if reason != "cancelled" {
		notify("Google Messages pairing failed: "+reason, settings.PlaySound)
	}
}

func pairingSucceeded(c *libgm.Client) {
	saveAuth(c.AuthData)
	c.SetEventHandler(func(any) {})
	c.Disconnect()
	mu.Lock()
	pairing = PairingState{Status: "paired"}
	pairCancel = nil
	mu.Unlock()
	connectSaved()
	notify("Google Messages is now paired with your phone.", settings.PlaySound)
}

func startPairing() error {
	ctx, err := beginPairing()
	if err != nil {
		return err
	}
	c := newClient(libgm.NewAuthData())
	c.SetEventHandler(func(any) {})
	done := make(chan struct{}, 1)
	cb := func(*gmproto.PairedData) { done <- struct{}{} }
	c.PairCallback.Store(&cb)
	if err := c.FetchConfig(ctx); err != nil {
		pairingFailed(ctx, "could not reach Google: "+err.Error())
		return err
	}
	qr, err := c.StartLogin(ctx)
	if err != nil {
		pairingFailed(ctx, err.Error())
		return err
	}
	setPairing(func(p *PairingState) { p.QRData, p.Status = qr, statusWaitScan })
	go func() {
		ticker := time.NewTicker(qrRefreshEvery)
		defer ticker.Stop()
		for i := 0; ; {
			select {
			case <-ctx.Done():
				c.Disconnect()
				pairingFailed(ctx, "cancelled")
				return
			case <-done:
				pairingSucceeded(c)
				return
			case <-ticker.C:
				if i++; i > qrMaxRefreshes {
					c.Disconnect()
					pairingFailed(ctx, "timed out: the code was not scanned")
					return
				}
				newQR, err := c.RefreshPhoneRelay()
				if err != nil {
					c.Disconnect()
					pairingFailed(ctx, err.Error())
					return
				}
				setPairing(func(p *PairingState) { p.QRData = newQR })
			}
		}
	}()
	return nil
}

// pairingAuth recomputes the UKEY2 auth bytes the phone uses for its verification code.
func pairingAuth(ps *libgm.PairingSession) ([]byte, error) {
	var ukey gmproto.Ukey2Message
	if err := proto.Unmarshal(ps.ServerInit.GetData(), &ukey); err != nil {
		return nil, err
	}
	var serverInit gmproto.Ukey2ServerInit
	if err := proto.Unmarshal(ukey.GetMessageData(), &serverInit); err != nil {
		return nil, err
	}
	key := serverInit.GetPublicKey().GetEcP256PublicKey()
	x, y := key.GetX(), key.GetY()
	if len(x) == 33 {
		x = x[1:]
	}
	if len(y) == 33 {
		y = y[1:]
	}
	if len(x) > 32 || len(y) > 32 {
		return nil, errors.New("invalid server key")
	}
	raw := make([]byte, 65)
	raw[0] = 4
	copy(raw[33-len(x):33], x)
	copy(raw[65-len(y):], y)
	pub, err := ecdh.P256().NewPublicKey(raw)
	if err != nil {
		return nil, err
	}
	dh, err := ps.PairingKeyDSA.ECDH(pub)
	if err != nil {
		return nil, err
	}
	shared := sha256.Sum256(dh)
	info := append(append([]byte{}, ps.InitPayload...), ps.ServerInit.GetData()...)
	out := make([]byte, 32)
	if _, err := io.ReadFull(hkdf.New(sha256.New, shared[:], []byte("UKEY2 v1 auth"), info), out); err != nil {
		return nil, err
	}
	return out, nil
}

// pairingNumber is the 3-digit code newer phones show beside the emoji:
// the last three digits of the first 4 auth bytes, read back to front.
func pairingNumber(ps *libgm.PairingSession) string {
	auth, err := pairingAuth(ps)
	if err != nil || len(auth) < 4 {
		return ""
	}
	s := fmt.Sprintf("%03d", binary.BigEndian.Uint32(auth)%1000)
	return string([]byte{s[2], s[1], s[0]})
}

// withSecurityCheck starts pairing, and if Google asks for its browser security check (since
// December 2026 it does for some accounts), has the browser do the check and tries once more.
func withSecurityCheck(start func(*libgm.BotGuardToken) error, check func() (*libgm.BotGuardToken, error)) error {
	err := start(nil)
	if !errors.Is(err, events.ErrAttestationRequired) {
		return err
	}
	token, checkErr := check()
	if checkErr != nil {
		log.Warn().Err(checkErr).Msg("Google's security check in the browser failed")
		return err
	}
	if token == nil {
		return err
	}
	token.Token.IsRetry = 1
	return start(token)
}

// startGooglePairing pairs with the phone on the Google account that was signed in to in the browser,
// which stays open until the phone has been asked, in case Google wants its security check.
func startGooglePairing(ctx context.Context, cookies map[string]string, browser *cdpConn) {
	setPairing(func(p *PairingState) { p.Status = statusContacting })
	ad := libgm.NewAuthData()
	ad.SetCookies(cookies)
	var c *libgm.Client
	var emoji string
	var ps *libgm.PairingSession
	var configErr error
	err := withSecurityCheck(func(token *libgm.BotGuardToken) (err error) {
		c = newClient(ad)
		c.SetEventHandler(func(any) {})
		if configErr = c.FetchConfig(ctx); configErr != nil {
			return configErr
		}
		emoji, ps, err = c.StartGaiaPairing(ctx, ctx, token)
		if err != nil {
			c.Disconnect()
		}
		return err
	}, func() (*libgm.BotGuardToken, error) {
		log.Info().Msg("Google asked for its browser security check")
		setPairing(func(p *PairingState) { p.Status = statusCheck })
		return securityCheck(ctx, browser)
	})
	browser.closeBrowser()
	if configErr != nil {
		pairingFailed(ctx, "could not reach Google: "+configErr.Error())
		return
	}
	if err != nil {
		switch {
		case errors.Is(err, events.ErrAttestationRequired):
			pairingFailed(ctx, "Google asked for an extra security check, and it did not go through. "+
				"Open Google Messages on your phone, then try again in a while")
		case errors.Is(err, events.ErrCallerNoPermission):
			pairingFailed(ctx, "Google does not let this account pair with Google Messages for Web. "+
				"This can happen with work, school and child accounts. Try a personal Google account")
		case errors.Is(err, libgm.ErrPhoneInactive):
			pairingFailed(ctx, "the phone has not used this Google account lately. Open Google Messages on it, "+
				"check that it is signed in with the same Google account, then try again")
		case errors.Is(err, libgm.ErrNoDevicesFound):
			pairingFailed(ctx, "no phone with Google Messages was found on this Google account")
		case errors.Is(err, libgm.ErrPairingInitTimeout):
			pairingFailed(ctx, "the phone did not answer. Check that it is on and has internet")
		default:
			pairingFailed(ctx, err.Error())
		}
		return
	}
	number := pairingNumber(ps)
	setPairing(func(p *PairingState) { p.Emoji, p.Number, p.Status = emoji, number, statusChooseEmoji })
	if _, err = c.FinishGaiaPairing(ctx, ps); err != nil {
		c.Disconnect()
		switch {
		case errors.Is(err, libgm.ErrIncorrectEmoji):
			pairingFailed(ctx, "the wrong emoji was tapped")
		case errors.Is(err, libgm.ErrPairingCancelled):
			pairingFailed(ctx, "it was cancelled on the phone")
		case errors.Is(err, libgm.ErrPairingSuperseded):
			pairingFailed(ctx, "a newer pairing request replaced this one")
		case errors.Is(err, libgm.ErrPairingTimeout):
			pairingFailed(ctx, "the phone was not confirmed in time")
		default:
			pairingFailed(ctx, err.Error())
		}
		return
	}
	pairingSucceeded(c)
}

// ---- Google sign-in through the desktop Chromium (DevTools protocol)

type cdpConn struct {
	ws   *websocket.Conn
	next int
}

func (c *cdpConn) call(method string, params any, out any) error {
	return c.callIn("", method, params, out)
}

// callIn is call for one tab, whose session comes from Target.attachToTarget.
func (c *cdpConn) callIn(session, method string, params any, out any) error {
	c.next++
	id := c.next
	msg := map[string]any{"id": id, "method": method, "params": params}
	if session != "" {
		msg["sessionId"] = session
	}
	if err := c.ws.WriteJSON(msg); err != nil {
		return err
	}
	for {
		var resp struct {
			ID     int             `json:"id"`
			Result json.RawMessage `json:"result"`
			Error  *struct {
				Message string `json:"message"`
			} `json:"error"`
		}
		if err := c.ws.ReadJSON(&resp); err != nil {
			return err
		}
		if resp.ID != id {
			continue
		}
		if resp.Error != nil {
			return errors.New(resp.Error.Message)
		}
		if out != nil {
			return json.Unmarshal(resp.Result, out)
		}
		return nil
	}
}

// closeBrowser closes the sign-in window. The browser may be gone already.
func (c *cdpConn) closeBrowser() {
	_ = c.ws.SetReadDeadline(time.Now().Add(5 * time.Second))
	_ = c.call("Browser.close", map[string]any{}, nil)
	_ = c.ws.Close()
}

// securityCheckPage is where the check runs. A variable so that it can be tested.
var securityCheckPage = "https://messages.google.com/web/config"

// securityCheck has the browser, which is signed in to Google by now, do the check that Google
// Messages for Web does itself. It runs Google's own script on Google's own page.
func securityCheck(ctx context.Context, c *cdpConn) (*libgm.BotGuardToken, error) {
	// a dead or stuck browser must not hang pairing; cancelling must not wait for it either
	_ = c.ws.SetReadDeadline(time.Now().Add(60 * time.Second))
	defer c.ws.SetReadDeadline(time.Time{})
	stop := context.AfterFunc(ctx, func() { _ = c.ws.Close() })
	defer stop()

	var tab struct {
		ID string `json:"targetId"`
	}
	if err := c.call("Target.createTarget", map[string]any{"url": securityCheckPage}, &tab); err != nil {
		return nil, fmt.Errorf("opening a tab: %w", err)
	}
	var session struct {
		ID string `json:"sessionId"`
	}
	if err := c.call("Target.attachToTarget", map[string]any{"targetId": tab.ID, "flatten": true}, &session); err != nil {
		return nil, fmt.Errorf("attaching to the tab: %w", err)
	}
	evaluate := func(js string, out any) error {
		var res struct {
			Result struct {
				Value json.RawMessage `json:"value"`
			} `json:"result"`
			Exception *struct {
				Text string `json:"text"`
			} `json:"exceptionDetails"`
		}
		err := c.callIn(session.ID, "Runtime.evaluate",
			map[string]any{"expression": js, "awaitPromise": true, "returnByValue": true}, &res)
		if err != nil {
			return err
		}
		if res.Exception != nil {
			return errors.New(res.Exception.Text)
		}
		return json.Unmarshal(res.Result.Value, out)
	}
	ready := false
	for i := 0; i < 80 && !ready; i++ {
		// errors here are the page changing under us while it loads
		_ = evaluate("location.href.split('?')[0] === "+strconv.Quote(securityCheckPage)+
			" && document.readyState === 'complete'", &ready)
		if !ready {
			select {
			case <-ctx.Done():
				return nil, ctx.Err()
			case <-time.After(250 * time.Millisecond):
			}
		}
	}
	if !ready {
		return nil, errors.New("the page did not load")
	}
	var answer struct {
		Token string `json:"botguard_token"`
	}
	if err := evaluate(libgm.BotGuardExtractJS, &answer); err != nil {
		return nil, fmt.Errorf("running the check: %w", err)
	}
	return libgm.ParseBotGuardToken(answer.Token)
}

var requiredCookies = []string{"SID", "HSID", "SSID", "APISID", "SAPISID", "OSID"}

func googleCookies(c *cdpConn) (map[string]string, error) {
	var res struct {
		Cookies []struct {
			Name   string `json:"name"`
			Value  string `json:"value"`
			Domain string `json:"domain"`
		} `json:"cookies"`
	}
	if err := c.call("Storage.getCookies", map[string]any{}, &res); err != nil {
		return nil, err
	}
	cookies := map[string]string{}
	for _, ck := range res.Cookies {
		d := strings.TrimPrefix(ck.Domain, ".")
		osid := strings.HasSuffix(ck.Name, "OSID")
		switch {
		case osid && d == "messages.google.com":
			cookies[ck.Name] = ck.Value
		case !osid && d == "google.com":
			cookies[ck.Name] = ck.Value
		}
	}
	return cookies, nil
}

func waitForSignIn(ctx context.Context, port int) (map[string]string, *cdpConn, error) {
	started := time.Now()
	deadline := started.Add(signInTimeout)
	var wsURL string
	for wsURL == "" {
		var v struct {
			WS string `json:"webSocketDebuggerUrl"`
		}
		resp, err := http.Get(fmt.Sprintf("http://127.0.0.1:%d/json/version", port))
		if err == nil {
			err = json.NewDecoder(resp.Body).Decode(&v)
			resp.Body.Close()
			wsURL = v.WS
		}
		if wsURL == "" {
			if time.Since(started) > 30*time.Second {
				return nil, nil, errors.New("the browser did not start")
			}
			select {
			case <-ctx.Done():
				return nil, nil, ctx.Err()
			case <-time.After(time.Second):
			}
		}
	}
	ws, _, err := websocket.DefaultDialer.DialContext(ctx, wsURL, nil)
	if err != nil {
		return nil, nil, errors.New("the browser did not start")
	}
	conn := &cdpConn{ws: ws}
	signedIn := false
	defer func() {
		if !signedIn {
			ws.Close()
		}
	}()
	for {
		cookies, err := googleCookies(conn)
		if err != nil {
			return nil, nil, errors.New("the browser was closed before sign-in finished")
		}
		ok := true
		for _, name := range requiredCookies {
			if cookies[name] == "" {
				ok = false
			}
		}
		if ok {
			signedIn = true
			return cookies, conn, nil
		}
		if time.Now().After(deadline) {
			return nil, nil, errors.New("sign-in was not finished in time")
		}
		select {
		case <-ctx.Done():
			return nil, nil, ctx.Err()
		case <-time.After(2 * time.Second):
		}
	}
}

func startBrowserPairing(port int) error {
	ctx, err := beginPairing()
	if err != nil {
		return err
	}
	setPairing(func(p *PairingState) { p.Status = statusSignIn })
	go func() {
		cookies, browser, err := waitForSignIn(ctx, port)
		if err != nil {
			pairingFailed(ctx, err.Error())
			return
		}
		log.Info().Msg("got Google sign-in from the browser")
		startGooglePairing(ctx, cookies, browser)
	}()
	return nil
}

// ------------------------------------------------------------------ HTTP API

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

func fail(w http.ResponseWriter, code int, err error) {
	writeJSON(w, code, map[string]string{"error": err.Error()})
}

func lanQRURL() string {
	_, port, _ := net.SplitHostPort(qrListen)
	if conn, err := net.Dial("udp", "8.8.8.8:80"); err == nil {
		defer conn.Close()
		return fmt.Sprintf("http://%s:%s/", conn.LocalAddr().(*net.UDPAddr).IP, port)
	}
	return "http://this-btspeak:" + port + "/"
}

func apiHandler() http.Handler {
	mux := http.NewServeMux()
	ctxFor := func(r *http.Request) (context.Context, context.CancelFunc) {
		return context.WithTimeout(r.Context(), 60*time.Second)
	}
	decode := func(r *http.Request, v any) error { return json.NewDecoder(r.Body).Decode(v) }

	mux.HandleFunc("GET /status", func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		p := pairing
		p.QRPage = lanQRURL()
		simList := []map[string]string{}
		for _, s := range sims {
			d := s.GetSIMData()
			simList = append(simList, map[string]string{"carrier": d.GetCarrierName(), "number": d.GetFormattedPhoneNumber()})
		}
		st := map[string]any{
			"paired":           cli != nil,
			"connected":        cli != nil && listenOK && cli.IsConnected(),
			"phone_responding": phoneResponding,
			"battery_low":      batteryLow,
			"last_error":       lastError,
			"pairing":          p,
			"sims":             simList,
		}
		mu.Unlock()
		writeJSON(w, 200, st)
	})

	// GET /events?after=N&wait=S waits up to S seconds for events numbered above N.  after=-1 only
	// returns the current number, so a client starting up does not hear old news.  An after beyond the
	// current number means the daemon restarted since the client last asked, so it gets everything.
	mux.HandleFunc("GET /events", func(w http.ResponseWriter, r *http.Request) {
		after, err := strconv.ParseInt(r.URL.Query().Get("after"), 10, 64)
		if err != nil {
			after = -1
		}
		wait, _ := strconv.Atoi(r.URL.Query().Get("wait"))
		if wait <= 0 || wait > 60 {
			wait = 25
		}
		timeout := time.After(time.Duration(wait) * time.Second)
		for {
			evMu.Lock()
			seq, wake := evSeq, evWake
			if after > seq {
				after = 0
			}
			out := []apiEvent{}
			if after >= 0 {
				for _, e := range evList {
					if e.Seq > after {
						out = append(out, e)
					}
				}
			}
			evMu.Unlock()
			if after < 0 || len(out) > 0 {
				writeJSON(w, 200, map[string]any{"seq": seq, "events": out})
				return
			}
			select {
			case <-wake:
			case <-timeout:
				writeJSON(w, 200, map[string]any{"seq": seq, "events": out})
				return
			case <-r.Context().Done():
				return
			}
		}
	})

	mux.HandleFunc("GET /conversations", func(w http.ResponseWriter, r *http.Request) {
		c, err := readyClient()
		if err != nil {
			fail(w, 409, err)
			return
		}
		count, _ := strconv.Atoi(r.URL.Query().Get("count"))
		if count <= 0 || count > 200 {
			count = 50
		}
		folder := gmproto.ListConversationsRequest_INBOX
		if r.URL.Query().Get("folder") == "archive" {
			folder = gmproto.ListConversationsRequest_ARCHIVE
		}
		ctx, cancel := ctxFor(r)
		defer cancel()
		resp, err := c.ListConversations(ctx, &gmproto.ListConversationsRequest{Count: int64(count), Folder: folder})
		if err != nil {
			fail(w, 502, err)
			return
		}
		out := []apiConversation{}
		mu.Lock()
		for _, conv := range resp.GetConversations() {
			if conv.GetConversationID() == "" {
				continue
			}
			convCache[conv.ConversationID] = conv
			out = append(out, toAPIConversation(conv))
		}
		mu.Unlock()
		sort.SliceStable(out, func(i, j int) bool {
			if out[i].Pinned != out[j].Pinned {
				return out[i].Pinned
			}
			return out[i].Timestamp > out[j].Timestamp
		})
		writeJSON(w, 200, out)
	})

	mux.HandleFunc("GET /messages", func(w http.ResponseWriter, r *http.Request) {
		c, err := readyClient()
		if err != nil {
			fail(w, 409, err)
			return
		}
		id := r.URL.Query().Get("conversation")
		count, _ := strconv.Atoi(r.URL.Query().Get("count"))
		if count <= 0 || count > 200 {
			count = 30
		}
		conv := getConv(c, id)
		if conv == nil {
			fail(w, 404, errors.New("conversation not found"))
			return
		}
		ctx, cancel := ctxFor(r)
		defer cancel()
		resp, err := c.FetchMessages(ctx, id, int64(count), nil)
		if err != nil {
			fail(w, 502, err)
			return
		}
		msgs := resp.GetMessages()
		sort.SliceStable(msgs, func(i, j int) bool { return msgs[i].GetTimestamp() < msgs[j].GetTimestamp() })
		out := []apiMessage{}
		for _, m := range msgs {
			if m.GetMessageID() == "" {
				continue
			}
			out = append(out, toAPIMessage(conv, m))
		}
		writeJSON(w, 200, map[string]any{"conversation": toAPIConversation(conv), "messages": out})
	})

	mux.HandleFunc("GET /attachment", handleGetAttachment)

	mux.HandleFunc("POST /markread", func(w http.ResponseWriter, r *http.Request) {
		c, err := readyClient()
		if err != nil {
			fail(w, 409, err)
			return
		}
		var body struct{ Conversation, Message string }
		if err := decode(r, &body); err != nil {
			fail(w, 400, err)
			return
		}
		ctx, cancel := ctxFor(r)
		defer cancel()
		if err := c.MarkRead(ctx, body.Conversation, body.Message); err != nil {
			fail(w, 502, err)
			return
		}
		mu.Lock()
		if conv := convCache[body.Conversation]; conv != nil {
			conv.Unread = false
		}
		mu.Unlock()
		writeJSON(w, 200, map[string]string{"result": "ok"})
	})

	mux.HandleFunc("POST /send", func(w http.ResponseWriter, r *http.Request) {
		c, err := readyClient()
		if err != nil {
			fail(w, 409, err)
			return
		}
		// File is the path of a file on this computer. Text and File may go together, except that
		// chat (RCS) messages can't hold both, so the app sends them one after the other there.
		var body struct{ Conversation, Text, File string }
		if err := decode(r, &body); err != nil || (strings.TrimSpace(body.Text) == "" && body.File == "") {
			fail(w, 400, errors.New("nothing to send"))
			return
		}
		conv := getConv(c, body.Conversation)
		if conv == nil {
			fail(w, 404, errors.New("conversation not found"))
			return
		}
		var parts []*gmproto.MessageInfo
		if body.File != "" {
			upCtx, upCancel := context.WithTimeout(r.Context(), transferTimeout)
			defer upCancel()
			mc, err := uploadFile(upCtx, c, body.File)
			if err != nil {
				fail(w, 502, err)
				return
			}
			parts = append(parts, &gmproto.MessageInfo{Data: &gmproto.MessageInfo_MediaContent{MediaContent: mc}})
		}
		if strings.TrimSpace(body.Text) != "" {
			parts = append(parts, messagePart(body.Text))
		}
		ctx, cancel := ctxFor(r)
		defer cancel()
		if err := sendParts(ctx, c, conv, parts...); err != nil {
			fail(w, 502, err)
			return
		}
		writeJSON(w, 200, map[string]string{"result": "ok"})
	})

	mux.HandleFunc("POST /conversation", func(w http.ResponseWriter, r *http.Request) {
		c, err := readyClient()
		if err != nil {
			fail(w, 409, err)
			return
		}
		var body struct{ Conversation, Action string }
		if err := decode(r, &body); err != nil {
			fail(w, 400, err)
			return
		}
		conv := getConv(c, body.Conversation)
		if conv == nil {
			fail(w, 404, errors.New("conversation not found"))
			return
		}
		ctx, cancel := ctxFor(r)
		defer cancel()
		if err := conversationAction(ctx, c, conv, body.Action); err != nil {
			fail(w, 502, err)
			return
		}
		writeJSON(w, 200, map[string]string{"result": "ok"})
	})

	mux.HandleFunc("POST /start", func(w http.ResponseWriter, r *http.Request) {
		c, err := readyClient()
		if err != nil {
			fail(w, 409, err)
			return
		}
		var body struct{ Numbers []string }
		if err := decode(r, &body); err != nil || len(body.Numbers) == 0 {
			fail(w, 400, errors.New("no phone number given"))
			return
		}
		req := &gmproto.GetOrCreateConversationRequest{}
		for _, n := range body.Numbers {
			req.Numbers = append(req.Numbers, &gmproto.ContactNumber{MysteriousInt: 2, Number: n, Number2: n})
		}
		ctx, cancel := ctxFor(r)
		defer cancel()
		resp, err := c.GetOrCreateConversation(ctx, req)
		if err != nil {
			fail(w, 502, err)
			return
		}
		conv := resp.GetConversation()
		if conv.GetConversationID() == "" {
			fail(w, 502, fmt.Errorf("the phone could not open that conversation (%s)", resp.GetStatus()))
			return
		}
		mu.Lock()
		convCache[conv.ConversationID] = conv
		mu.Unlock()
		writeJSON(w, 200, toAPIConversation(conv))
	})

	mux.HandleFunc("GET /contacts", func(w http.ResponseWriter, r *http.Request) {
		c, err := readyClient()
		if err != nil {
			fail(w, 409, err)
			return
		}
		ctx, cancel := ctxFor(r)
		defer cancel()
		resp, err := c.ListContacts(ctx, "")
		if err != nil {
			fail(w, 502, err)
			return
		}
		type contact struct {
			Name      string `json:"name"`
			Number    string `json:"number"`
			Formatted string `json:"formatted"`
		}
		out := []contact{}
		for _, ct := range resp.GetContacts() {
			num := ct.GetNumber()
			if num.GetNumber() == "" {
				continue
			}
			out = append(out, contact{ct.GetName(), num.GetNumber(), num.GetFormattedNumber()})
		}
		sort.SliceStable(out, func(i, j int) bool { return strings.ToLower(out[i].Name) < strings.ToLower(out[j].Name) })
		writeJSON(w, 200, out)
	})

	mux.HandleFunc("GET /settings", func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		s := settings
		mu.Unlock()
		writeJSON(w, 200, s)
	})

	mux.HandleFunc("POST /settings", func(w http.ResponseWriter, r *http.Request) {
		var body map[string]bool
		if err := decode(r, &body); err != nil {
			fail(w, 400, err)
			return
		}
		mu.Lock()
		oldAlerts := settings.PhoneAlerts
		for k, v := range body {
			switch k {
			case "announce":
				settings.Announce = v
			case "speak_text":
				settings.SpeakText = v
			case "play_sound":
				settings.PlaySound = v
			case "phone_alerts":
				settings.PhoneAlerts = v
			}
		}
		s := settings
		c, ready := cli, listenOK
		mu.Unlock()
		saveSettings()
		if s.PhoneAlerts != oldAlerts && c != nil && ready {
			// libgm reads the ping interval when polling starts, so reconnect to apply it.
			c.SetPingInterval(pingInterval(s.PhoneAlerts))
			c.SkipPresenceAck.Store(s.PhoneAlerts)
			go func() {
				if err := c.Reconnect(context.Background()); err != nil {
					log.Err(err).Msg("reconnect after phone alerts change")
				}
			}()
		}
		writeJSON(w, 200, s)
	})

	mux.HandleFunc("POST /pair", func(w http.ResponseWriter, r *http.Request) {
		if err := startPairing(); err != nil {
			fail(w, 409, err)
			return
		}
		writeJSON(w, 200, map[string]string{"result": "ok"})
	})

	mux.HandleFunc("POST /pair/browser", func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Port int `json:"port"`
		}
		if err := decode(r, &body); err != nil || body.Port == 0 {
			fail(w, 400, errors.New("no browser port given"))
			return
		}
		if err := startBrowserPairing(body.Port); err != nil {
			fail(w, 409, err)
			return
		}
		writeJSON(w, 200, map[string]string{"result": "ok"})
	})

	mux.HandleFunc("POST /pair/cancel", func(w http.ResponseWriter, r *http.Request) {
		cancelPairing()
		setPairing(func(p *PairingState) { *p = PairingState{Status: "cancelled"} })
		writeJSON(w, 200, map[string]string{"result": "ok"})
	})

	mux.HandleFunc("POST /unpair", func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		c := cli
		mu.Unlock()
		if c != nil {
			ctx, cancel := ctxFor(r)
			if err := c.Unpair(ctx); err != nil {
				log.Warn().Err(err).Msg("unpair request failed; forgetting the session anyway")
			}
			cancel()
		}
		forgetSession()
		mu.Lock()
		lastError = ""
		mu.Unlock()
		writeJSON(w, 200, map[string]string{"result": "ok"})
	})
	return mux
}

// qrHandler serves the pairing QR code to other devices on the local network.
func qrHandler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /qr.png", func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		data := pairing.QRData
		mu.Unlock()
		if data == "" {
			http.NotFound(w, r)
			return
		}
		png, err := qrcode.Encode(data, qrcode.Medium, 400)
		if err != nil {
			http.Error(w, err.Error(), 500)
			return
		}
		w.Header().Set("Content-Type", "image/png")
		w.Header().Set("Cache-Control", "no-store")
		_, _ = w.Write(png)
	})
	mux.HandleFunc("GET /{$}", func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		p := pairing
		mu.Unlock()
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		body := "<p>No QR pairing is in progress. Start pairing from the Google Messages app.</p>"
		if p.Active && p.QRData != "" {
			body = fmt.Sprintf(`<p><img src="qr.png?t=%d" alt="Pairing QR code" width="400" height="400"></p>`+
				`<p>On your Android phone open Google Messages, tap your profile picture, then Device pairing, `+
				`then QR code scanner, and scan this code. The page refreshes by itself.</p>`, time.Now().Unix())
		} else if p.Status != "" {
			body = "<p>Pairing: " + html.EscapeString(p.Status) + "</p>"
		}
		fmt.Fprintf(w, `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta http-equiv="refresh" content="10">`+
			`<title>Google Messages pairing</title></head><body><h1>Google Messages pairing</h1>%s</body></html>`, body)
	})
	return mux
}

// ------------------------------------------------------------------ main

func main() {
	home, _ := os.UserHomeDir()
	listen := flag.String("listen", "127.0.0.1:8767", "local API address")
	flag.StringVar(&qrListen, "qr-listen", "0.0.0.0:8766", "pairing QR page address (local network)")
	flag.StringVar(&dataDir, "data", filepath.Join(home, ".local", "share", "gmessages"), "data directory")
	flag.StringVar(&notifyScript, "notify", "", "notifier script run as: python3 SCRIPT [--no-sound] TEXT")
	flag.Parse()

	log = zerolog.New(zerolog.ConsoleWriter{Out: os.Stderr, NoColor: true, TimeFormat: "2006-01-02 15:04:05"}).
		Level(zerolog.InfoLevel).With().Timestamp().Logger()
	if err := os.MkdirAll(dataDir, 0o700); err != nil {
		log.Fatal().Err(err).Msg("data directory")
	}
	if err := makeToken(); err != nil {
		log.Fatal().Err(err).Msg("api token")
	}
	loadSettings()
	connectSaved()

	go func() {
		if err := http.ListenAndServe(qrListen, qrHandler()); err != nil {
			log.Warn().Err(err).Msg("QR page server stopped")
		}
	}()
	log.Info().Str("addr", *listen).Msg("API listening")
	if err := http.ListenAndServe(*listen, requireToken(apiHandler())); err != nil {
		log.Fatal().Err(err).Msg("fatal listen error")
	}
}
