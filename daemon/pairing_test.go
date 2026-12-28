package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"

	"github.com/gorilla/websocket"
	"go.mau.fi/mautrix-gmessages/pkg/libgm"
	"go.mau.fi/mautrix-gmessages/pkg/libgm/events"
	"go.mau.fi/mautrix-gmessages/pkg/libgm/gmproto"
)

func testToken() *libgm.BotGuardToken {
	return &libgm.BotGuardToken{Token: &gmproto.BotGuardToken{Snapshot: "x"}}
}

func TestWithSecurityCheck(t *testing.T) {
	// how libgm hands over Google's refusal
	asked := fmt.Errorf("failed to prepare gaia pairing: %w", events.ErrAttestationRequired)
	refused := fmt.Errorf("failed to prepare gaia pairing: %w", events.ErrCallerNoPermission)
	for _, tc := range []struct {
		name           string
		answers        []error
		token          *libgm.BotGuardToken
		checkErr       error
		want           error
		starts, checks int
	}{
		{"not asked", []error{nil}, testToken(), nil, nil, 1, 0},
		{"asked, passes", []error{asked, nil}, testToken(), nil, nil, 2, 1},
		{"asked twice", []error{asked, asked}, testToken(), nil, events.ErrAttestationRequired, 2, 1},
		{"check fails", []error{asked}, nil, errors.New("no"), events.ErrAttestationRequired, 1, 1},
		{"no token", []error{asked}, nil, nil, events.ErrAttestationRequired, 1, 1},
		{"account not allowed", []error{refused}, testToken(), nil, events.ErrCallerNoPermission, 1, 0},
	} {
		starts, checks := 0, 0
		err := withSecurityCheck(func(token *libgm.BotGuardToken) error {
			starts++
			if (starts == 2) != (token != nil && token.Token.IsRetry == 1) {
				t.Errorf("%s: wrong token on try %d", tc.name, starts)
			}
			return tc.answers[starts-1]
		}, func() (*libgm.BotGuardToken, error) {
			checks++
			return tc.token, tc.checkErr
		})
		if !errors.Is(err, tc.want) || starts != tc.starts || checks != tc.checks {
			t.Errorf("%s: got %v after %d tries and %d checks", tc.name, err, starts, checks)
		}
	}
	if errors.Is(refused, events.ErrAttestationRequired) {
		t.Error("a plain refusal must not look like a request for the check")
	}
}

// Runs the check in a real, hidden, signed-out browser:  GM_TEST_BROWSER=path/to/chrome.exe go test .
func TestSecurityCheckInBrowser(t *testing.T) {
	exe := os.Getenv("GM_TEST_BROWSER")
	if exe == "" {
		t.Skip("GM_TEST_BROWSER is not set")
	}
	cmd := exec.Command(exe, "--headless=new", "--remote-debugging-port=9377", "--remote-debugging-address=127.0.0.1",
		"--user-data-dir="+t.TempDir(), "--no-first-run", "about:blank")
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	defer func() { _ = cmd.Process.Kill(); _ = cmd.Wait(); time.Sleep(time.Second) }()
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	// not signed in, so this gives up after finding the browser; it has started by then
	if _, _, err := waitForSignIn(ctx, 9377); err == nil {
		t.Fatal("a fresh browser cannot be signed in")
	}
	dial := func() *cdpConn {
		ws, _, err := websocket.DefaultDialer.Dial(browserSocket(t, 9377), nil)
		if err != nil {
			t.Fatal(err)
		}
		return &cdpConn{ws: ws}
	}

	_, err := securityCheck(context.Background(), dial())
	t.Log("signed out:", err)
	var clientErr libgm.BotGuardClientError
	if !errors.As(err, &clientErr) {
		t.Errorf("signed out: Google's page or script did not answer: %v", err)
	}

	// The same script with a made-up address in place of the missing account, to see that this
	// browser can produce a token at all.  The token goes nowhere.
	real := libgm.BotGuardExtractJS
	defer func() { libgm.BotGuardExtractJS = real }()
	libgm.BotGuardExtractJS = strings.Replace(real, "config[4]?.[1]", `"nobody@example.com"`, 1)
	token, err := securityCheck(context.Background(), dial())
	if err != nil {
		t.Errorf("no token: %v", err)
	} else {
		t.Logf("token of %d characters, headers %v", len(token.Token.Snapshot), token.Headers)
	}

	// cancelling must not wait for the browser
	ctx2, cancel2 := context.WithCancel(context.Background())
	time.AfterFunc(50*time.Millisecond, cancel2)
	begin := time.Now()
	if _, err = securityCheck(ctx2, dial()); err == nil || time.Since(begin) > 2*time.Second {
		t.Errorf("cancelling: %v after %v", err, time.Since(begin))
	}

	dial().closeBrowser()
}

func browserSocket(t *testing.T, port int) string {
	resp, err := http.Get(fmt.Sprintf("http://127.0.0.1:%d/json/version", port))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var v struct {
		WS string `json:"webSocketDebuggerUrl"`
	}
	if err = json.NewDecoder(resp.Body).Decode(&v); err != nil {
		t.Fatal(err)
	}
	return v.WS
}
