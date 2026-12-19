// agents nvmeof 子命令组：存储节点 NVMe-oF 资源（volume/port/subsystem/namespace/host/grant/port_link）
// 的查询、创建、删除、授权、凭据轮换、踢会话、重试、采纳与操作记录。
package command

import (
	"encoding/json"
	"fmt"
	"kurrent/cli/internal/cli"
	"kurrent/cli/internal/cpapi"
	"kurrent/cli/internal/validate"
	"net"
	"net/url"
	"os"
	"strconv"
	"strings"
	"text/tabwriter"
)

const nvmeofGroupUsage = `Usage:
  kurrent agents nvmeof show <agent-id> [-o table|json]
  kurrent agents nvmeof retry <agent-id>
  kurrent agents nvmeof volumes create <agent-id> --name NAME (--size SIZE | --master MASTER)
  kurrent agents nvmeof volumes delete <agent-id> <name>
  kurrent agents nvmeof ports create <agent-id> --port-id ID --trsvcid PORT [--traddr ADDR] [--adrfam ipv4|ipv6]
  kurrent agents nvmeof ports delete <agent-id> <port-id>
  kurrent agents nvmeof subsystems create <agent-id> <nqn>
  kurrent agents nvmeof subsystems delete <agent-id> <nqn>
  kurrent agents nvmeof subsystems kick <agent-id> <nqn>
  kurrent agents nvmeof namespaces create <agent-id> <nqn> --nsid N --volume VOLUME
  kurrent agents nvmeof namespaces delete <agent-id> <nqn> <nsid>
  kurrent agents nvmeof hosts create <agent-id> --hostnqn NQN [--credential-source local|worker:ID] (--secret-file FILE | --secret-stdin | --generate)
  kurrent agents nvmeof hosts set-credential <agent-id> <hostnqn> (--secret-file FILE | --secret-stdin | --generate)
  kurrent agents nvmeof hosts delete <agent-id> <hostnqn>
  kurrent agents nvmeof grants add <agent-id> <nqn> <hostnqn>
  kurrent agents nvmeof grants remove <agent-id> <nqn> <hostnqn>
  kurrent agents nvmeof port-links add <agent-id> <port-id> <nqn>
  kurrent agents nvmeof port-links remove <agent-id> <port-id> <nqn>
  kurrent agents nvmeof adopt <agent-id> <kind> <id> [--credential-source local|worker:ID] [--secret-file FILE | --secret-stdin]
  kurrent agents nvmeof discard <agent-id> <kind> <id>
  kurrent agents nvmeof operations <agent-id> [--operation-id ID] [--resource-kind KIND] [--resource-id ID]
                                  [--actor ACTOR] [--status STATUS] [--op OP] [--since N] [--limit N]
                                  [--order asc|desc] [-o table|json]

Resources live under /agents/<agent-id>/nvmeof. System-owned resources are read-only
for configuration; use retry and kick for recovery, or the owning Worker/system-disk
workflow for changes. Secrets are supplied from files or stdin, or generated locally, never from the command line.`

var (
	nvmeofShowSpec = cmdSpec{
		usage:  nvmeofGroupUsage,
		flags:  []flagSpec{{name: "output", aliases: []string{"o"}, kind: flagString}},
		minPos: 1, maxPos: 1, posNames: []string{"agent_id"},
	}
	nvmeofRetrySpec        = cmdSpec{usage: nvmeofGroupUsage, minPos: 1, maxPos: 1, posNames: []string{"agent_id"}}
	nvmeofVolumeCreateSpec = cmdSpec{
		usage: nvmeofGroupUsage,
		flags: []flagSpec{
			{name: "name", kind: flagString, required: true},
			{name: "size", kind: flagString},
			{name: "master", kind: flagString},
		},
		minPos: 1, maxPos: 1, posNames: []string{"agent_id"},
	}
	nvmeofVolumeDeleteSpec = cmdSpec{usage: nvmeofGroupUsage, minPos: 2, maxPos: 2, posNames: []string{"agent_id", "name"}}
	nvmeofPortCreateSpec   = cmdSpec{
		usage: nvmeofGroupUsage,
		flags: []flagSpec{
			{name: "port-id", kind: flagString, required: true},
			{name: "trsvcid", kind: flagString, required: true},
			{name: "traddr", kind: flagString},
			{name: "adrfam", kind: flagString},
		},
		minPos: 1, maxPos: 1, posNames: []string{"agent_id"},
	}
	nvmeofPortDeleteSpec      = cmdSpec{usage: nvmeofGroupUsage, minPos: 2, maxPos: 2, posNames: []string{"agent_id", "port_id"}}
	nvmeofSubsystemCreateSpec = cmdSpec{usage: nvmeofGroupUsage, minPos: 2, maxPos: 2, posNames: []string{"agent_id", "nqn"}}
	nvmeofSubsystemDeleteSpec = cmdSpec{usage: nvmeofGroupUsage, minPos: 2, maxPos: 2, posNames: []string{"agent_id", "nqn"}}
	nvmeofSubsystemKickSpec   = cmdSpec{usage: nvmeofGroupUsage, minPos: 2, maxPos: 2, posNames: []string{"agent_id", "nqn"}}
	nvmeofNamespaceCreateSpec = cmdSpec{
		usage: nvmeofGroupUsage,
		flags: []flagSpec{
			{name: "nsid", kind: flagString, required: true},
			{name: "volume", kind: flagString, required: true},
		},
		minPos: 2, maxPos: 2, posNames: []string{"agent_id", "nqn"},
	}
	nvmeofNamespaceDeleteSpec = cmdSpec{usage: nvmeofGroupUsage, minPos: 3, maxPos: 3, posNames: []string{"agent_id", "nqn", "nsid"}}
	nvmeofHostCreateSpec      = cmdSpec{
		usage: nvmeofGroupUsage,
		flags: []flagSpec{
			{name: "hostnqn", kind: flagString, required: true},
			{name: "credential-source", kind: flagString},
			{name: "secret-file", kind: flagString},
			{name: "secret-stdin", kind: flagBool},
			{name: "generate", kind: flagBool},
		},
		minPos: 1, maxPos: 1, posNames: []string{"agent_id"},
	}
	nvmeofHostSecretSpec = cmdSpec{
		usage: nvmeofGroupUsage,
		flags: []flagSpec{
			{name: "secret-file", kind: flagString},
			{name: "secret-stdin", kind: flagBool},
			{name: "generate", kind: flagBool},
		},
		minPos: 2, maxPos: 2, posNames: []string{"agent_id", "hostnqn"},
	}
	nvmeofHostDeleteSpec     = cmdSpec{usage: nvmeofGroupUsage, minPos: 2, maxPos: 2, posNames: []string{"agent_id", "hostnqn"}}
	nvmeofGrantAddSpec       = cmdSpec{usage: nvmeofGroupUsage, minPos: 3, maxPos: 3, posNames: []string{"agent_id", "nqn", "hostnqn"}}
	nvmeofGrantRemoveSpec    = cmdSpec{usage: nvmeofGroupUsage, minPos: 3, maxPos: 3, posNames: []string{"agent_id", "nqn", "hostnqn"}}
	nvmeofPortLinkAddSpec    = cmdSpec{usage: nvmeofGroupUsage, minPos: 3, maxPos: 3, posNames: []string{"agent_id", "port_id", "nqn"}}
	nvmeofPortLinkRemoveSpec = cmdSpec{usage: nvmeofGroupUsage, minPos: 3, maxPos: 3, posNames: []string{"agent_id", "port_id", "nqn"}}
	nvmeofAdoptSpec          = cmdSpec{
		usage: nvmeofGroupUsage,
		flags: []flagSpec{
			{name: "credential-source", kind: flagString},
			{name: "secret-file", kind: flagString},
			{name: "secret-stdin", kind: flagBool},
		},
		minPos: 3, maxPos: 3, posNames: []string{"agent_id", "kind", "id"},
	}
	nvmeofDiscardSpec    = cmdSpec{usage: nvmeofGroupUsage, minPos: 3, maxPos: 3, posNames: []string{"agent_id", "kind", "id"}}
	nvmeofOperationsSpec = cmdSpec{
		usage: nvmeofGroupUsage,
		flags: []flagSpec{
			{name: "operation-id", kind: flagString},
			{name: "resource-kind", kind: flagString},
			{name: "resource-id", kind: flagString},
			{name: "actor", kind: flagString},
			{name: "status", kind: flagString},
			{name: "op", kind: flagString},
			{name: "since", kind: flagString},
			{name: "limit", kind: flagString},
			{name: "order", kind: flagString},
			{name: "output", aliases: []string{"o"}, kind: flagString},
		},
		minPos: 1, maxPos: 1, posNames: []string{"agent_id"},
	}
)

func cmdAgentsNvmeof(args []string) {
	if groupHelp("agents nvmeof", args, nvmeofGroupUsage) {
		return
	}
	switch args[0] {
	case "show":
		nvmeofShow(args[1:])
	case "retry":
		nvmeofRetry(args[1:])
	case "volumes":
		nvmeofVolumes(args[1:])
	case "ports":
		nvmeofPorts(args[1:])
	case "subsystems":
		nvmeofSubsystems(args[1:])
	case "namespaces":
		nvmeofNamespaces(args[1:])
	case "hosts":
		nvmeofHosts(args[1:])
	case "grants":
		nvmeofGrants(args[1:])
	case "port-links":
		nvmeofPortLinks(args[1:])
	case "adopt":
		nvmeofAdopt(args[1:])
	case "discard":
		nvmeofDiscard(args[1:])
	case "operations":
		nvmeofOperations(args[1:])
	default:
		cli.UsageError(nvmeofGroupUsage, fmt.Errorf("unknown agents nvmeof subcommand: %s", args[0]))
	}
}

func nvmeofBase(agentID string) string {
	return "/agents/" + url.PathEscape(agentID) + "/nvmeof"
}

func nvmeofAgentID(raw string) string {
	id, err := validate.ValidateAgentID(strings.TrimSpace(raw))
	if err != nil {
		cli.UsageError(nvmeofGroupUsage, err)
	}
	return id
}

func nvmeofDo(method, path string, body any) map[string]any {
	data := cpapi.Do(method, path, body)
	var out map[string]any
	if len(data) > 0 {
		if err := json.Unmarshal(data, &out); err != nil {
			cli.Fatal("parse response: %v", err)
		}
	}
	return out
}

func nvmeofPrintResult(out map[string]any) {
	status := cli.StrOf(out["status"])
	if status == "" {
		status = "ok"
	}
	op := cli.StrOf(out["operation_id"])
	if op != "" {
		fmt.Printf("operation %s: %s\n", op, status)
	} else {
		fmt.Printf("%s\n", status)
	}
	if errText := cli.StrOf(out["error"]); errText != "" {
		fmt.Fprintf(os.Stderr, "error: %s\n", errText)
	}
	if status != "ok" && status != "skipped" {
		cli.Exit(1)
	}
}

func nvmeofSecret(p parsedArgs) (string, error) {
	sources := 0
	if p.has("secret-file") {
		sources++
	}
	if p.bool("secret-stdin") {
		sources++
	}
	if p.bool("generate") {
		sources++
	}
	if sources != 1 {
		return "", fmt.Errorf("exactly one of --secret-file, --secret-stdin or --generate is required")
	}
	if p.has("secret-file") {
		if strings.TrimSpace(p.opt("secret-file", "")) == "" {
			return "", fmt.Errorf("--secret-file must not be empty")
		}
		secret, err := readSecretFile(p.opt("secret-file", ""))
		if err != nil {
			cli.Fatal("%v", err)
		}
		return secret, nil
	}
	if p.bool("secret-stdin") {
		secret, err := readSecretStdin()
		if err != nil {
			cli.Fatal("%v", err)
		}
		return secret, nil
	}
	secret, err := generateDHHC1()
	if err != nil {
		cli.Fatal("%v", err)
	}
	return secret, nil
}

func nvmeofShow(args []string) {
	p, help := mustParse(args, nvmeofShowSpec)
	if help {
		return
	}
	format, err := p.outputFormat()
	if err != nil {
		cli.UsageError(nvmeofGroupUsage, err)
	}
	agentID := nvmeofAgentID(p.pos[0])
	out := nvmeofDo("GET", nvmeofBase(agentID), nil)
	if format == "json" {
		cli.PrintJSON(out)
		return
	}
	node, _ := out["node"].(map[string]any)
	fmt.Printf("agent %s: backend=%s desired_rev=%v observed_rev=%v reachable=%v synced=%v stale=%v\n",
		agentID, cli.StrOf(out["backend"]), node["desired_revision"], node["observed_revision"],
		node["reachable"], node["synced"], node["stale"])
	if errText := cli.StrOf(node["last_error"]); errText != "" {
		fmt.Printf("last_error: %s\n", errText)
	}
	resources, _ := out["resources"].(map[string]any)
	w := tabwriter.NewWriter(os.Stdout, 0, 4, 2, ' ', 0)
	fmt.Fprintln(w, "KIND\tID\tOWNER\tSTATE\tERROR")
	for _, kind := range []string{"subsystems", "namespaces", "ports", "port_links", "hosts", "grants", "volumes"} {
		items, _ := resources[kind].([]any)
		for _, item := range items {
			r, _ := item.(map[string]any)
			fmt.Fprintf(w, "%s\t%s\t%s\t%s\t%s\n", cli.StrOf(r["kind"]), cli.StrOf(r["id"]),
				cli.StrOf(r["owner"]), cli.StrOf(r["state"]), cli.StrOf(r["error"]))
		}
	}
	w.Flush()
}

func nvmeofRetry(args []string) {
	p, help := mustParse(args, nvmeofRetrySpec)
	if help {
		return
	}
	agentID := nvmeofAgentID(p.pos[0])
	nvmeofPrintResult(nvmeofDo("POST", nvmeofBase(agentID)+"/retry", nil))
}

func nvmeofVolumes(args []string) {
	if groupHelp("agents nvmeof volumes", args, nvmeofGroupUsage) {
		return
	}
	switch args[0] {
	case "create":
		p, help := mustParse(args[1:], nvmeofVolumeCreateSpec)
		if help {
			return
		}
		agentID := nvmeofAgentID(p.pos[0])
		size := strings.TrimSpace(p.opt("size", ""))
		master := strings.TrimSpace(p.opt("master", ""))
		if (size == "") == (master == "") {
			cli.UsageError(nvmeofGroupUsage, fmt.Errorf("exactly one of --size or --master is required"))
		}
		body := map[string]string{
			"name":   strings.TrimSpace(p.opt("name", "")),
			"size":   size,
			"master": master,
		}
		nvmeofPrintResult(nvmeofDo("POST", nvmeofBase(agentID)+"/volumes", body))
	case "delete":
		p, help := mustParse(args[1:], nvmeofVolumeDeleteSpec)
		if help {
			return
		}
		agentID := nvmeofAgentID(p.pos[0])
		name := strings.TrimSpace(p.pos[1])
		if name == "" {
			cli.UsageError(nvmeofGroupUsage, fmt.Errorf("volume name must not be empty"))
		}
		nvmeofPrintResult(nvmeofDo("DELETE", nvmeofBase(agentID)+"/volumes/"+url.PathEscape(name), nil))
	default:
		cli.UsageError(nvmeofGroupUsage, fmt.Errorf("unknown volumes verb: %s", args[0]))
	}
}

func nvmeofPorts(args []string) {
	if groupHelp("agents nvmeof ports", args, nvmeofGroupUsage) {
		return
	}
	switch args[0] {
	case "create":
		p, help := mustParse(args[1:], nvmeofPortCreateSpec)
		if help {
			return
		}
		agentID := nvmeofAgentID(p.pos[0])
		adrfam := strings.TrimSpace(p.opt("adrfam", "ipv4"))
		if adrfam != "ipv4" && adrfam != "ipv6" {
			cli.UsageError(nvmeofGroupUsage, fmt.Errorf("--adrfam must be ipv4 or ipv6"))
		}
		traddr := strings.TrimSpace(p.opt("traddr", ""))
		if traddr != "" {
			ip := net.ParseIP(traddr)
			isIPv6 := strings.Contains(traddr, ":")
			if ip == nil || (adrfam == "ipv4" && isIPv6) || (adrfam == "ipv6" && !isIPv6) {
				cli.UsageError(nvmeofGroupUsage, fmt.Errorf("--traddr is not a valid %s address", adrfam))
			}
		}
		body := map[string]string{
			"port_id": strings.TrimSpace(p.opt("port-id", "")),
			"trsvcid": strings.TrimSpace(p.opt("trsvcid", "")),
			"traddr":  traddr,
			"adrfam":  adrfam,
		}
		nvmeofPrintResult(nvmeofDo("POST", nvmeofBase(agentID)+"/ports", body))
	case "delete":
		p, help := mustParse(args[1:], nvmeofPortDeleteSpec)
		if help {
			return
		}
		agentID := nvmeofAgentID(p.pos[0])
		portID := strings.TrimSpace(p.pos[1])
		if portID == "" {
			cli.UsageError(nvmeofGroupUsage, fmt.Errorf("port-id must not be empty"))
		}
		nvmeofPrintResult(nvmeofDo("DELETE", nvmeofBase(agentID)+"/ports/"+url.PathEscape(portID), nil))
	default:
		cli.UsageError(nvmeofGroupUsage, fmt.Errorf("unknown ports verb: %s", args[0]))
	}
}

func nvmeofSubsystems(args []string) {
	if groupHelp("agents nvmeof subsystems", args, nvmeofGroupUsage) {
		return
	}
	switch args[0] {
	case "create", "delete", "kick":
		var spec cmdSpec
		switch args[0] {
		case "create":
			spec = nvmeofSubsystemCreateSpec
		case "delete":
			spec = nvmeofSubsystemDeleteSpec
		default:
			spec = nvmeofSubsystemKickSpec
		}
		p, help := mustParse(args[1:], spec)
		if help {
			return
		}
		agentID := nvmeofAgentID(p.pos[0])
		nqn := strings.TrimSpace(p.pos[1])
		if nqn == "" {
			cli.UsageError(nvmeofGroupUsage, fmt.Errorf("nqn must not be empty"))
		}
		base := nvmeofBase(agentID) + "/subsystems"
		switch args[0] {
		case "create":
			nvmeofPrintResult(nvmeofDo("POST", base, map[string]string{"nqn": nqn}))
		case "delete":
			nvmeofPrintResult(nvmeofDo("DELETE", base+"/"+url.PathEscape(nqn), nil))
		default:
			nvmeofPrintResult(nvmeofDo("POST", base+"/"+url.PathEscape(nqn)+"/kick", nil))
		}
	default:
		cli.UsageError(nvmeofGroupUsage, fmt.Errorf("unknown subsystems verb: %s", args[0]))
	}
}

func nvmeofNamespaces(args []string) {
	if groupHelp("agents nvmeof namespaces", args, nvmeofGroupUsage) {
		return
	}
	switch args[0] {
	case "create":
		p, help := mustParse(args[1:], nvmeofNamespaceCreateSpec)
		if help {
			return
		}
		agentID := nvmeofAgentID(p.pos[0])
		nqn := strings.TrimSpace(p.pos[1])
		if nqn == "" {
			cli.UsageError(nvmeofGroupUsage, fmt.Errorf("nqn must not be empty"))
		}
		nsid, err := strconv.Atoi(strings.TrimSpace(p.opt("nsid", "")))
		if err != nil || nsid < 1 {
			cli.UsageError(nvmeofGroupUsage, fmt.Errorf("--nsid must be a positive integer"))
		}
		body := map[string]any{"nsid": nsid, "volume": strings.TrimSpace(p.opt("volume", ""))}
		nvmeofPrintResult(nvmeofDo("POST",
			nvmeofBase(agentID)+"/subsystems/"+url.PathEscape(nqn)+"/namespaces", body))
	case "delete":
		p, help := mustParse(args[1:], nvmeofNamespaceDeleteSpec)
		if help {
			return
		}
		agentID := nvmeofAgentID(p.pos[0])
		nqn := strings.TrimSpace(p.pos[1])
		if nqn == "" {
			cli.UsageError(nvmeofGroupUsage, fmt.Errorf("nqn must not be empty"))
		}
		nsid, err := strconv.Atoi(strings.TrimSpace(p.pos[2]))
		if err != nil || nsid < 1 {
			cli.UsageError(nvmeofGroupUsage, fmt.Errorf("nsid must be a positive integer"))
		}
		nvmeofPrintResult(nvmeofDo("DELETE",
			nvmeofBase(agentID)+"/subsystems/"+url.PathEscape(nqn)+"/namespaces/"+strconv.Itoa(nsid), nil))
	default:
		cli.UsageError(nvmeofGroupUsage, fmt.Errorf("unknown namespaces verb: %s", args[0]))
	}
}

func nvmeofHosts(args []string) {
	if groupHelp("agents nvmeof hosts", args, nvmeofGroupUsage) {
		return
	}
	switch args[0] {
	case "create":
		p, help := mustParse(args[1:], nvmeofHostCreateSpec)
		if help {
			return
		}
		agentID := nvmeofAgentID(p.pos[0])
		secret, err := nvmeofSecret(p)
		if err != nil {
			cli.UsageError(nvmeofGroupUsage, err)
		}
		body := map[string]string{
			"hostnqn":           strings.TrimSpace(p.opt("hostnqn", "")),
			"secret":            secret,
			"credential_source": strings.TrimSpace(p.opt("credential-source", "local")),
		}
		nvmeofPrintResult(nvmeofDo("POST", nvmeofBase(agentID)+"/hosts", body))
	case "set-credential":
		p, help := mustParse(args[1:], nvmeofHostSecretSpec)
		if help {
			return
		}
		agentID := nvmeofAgentID(p.pos[0])
		hostnqn := strings.TrimSpace(p.pos[1])
		if hostnqn == "" {
			cli.UsageError(nvmeofGroupUsage, fmt.Errorf("hostnqn must not be empty"))
		}
		secret, err := nvmeofSecret(p)
		if err != nil {
			cli.UsageError(nvmeofGroupUsage, err)
		}
		nvmeofPrintResult(nvmeofDo("PUT",
			nvmeofBase(agentID)+"/hosts/"+url.PathEscape(hostnqn)+"/credential",
			map[string]string{"secret": secret}))
	case "delete":
		p, help := mustParse(args[1:], nvmeofHostDeleteSpec)
		if help {
			return
		}
		agentID := nvmeofAgentID(p.pos[0])
		hostnqn := strings.TrimSpace(p.pos[1])
		if hostnqn == "" {
			cli.UsageError(nvmeofGroupUsage, fmt.Errorf("hostnqn must not be empty"))
		}
		nvmeofPrintResult(nvmeofDo("DELETE",
			nvmeofBase(agentID)+"/hosts/"+url.PathEscape(hostnqn), nil))
	default:
		cli.UsageError(nvmeofGroupUsage, fmt.Errorf("unknown hosts verb: %s", args[0]))
	}
}

func nvmeofGrants(args []string) {
	if groupHelp("agents nvmeof grants", args, nvmeofGroupUsage) {
		return
	}
	var spec cmdSpec
	switch args[0] {
	case "add":
		spec = nvmeofGrantAddSpec
	case "remove":
		spec = nvmeofGrantRemoveSpec
	default:
		cli.UsageError(nvmeofGroupUsage, fmt.Errorf("unknown grants verb: %s", args[0]))
	}
	p, help := mustParse(args[1:], spec)
	if help {
		return
	}
	agentID := nvmeofAgentID(p.pos[0])
	nqn, hostnqn := strings.TrimSpace(p.pos[1]), strings.TrimSpace(p.pos[2])
	if nqn == "" || hostnqn == "" {
		cli.UsageError(nvmeofGroupUsage, fmt.Errorf("nqn and hostnqn must not be empty"))
	}
	path := nvmeofBase(agentID) + "/subsystems/" + url.PathEscape(nqn) + "/hosts/" + url.PathEscape(hostnqn)
	if args[0] == "add" {
		nvmeofPrintResult(nvmeofDo("PUT", path, nil))
	} else {
		nvmeofPrintResult(nvmeofDo("DELETE", path, nil))
	}
}

func nvmeofPortLinks(args []string) {
	if groupHelp("agents nvmeof port-links", args, nvmeofGroupUsage) {
		return
	}
	var spec cmdSpec
	switch args[0] {
	case "add":
		spec = nvmeofPortLinkAddSpec
	case "remove":
		spec = nvmeofPortLinkRemoveSpec
	default:
		cli.UsageError(nvmeofGroupUsage, fmt.Errorf("unknown port-links verb: %s", args[0]))
	}
	p, help := mustParse(args[1:], spec)
	if help {
		return
	}
	agentID := nvmeofAgentID(p.pos[0])
	portID, nqn := strings.TrimSpace(p.pos[1]), strings.TrimSpace(p.pos[2])
	if portID == "" || nqn == "" {
		cli.UsageError(nvmeofGroupUsage, fmt.Errorf("port-id and nqn must not be empty"))
	}
	path := nvmeofBase(agentID) + "/ports/" + url.PathEscape(portID) + "/subsystems/" + url.PathEscape(nqn)
	if args[0] == "add" {
		nvmeofPrintResult(nvmeofDo("PUT", path, nil))
	} else {
		nvmeofPrintResult(nvmeofDo("DELETE", path, nil))
	}
}

func nvmeofAdopt(args []string) {
	p, help := mustParse(args, nvmeofAdoptSpec)
	if help {
		return
	}
	agentID := nvmeofAgentID(p.pos[0])
	kind, id := strings.TrimSpace(p.pos[1]), strings.TrimSpace(p.pos[2])
	if kind == "" || id == "" {
		cli.UsageError(nvmeofGroupUsage, fmt.Errorf("kind and id must not be empty"))
	}
	body := map[string]string{
		"kind":              kind,
		"id":                id,
		"credential_source": strings.TrimSpace(p.opt("credential-source", "local")),
	}
	if p.has("secret-file") || p.bool("secret-stdin") {
		secret, err := nvmeofSecret(p)
		if err != nil {
			cli.UsageError(nvmeofGroupUsage, err)
		}
		body["secret"] = secret
	}
	nvmeofPrintResult(nvmeofDo("POST", nvmeofBase(agentID)+"/adopt", body))
}

func nvmeofDiscard(args []string) {
	p, help := mustParse(args, nvmeofDiscardSpec)
	if help {
		return
	}
	agentID := nvmeofAgentID(p.pos[0])
	kind, id := strings.TrimSpace(p.pos[1]), strings.TrimSpace(p.pos[2])
	if kind == "" || id == "" {
		cli.UsageError(nvmeofGroupUsage, fmt.Errorf("kind and id must not be empty"))
	}
	body := map[string]string{"kind": kind, "id": id}
	nvmeofPrintResult(nvmeofDo("POST", nvmeofBase(agentID)+"/discard", body))
}

func nvmeofOperations(args []string) {
	p, help := mustParse(args, nvmeofOperationsSpec)
	if help {
		return
	}
	format, err := p.outputFormat()
	if err != nil {
		cli.UsageError(nvmeofGroupUsage, err)
	}
	agentID := nvmeofAgentID(p.pos[0])
	for _, name := range []string{"since", "limit"} {
		if v := strings.TrimSpace(p.opt(name, "")); v != "" {
			n, err := strconv.Atoi(v)
			if err != nil || n < 0 {
				cli.UsageError(nvmeofGroupUsage, fmt.Errorf("--%s must be a non-negative integer", name))
			}
		}
	}
	if order := strings.TrimSpace(p.opt("order", "")); order != "" && order != "asc" && order != "desc" {
		cli.UsageError(nvmeofGroupUsage, fmt.Errorf("--order must be asc or desc"))
	}
	params := url.Values{}
	for _, name := range []string{"operation-id", "resource-kind", "resource-id", "actor", "status", "op", "since", "limit", "order"} {
		if v := strings.TrimSpace(p.opt(name, "")); v != "" {
			params.Set(strings.ReplaceAll(name, "-", "_"), v)
		}
	}
	path := nvmeofBase(agentID) + "/operations"
	if qs := params.Encode(); qs != "" {
		path += "?" + qs
	}
	out := nvmeofDo("GET", path, nil)
	if format == "json" {
		cli.PrintJSON(out)
		return
	}
	entries, _ := out["entries"].([]any)
	w := tabwriter.NewWriter(os.Stdout, 0, 4, 2, ' ', 0)
	fmt.Fprintln(w, "ID\tTS\tOP\tSTATUS\tRESOURCE\tOPERATION")
	for _, item := range entries {
		e, _ := item.(map[string]any)
		res := cli.StrOf(e["resource_kind"])
		if rid := cli.StrOf(e["resource_id"]); rid != "" {
			if res != "" {
				res += "/"
			}
			res += rid
		}
		fmt.Fprintf(w, "%s\t%s\t%s\t%s\t%s\t%s\n", cli.StrOf(e["id"]), cli.StrOf(e["ts"]),
			cli.StrOf(e["op"]), cli.StrOf(e["status"]), res, cli.StrOf(e["operation_id"]))
	}
	w.Flush()
}
