// devices 子命令：设备台账维护。
package command

import (
	"encoding/json"
	"fmt"
	"hexchora/cli/internal/cli"
	"hexchora/cli/internal/cpapi"
	"net/url"
	"strings"
)

var devicesSetMacSpec = cmdSpec{
	usage:    devicesSetMacUsage,
	minPos:   2,
	maxPos:   2,
	posNames: []string{"old-mac", "new-mac"},
}

func cmdDevices(args []string) {
	if groupHelp("devices", args, devicesGroupUsage) {
		return
	}
	switch args[0] {
	case "set-mac":
		devicesSetMac(args[1:])
	default:
		cli.UsageError(devicesGroupUsage, fmt.Errorf("unknown devices subcommand: %s", args[0]))
	}
}

func devicesSetMac(args []string) {
	p, help := mustParse(args, devicesSetMacSpec)
	if help {
		return
	}
	oldMAC := strings.TrimSpace(p.pos[0])
	newMAC := strings.TrimSpace(p.pos[1])
	if oldMAC == "" || newMAC == "" {
		cli.UsageError(devicesSetMacUsage, fmt.Errorf("MAC addresses must not be empty"))
	}
	if oldMAC == newMAC {
		cli.UsageError(devicesSetMacUsage, fmt.Errorf("old and new MAC must differ"))
	}
	var out map[string]any
	if err := json.Unmarshal(cpapi.Do("PUT", "/devices/"+url.PathEscape(oldMAC)+"/mac",
		map[string]string{"mac": newMAC}), &out); err != nil {
		cli.Fatal("parse device response: %v", err)
	}
	fmt.Printf("%s: device MAC changed to %s\n", oldMAC, newMAC)
	cli.PrintJSON(out)
}
