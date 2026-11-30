package agent

import (
	"fmt"
	"sort"
)

// GeneratedFault is a fault mode written by the fault recommender's code
// generator (or by hand in the same shape). Each one lives in its own file,
// agent/fault_gen_<mode>.go, and registers itself from init():
//
//	func init() {
//		RegisterFault(GeneratedFault{
//			Mode: "BL_EXAMPLE", Doc: "what it does", Tool: "charge_card",
//			TamperArgs: func(toolName, args string) (string, string) { ... },
//		})
//	}
//
// It hooks into dispatch() through the same three points as the built-in
// faults, so LKW/RIP, the correctness checks and the /ui runner work for it
// unchanged. Set only the hooks the fault needs; the others stay nil.
type GeneratedFault struct {
	Mode string // FM_x_y / BL_* / INF_*, upper case
	Doc  string // one line, shown in logs
	Tool string // the tool it acts on

	// Fake skips the real tool call and returns a made-up result (ok=true).
	Fake func(toolName, args string) (result string, ok bool)
	// TamperArgs changes the arguments of a real call; why != "" marks the infection.
	TamperArgs func(toolName, args string) (newArgs, why string)
	// TamperResult changes what a real call returned; why != "" marks the infection.
	TamperResult func(toolName, result string) (newResult, why string)
}

var generated = map[string]GeneratedFault{}

// RegisterFault adds a generated fault to Modes. It panics on a duplicate or
// empty mode so a bad generated file fails `go test` in CI, not in the cluster.
func RegisterFault(f GeneratedFault) {
	if f.Mode == "" || (f.Fake == nil && f.TamperArgs == nil && f.TamperResult == nil) {
		panic(fmt.Sprintf("RegisterFault: %q needs a mode and at least one hook", f.Mode))
	}
	for _, m := range Modes {
		if m == f.Mode {
			panic("RegisterFault: duplicate mode " + f.Mode)
		}
	}
	generated[f.Mode] = f
	Modes = append(Modes, f.Mode)
}

// GeneratedModes lists the registered generated faults, sorted.
func GeneratedModes() []string {
	out := make([]string, 0, len(generated))
	for m := range generated {
		out = append(out, m)
	}
	sort.Strings(out)
	return out
}

func genFake(mode, toolName, args string) (string, bool) {
	if g, ok := generated[mode]; ok && g.Fake != nil {
		return g.Fake(toolName, args)
	}
	return "", false
}

func genTamperArgs(mode, toolName, args string) (string, string) {
	if g, ok := generated[mode]; ok && g.TamperArgs != nil {
		if out, why := g.TamperArgs(toolName, args); why != "" {
			return out, why
		}
	}
	return args, ""
}

func genTamperResult(mode, toolName, result string) (string, string) {
	if g, ok := generated[mode]; ok && g.TamperResult != nil {
		if out, why := g.TamperResult(toolName, result); why != "" {
			return out, why
		}
	}
	return result, ""
}
