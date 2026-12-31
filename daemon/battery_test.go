package main

import (
	"testing"

	"go.mau.fi/mautrix-gmessages/pkg/libgm"
	"go.mau.fi/mautrix-gmessages/pkg/libgm/gmproto"
)

func TestBatteryAlerts(t *testing.T) {
	c := &libgm.Client{}
	cli = c
	defer func() { cli, batteryLow = nil, false }()
	evMu.Lock()
	start := len(evList)
	evMu.Unlock()
	for _, a := range []gmproto.AlertType{
		gmproto.AlertType_MOBILE_BATTERY_RESTORED, // was never low: nothing to say
		gmproto.AlertType_MOBILE_BATTERY_LOW,
		gmproto.AlertType_MOBILE_BATTERY_LOW, // repeated
		gmproto.AlertType_MOBILE_WIFI_CONNECTION,
		gmproto.AlertType_MOBILE_BATTERY_RESTORED,
	} {
		handleEvent(c, &gmproto.UserAlertEvent{AlertType: a})
	}
	evMu.Lock()
	defer evMu.Unlock()
	got := evList[start:]
	if len(got) != 2 || got[0].Kind != "battery" || !got[0].BatteryLow || got[1].Kind != "battery" || got[1].BatteryLow {
		t.Fatalf("got %+v", got)
	}
}
