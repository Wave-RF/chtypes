package ocifetch

// conformance_piped_test.go — a few cases whose calls run in a process of their
// own, with nothing between them and its standard output and standard error:
// both are pipes, compared byte for byte (docs/guides/fetch-v1.md §10, item
// 11). Every binding's runner has the same cases and the same plants. The
// capture inside the runner's own process judges every case; this judges that
// the shipped printer writes where a user reads it, and what a capture inside a
// process could miss.

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
)

// envPiped holds the pipedSpec of a process started for one case. It is outside
// the namespace a case's environment clears.
const envPiped = "OCIFETCH_CONFORMANCE_PIPED"

// pipedSpec is what such a process is asked to do.
type pipedSpec struct {
	Corpus  string `json:"corpus"`
	Dir     string `json:"dir"` // the corpus's directory
	Case    string `json:"case"`
	Plant   string `json:"plant"` // pipedPlants; empty plants nothing
	Verdict string `json:"verdict"`
	// For a pair that is no file pair: its transport and the fixture server's
	// ports (conformance_proxy_test.go).
	Transport string `json:"transport,omitempty"`
	Port      int    `json:"port,omitempty"`
	Port2     int    `json:"port2,omitempty"`
}

// pipedPlants are what a planted process does just before its call.
var pipedPlants = map[string]func(){
	"printer":        func() { warnIgnored("a planted setting") },
	"printer-silent": func() { ignoredOut = io.Discard; warnIgnored("a planted setting") },
	"printer-stdout": func() { ignoredOut = os.Stdout; warnIgnored("a planted setting") },
	"line":           func() { fmt.Fprintln(os.Stderr, "a stray line") },
	"stdout-line":    func() { fmt.Println("a stray line") },
	"thread": func() {
		done := make(chan struct{})
		go func() { defer close(done); println("a stray line") }()
		<-done
	},
	"child":      strayChild,
	"descriptor": func() { syscall.Write(2, []byte("a stray line\n")) },
}

// pipedT is the confT of such a process.
type pipedT struct{ dir string }

func (p pipedT) Helper()             {}
func (p pipedT) Logf(string, ...any) {}
func (p pipedT) Cleanup(func())      {} // the parent removes everything
func (p pipedT) Errorf(format string, args ...any) {
	panic(fmt.Sprintf(format, args...))
}
func (p pipedT) Fatalf(format string, args ...any) { panic(fmt.Sprintf(format, args...)) }
func (p pipedT) Skipf(format string, args ...any)  { panic(fmt.Sprintf(format, args...)) }
func (p pipedT) TempDir() string {
	dir, err := os.MkdirTemp(p.dir, "case-")
	if err != nil {
		panic(err)
	}
	return dir
}

// runPipedChild runs the spec's one case and writes its row to spec.Verdict,
// never to a stream. It returns the exit status.
func runPipedChild(raw string) int {
	var spec pipedSpec
	if err := json.Unmarshal([]byte(raw), &spec); err != nil {
		return 3
	}
	row := reportResult{ID: spec.Case, Verdict: "fail"}
	transport := spec.Transport
	if transport == "" {
		transport = "file"
	}
	subroot := ""
	if spec.Corpus == "fetch-v2" {
		defer UseProdV2ForTests()()
		subroot = ProdV2CacheDir
	} else {
		defer UseFetchV1ForTests()()
	}
	var cf casesFile
	doc, err := os.ReadFile(filepath.Join(spec.Dir, "cases.json"))
	if err == nil {
		err = decodeCorpus(doc, &cf)
	}
	row.Detail = fmt.Sprintf("no such case (%v)", err)
	for _, c := range cf.Cases {
		if c.ID == spec.Case {
			confBeforeCall = pipedPlants[spec.Plant]
			row = runCaseRecovered(runOneCase, pipedT{filepath.Dir(spec.Verdict)}, spec.Dir, subroot, spec.Port, spec.Port2, "", c, transport)
		}
	}
	out, err := json.Marshal(row)
	if err == nil {
		err = os.WriteFile(spec.Verdict, out, 0o600)
	}
	if err != nil {
		return 4
	}
	return 0
}

// runPiped runs one case in a process of its own and returns what is wrong with
// it, empty for nothing: its verdict, and both its streams, byte for byte, but for
// the lines about the harness's own trust list (ownTrustLines).
func runPiped(t *testing.T, corpus, id, plant, wantStderr string) string {
	t.Helper()
	return runPipedSpec(t, pipedSpec{Corpus: corpus, Dir: repoCorpusOf(t, corpus), Case: id, Plant: plant, Verdict: filepath.Join(t.TempDir(), "verdict.json")}, wantStderr)
}

// runPipedSpec is runPiped for any pair.
func runPipedSpec(t confT, spec pipedSpec, wantStderr string) string {
	t.Helper()
	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("%v", err)
	}
	raw, err := json.Marshal(spec)
	if err != nil {
		t.Fatalf("%v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	cmd := exec.CommandContext(ctx, exe)
	cmd.Env = append(os.Environ(), envPiped+"="+string(raw))
	var stdout, stderr bytes.Buffer
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	var problems []string
	if err := cmd.Run(); err != nil {
		problems = append(problems, fmt.Sprintf("the process: %v", err))
	}
	var row reportResult
	if out, err := os.ReadFile(spec.Verdict); err != nil {
		problems = append(problems, "the process wrote no verdict")
	} else if err := json.Unmarshal(out, &row); err != nil || row.Verdict != "pass" {
		problems = append(problems, fmt.Sprintf("verdict %q: %s", row.Verdict, row.Detail))
	}
	channel := ProdV2Name
	if spec.Corpus == "fetch-v1" {
		channel = "v1"
	}
	printed := withoutLines(stderr.String(), ownTrustLines(t, channel, spec.Dir, "test", "test-and-other"))
	if printed != wantStderr {
		problems = append(problems, fmt.Sprintf("standard error %q, want %q", printed, wantStderr))
	}
	if stdout.Len() != 0 {
		problems = append(problems, fmt.Sprintf("standard output %q, want \"\"", stdout.String()))
	}
	return strings.Join(problems, "; ")
}

// pipedCases runs the shared list.
func pipedCases(t *testing.T) {
	for _, p := range []struct{ corpus, id string }{
		{"fetch-v1", "line-ok"},
		{"fetch-v1", "spelling-refused"},
		{"fetch-v1", "variable-1-signed-two-calls"},
		{"fetch-v2", "line-ok"},
		{"fetch-v2", "open-revoked-record"},
		{"fetch-v2", "variable-1-signed-two-calls"},
	} {
		t.Run(p.corpus+"/"+p.id, func(t *testing.T) {
			var cf casesFile
			raw, err := os.ReadFile(filepath.Join(repoCorpusOf(t, p.corpus), "cases.json"))
			if err == nil {
				err = decodeCorpus(raw, &cf)
			}
			if err != nil {
				t.Fatal(err)
			}
			want := ""
			for _, c := range cf.Cases {
				if c.ID == p.id {
					for _, line := range c.Expect.Notices {
						want += line + "\n"
					}
				}
			}
			if problem := runPiped(t, p.corpus, p.id, "", want); problem != "" {
				t.Error(problem)
			}
		})
	}
}

// plantPiped: the shipped printer's line is on standard error, whole and alone;
// and every other way to print, or a printer that prints nothing or elsewhere,
// is caught.
func plantPiped(t *testing.T) {
	notice := func() string {
		var buf bytes.Buffer
		ignoredMu.Lock()
		out, warned := ignoredOut, ignoredWarned
		ignoredOut, ignoredWarned = &buf, map[string]bool{}
		ignoredMu.Unlock()
		warnIgnored("a planted setting")
		ignoredMu.Lock()
		ignoredOut, ignoredWarned = out, warned
		ignoredMu.Unlock()
		return buf.String()
	}()
	if problem := runPiped(t, "fetch-v1", "line-ok", "printer", notice); problem != "" {
		t.Errorf("the printer's own line: %s", problem)
	}
	for _, p := range []struct{ plant, wantStderr, caught string }{
		{"printer-silent", notice, `standard error "", want "chtypes: WARNING`},
		{"printer-stdout", notice, `standard output "chtypes: WARNING`},
		{"line", "", `standard error "a stray line\n", want ""`},
		{"stdout-line", "", `standard output "a stray line\n", want ""`},
		{"thread", "", `standard error "a stray line\n", want ""`},
		{"child", "", `standard error "a stray line\n", want ""`},
		{"descriptor", "", `standard error "a stray line\n", want ""`},
	} {
		problem := runPiped(t, "fetch-v1", "line-ok", p.plant, p.wantStderr)
		if !strings.Contains(problem, p.caught) {
			t.Errorf("NOT CAUGHT: %s: %q", p.plant, problem)
			continue
		}
		t.Logf("caught: %s: %s", p.plant, problem)
	}
}

// plantPipedMarkSetByHand: the mark on a run that a person started is refused,
// never a run of no test that passes.
func plantPipedMarkSetByHand(t *testing.T) {
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.CommandContext(context.Background(), exe, "-test.run=^$")
	cmd.Env = append(os.Environ(), envPiped+"=1")
	out, err := cmd.CombinedOutput()
	want := envPiped + " is set, and this process was not started by the conformance runner: unset it"
	if err == nil || !strings.Contains(string(out), want) {
		t.Fatalf("NOT CAUGHT: %v, %q", err, out)
	}
	t.Logf("caught: %v: %s", err, out)
}
