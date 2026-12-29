package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"log/slog"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
	"inet.af/netaddr"

	"phenix-apps/util"
	"phenix/types"
	"phenix/util/mm"
)

func TestFilterVMs(t *testing.T) {
	t.Parallel()

	var (
		log = slog.Default()
		vms = []string{"vm1", "router1", "vm2", "firewall1"}
	)

	getNodeType := func(name string) string {
		switch name {
		case "router1":
			return "router"
		case "firewall1":
			return "firewall"
		default:
			return "vm"
		}
	}

	tests := []struct {
		name     string
		hmd      MirrorHostMetadata
		expected []string
	}{
		{
			name:     "single vlan",
			hmd:      testMetadata([]string{"100"}, false),
			expected: []string{"vm1", "router1", "vm2", "firewall1"},
		},
		{
			name:     "multiple vlans, no mirror routed",
			hmd:      testMetadata([]string{"100", "101"}, false),
			expected: []string{"vm1", "vm2"},
		},
		{
			name:     "multiple vlans, mirror routed",
			hmd:      testMetadata([]string{"100", "101"}, true),
			expected: []string{"vm1", "router1", "vm2", "firewall1"},
		},
		{
			name:     "empty vms",
			hmd:      testMetadata([]string{"100", "101"}, false),
			expected: []string{},
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()

			var inputVMs []string
			if tt.name != "empty vms" {
				inputVMs = make([]string, len(vms))
				copy(inputVMs, vms)
			}

			got := filterVMs(log, inputVMs, tt.hmd, "target", getNodeType)
			assert.Equal(t, tt.expected, got)
		})
	}
}

func TestFilterVMs_CaseInsensitive(t *testing.T) {
	t.Parallel()

	log := slog.Default()
	vms := []string{"ROUTER1"}
	hmd := testMetadata([]string{"1", "2"}, false)

	getNodeType := func(_ string) string {
		return "ROUTER"
	}

	got := filterVMs(log, vms, hmd, "target", getNodeType)
	assert.Empty(t, got, "Should filter out ROUTER (case insensitive)")
}

func TestMirrorTapNameUsesConfiguredNameOrRandomFallback(t *testing.T) {
	t.Parallel()

	var configured MirrorAppMetadataV1
	configured.TapName = "guarded-mirror"
	assert.Equal(t, "guarded-mirror", mirrorTapName(configured))

	generated := mirrorTapName(MirrorAppMetadataV1{}) //nolint:exhaustruct // empty metadata exercises defaults
	require.Regexp(t, `^[A-Za-z0-9]{8}-mirror$`, generated)
}

func testMetadata(vlans []string, routed bool) MirrorHostMetadata {
	return MirrorHostMetadata{
		Interface:    "",
		VLANs:        vlans,
		HIL:          nil,
		SetupOVS:     false,
		MirrorRouted: routed,
	}
}

func TestRunRejectsAWrongArgumentCount(t *testing.T) {
	t.Parallel()

	for _, args := range [][]string{nil, {"configure", "cleanup"}} {
		var stdout bytes.Buffer

		err := run(testLogger(), args, strings.NewReader(""), &stdout)
		require.ErrorContains(t, err, "expected one argument, the stage")
		assert.Empty(t, stdout.String(), "args %v", args)
	}
}

func TestRunRejectsAnUnknownStage(t *testing.T) {
	testEnv(t, false)

	var stdout bytes.Buffer

	err := run(testLogger(), []string{"post_start"}, testInput(t, testExperiment(t, nil, nil)), &stdout)
	require.ErrorContains(t, err, `unknown stage "post_start", want configure, pre-start,`)
	assert.Empty(t, stdout.String())
}

// The app has no work in the running and post-launch stages, so it passes the
// experiment through unchanged.
func TestRunPassesTheExperimentThroughStagesWithoutWork(t *testing.T) {
	testEnv(t, false)

	body, err := json.Marshal(testExperiment(t, nil, nil))
	require.NoError(t, err)

	for _, stage := range []string{"running", "post-launch"} {
		var stdout bytes.Buffer

		require.NoError(t, run(testLogger(), []string{stage}, bytes.NewReader(body), &stdout), stage)
		assert.Equal(t, string(body), stdout.String(), stage)
	}
}

func TestRunRejectsStdinThatIsNotAnExperiment(t *testing.T) {
	t.Parallel()

	var stdout bytes.Buffer

	err := run(testLogger(), []string{"configure"}, strings.NewReader("this is not an experiment\n"), &stdout)
	require.ErrorContains(t, err, "decoding experiment from stdin")
	assert.Empty(t, stdout.String())
}

func TestRunFailsAFailingStageWithoutPrintingTheExperiment(t *testing.T) {
	testEnv(t, true)

	md := map[string]any{"version": "v1", "erspan": map[string]any{"enabled": true, "version": 3}}

	var stdout bytes.Buffer

	err := run(testLogger(), []string{"post-start"}, testInput(t, testExperiment(t, md, nil)), &stdout)
	require.ErrorContains(t, err, "executing post-start stage: unknown ERSPAN version (3) configured for monh")
	assert.Empty(t, stdout.String())
}

func TestCleanupWithoutMirrorStatusSucceeds(t *testing.T) {
	testEnv(t, false)

	var stdout bytes.Buffer

	err := run(testLogger(), []string{"cleanup"}, testInput(t, testExperiment(t, nil, nil)), &stdout)
	require.NoError(t, err)

	var out map[string]any

	require.NoError(t, json.Unmarshal(stdout.Bytes(), &out))
	assert.Equal(t, "exp1", out["spec"].(map[string]any)["experimentName"])
}

func TestCleanupRejectsAMalformedMirrorStatus(t *testing.T) {
	testEnv(t, false)

	status := map[string]any{"mirror": "not a mirror status"}

	var stdout bytes.Buffer

	err := run(testLogger(), []string{"cleanup"}, testInput(t, testExperiment(t, nil, status)), &stdout)
	require.ErrorContains(t, err, "executing cleanup stage: decoding app status")
	assert.Empty(t, stdout.String())
}

func TestRunKeepsTopLevelFieldsThePhenixTypesDoNotKnow(t *testing.T) {
	testEnv(t, false)

	exp := testExperiment(t, nil, nil)
	exp["x-e2e"] = map[string]any{"kept": []any{"as", "is"}, "big": json.Number("12345678901234567890")}
	exp["hosts"] = []any{map[string]any{"name": "host1"}}

	var stdout bytes.Buffer

	err := run(testLogger(), []string{"configure"}, testInput(t, exp), &stdout)
	require.NoError(t, err)

	var out map[string]json.RawMessage

	require.NoError(t, json.Unmarshal(stdout.Bytes(), &out))
	assert.JSONEq(t, `{"big": 12345678901234567890, "kept": ["as", "is"]}`, string(out["x-e2e"]))
	assert.JSONEq(t, `[{"name": "host1"}]`, string(out["hosts"]))

	// The spec still carries what configure changed.
	var spec struct {
		Topology struct {
			Nodes []struct {
				Network struct {
					Interfaces []struct {
						Name   string `json:"name"`
						Bridge string `json:"bridge"`
					} `json:"interfaces"`
				} `json:"network"`
			} `json:"nodes"`
		} `json:"topology"`
	}

	require.NoError(t, json.Unmarshal(out["spec"], &spec))
	require.Len(t, spec.Topology.Nodes, 1)

	bridges := make(map[string]string)
	for _, iface := range spec.Topology.Nodes[0].Network.Interfaces {
		bridges[iface.Name] = iface.Bridge
	}

	assert.Equal(t, map[string]string{"IF0": "", "mirror0": "phenix"}, bridges)
}

func testLogger() *slog.Logger {
	return slog.New(slog.DiscardHandler)
}

// testEnv points the app at an empty store of its own and sets whether the
// stage is a dry run.
func testEnv(t *testing.T, dryrun bool) {
	t.Helper()

	t.Setenv("PHENIX_STORE_ENDPOINT", "bolt://"+filepath.Join(t.TempDir(), "phenix.bdb"))

	if dryrun {
		t.Setenv("PHENIX_DRYRUN", "true")
	} else {
		t.Setenv("PHENIX_DRYRUN", "false")
	}
}

func testInput(t *testing.T, exp map[string]any) *bytes.Reader {
	t.Helper()

	body, err := json.Marshal(exp)
	require.NoError(t, err)

	return bytes.NewReader(body)
}

// testExperiment returns an experiment that mirrors VLAN EXP_1 to interface
// mirror0 of VM monh, which runs on cluster host host1.
func testExperiment(t *testing.T, appMetadata, appStatus map[string]any) map[string]any {
	t.Helper()

	iface := func(name, vlan, addr string) map[string]any {
		return map[string]any{
			"name": name, "type": "ethernet", "proto": "static", "vlan": vlan, "address": addr, "mask": 24,
		}
	}

	return map[string]any{
		"metadata": map[string]any{"name": "exp1"},
		"spec": map[string]any{
			"experimentName": "exp1",
			"baseDir":        t.TempDir(),
			"defaultBridge":  "phenix",
			"topology": map[string]any{
				"nodes": []any{
					map[string]any{
						"type":     "VirtualMachine",
						"general":  map[string]any{"hostname": "monh"},
						"hardware": map[string]any{"os_type": "linux"},
						"network": map[string]any{
							"interfaces": []any{
								iface("IF0", "EXP_1", "10.0.0.1"),
								iface("mirror0", "mirror", "10.248.171.254"),
							},
						},
					},
				},
			},
			"scenario": map[string]any{
				"apps": []any{
					map[string]any{
						"name":     "mirror",
						"metadata": appMetadata,
						"hosts": []any{
							map[string]any{
								"hostname": "monh",
								"metadata": map[string]any{"interface": "mirror0", "vlans": []any{"EXP_1"}},
							},
						},
					},
				},
			},
		},
		"status": map[string]any{
			"schedules": map[string]any{"monh": "host1"},
			"apps":      appStatus,
		},
	}
}

func TestCleanupWithoutMirrorStatusIsNoOp(t *testing.T) {
	t.Parallel()

	for name, apps := range map[string]string{
		"no app status":    `{}`,
		"only another app": `{"tap": {"host": "node1"}}`,
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()

			exp := cleanupExperiment(t, apps)
			require.NoError(t, cleanup(slog.Default(), exp, false))
		})
	}
}

func TestCleanupRejectsMalformedMirrorStatus(t *testing.T) {
	t.Parallel()

	exp := cleanupExperiment(t, `{"mirror": "not a status"}`)
	require.ErrorContains(t, cleanup(slog.Default(), exp, false), "decoding app status")
}

// cleanupExperiment has the mirror app and no scheduled VMs, so cleanup makes no
// minimega calls.
func cleanupExperiment(t *testing.T, appStatus string) *types.Experiment {
	t.Helper()

	exp, err := util.DecodeExperiment([]byte(`{
		"metadata": {"name": "exp"},
		"spec": {
			"experimentName": "exp",
			"defaultBridge": "phenix",
			"scenario": {"apps": [{"name": "mirror"}]}
		},
		"status": {"apps": ` + appStatus + `}
	}`))
	require.NoError(t, err)

	return exp
}

// fakeMM answers the mirror lookup with stale, the mirror count with mirrors,
// and the VM query with vms. It records the shell commands.
type fakeMM struct {
	mm.MM

	stale   string
	mirrors string
	vms     mm.VMs
	cmds    []string
}

func (f *fakeMM) GetVMInfo(_ ...mm.Option) mm.VMs {
	return f.vms
}

func (f *fakeMM) MeshShellResponse(_, cmd string) (string, error) {
	f.cmds = append(f.cmds, cmd)

	if strings.HasSuffix(cmd, " mirrors") {
		return f.mirrors, nil
	}

	return f.stale, nil
}

func (f *fakeMM) MeshShell(_, cmd string) error {
	f.cmds = append(f.cmds, cmd)

	return nil
}

//nolint:paralleltest // replaces the package-wide mm.DefaultMM
func TestClearMirrorRemovesWhatAKilledStartLeft(t *testing.T) {
	fake := &fakeMM{stale: "6b1d6d52-6f0e-4c2c-9d4f-0d3c4e5f6a7b"} //nolint:exhaustruct // MM unused
	orig := mm.DefaultMM
	mm.DefaultMM = fake //nolint:reassign // DefaultMM is how phenix swaps minimega out

	t.Cleanup(func() { mm.DefaultMM = orig }) //nolint:reassign // restores the swap above

	name := mirrorName("exp", "monitor")
	require.Len(t, name, mirrorNameLength)
	require.Equal(t, name, mirrorName("exp", "monitor"))

	require.NoError(t, clearMirror(slog.Default(), "phenix", name, "node1"))
	assert.Equal(t, []string{
		"ovs-vsctl --bare --columns=_uuid find mirror name=" + name,
		"ovs-vsctl remove bridge phenix mirrors 6b1d6d52-6f0e-4c2c-9d4f-0d3c4e5f6a7b",
		"ovs-vsctl --if-exists del-port phenix " + name,
	}, fake.cmds)
}

// mirrorRows is the answer of ovs-vsctl for a bridge with this many mirrors.
func mirrorRows(count int) string {
	return "[" + strings.Join(slices.Repeat([]string{"uuid"}, count), ", ") + "]"
}

func TestCheckMirrorBudget(t *testing.T) {
	t.Parallel()

	full := mirrorRows(32)
	errShell := errors.New("mesh failed")

	tests := []struct {
		name    string
		out     string
		err     error
		wantErr string
	}{
		{name: "empty", out: "[]", err: nil, wantErr: ""},
		{name: "one left", out: mirrorRows(31), err: nil, wantErr: ""},
		{name: "full", out: full, err: nil, wantErr: errMirrorBudget.Error()},
		{name: "unreadable", out: "no row", err: nil, wantErr: errMirrorList.Error()},
		{name: "command fails", out: "", err: errShell, wantErr: errShell.Error()},
	}

	for _, tt := range tests {
		var sent []string

		shell := func(host, cmd string) (string, error) {
			sent = append(sent, host+": "+cmd)

			return tt.out, tt.err
		}

		err := checkMirrorBudget(shell, "phenix", "compute1")

		if tt.wantErr == "" {
			require.NoError(t, err, tt.name)
		} else {
			require.ErrorContains(t, err, tt.wantErr, tt.name)
		}

		assert.Equal(t, []string{"compute1: ovs-vsctl get bridge phenix mirrors"}, sent, tt.name)
	}
}

//nolint:paralleltest // replaces the package-wide mm.DefaultMM
func TestSetupTunnelAndMirror(t *testing.T) {
	orig := mm.DefaultMM

	t.Cleanup(func() { mm.DefaultMM = orig }) //nolint:reassign // restores the swap below

	const (
		name   = "0123456789abcde"
		create = "ovs-vsctl -- --id=@i0 get port tap0 -- --id=@o get port " + name +
			" -- --id=@m create mirror name=" + name + " select-dst-port=@i0 select-vlan=101" +
			" output-port=@o external_ids:minimega-namespace=exp1" +
			" external_ids:minimega-kind=app-mirror -- add bridge phenix mirrors @m"
	)

	tests := []struct {
		name       string
		experiment string
		mirrors    string
		wantErr    string
	}{
		{name: "one mirror left", experiment: "exp1", mirrors: mirrorRows(31), wantErr: ""},
		{name: "no mirror left", experiment: "exp1", mirrors: mirrorRows(32), wantErr: errMirrorBudget.Error()},
		{name: "unsafe experiment", experiment: "exp1;id", mirrors: "[]", wantErr: "experiment name"},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			fake := &fakeMM{ //nolint:exhaustruct // MM unused
				mirrors: tt.mirrors,
				vms: mm.VMs{
					{ //nolint:exhaustruct // the fields that the app reads
						Name:     "vm1",
						Networks: []string{"EXP (101)", "MGMT (100)"},
						Taps:     []string{"tap0", "tap1"},
					},
				},
			}
			mm.DefaultMM = fake //nolint:reassign // DefaultMM is how phenix swaps minimega out

			exp, err := util.DecodeExperiment([]byte(`{
				"metadata": {"name": "exp1"},
				"spec": {
					"experimentName": "` + tt.experiment + `",
					"defaultBridge": "phenix",
					"scenario": {"apps": [{"name": "mirror", "hosts": [{"hostname": "monitor"}]}]}
				},
				"status": {"vlans": {"EXP": 101, "MGMT": 100}}
			}`))
			require.NoError(t, err)

			err = setupTunnelAndMirror(
				slog.Default(),
				exp,
				MirrorAppMetadataV1{MirrorBridge: "phenix"}, //nolint:exhaustruct // defaults
				exp.Spec.Scenario().Apps()[0].Hosts()[0],
				testMetadata([]string{"EXP"}, false),
				name,
				netaddr.MustParseIP("10.0.0.1"),
				"compute1",
				[]string{"vm1"},
				false,
			)

			if tt.wantErr != "" {
				require.ErrorContains(t, err, tt.wantErr)
				assert.NotContains(t, strings.Join(fake.cmds, "\n"), "create mirror")

				return
			}

			require.NoError(t, err)
			assert.Equal(t, create, fake.cmds[len(fake.cmds)-1])
		})
	}
}
