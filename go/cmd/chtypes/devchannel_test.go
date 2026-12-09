package main

// devchannel_test.go — the command line under the ABI v2 dev channel
// (spec/abi-v2/docs.md, rules r5 and r6). The first tests run the in-process
// CLI switched to the dev channel; the last builds the real binary without the
// test-seams build tag, proves from its build settings and symbol table that
// no test seam is compiled into it, and proves the same answers from it.
// Nothing here reaches the network.

import (
	"debug/buildinfo"
	"go/ast"
	"go/build/constraint"
	"go/parser"
	"go/token"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"runtime"
	"slices"
	"strings"
	"testing"

	"github.com/wave-rf/chtypes/go/v2/internal/ocifetch"
)

func TestDevWhereIsTheSubroot(t *testing.T) {
	t.Cleanup(ocifetch.UseDevChannelForTests())
	dir := t.TempDir()
	if code, out, _ := runCLI(t, map[string]string{"CHTYPES_CACHE": dir}, "where"); code != 0 || strings.TrimSpace(out) != filepath.Join(dir, "v2-dev") {
		t.Errorf("where under CHTYPES_CACHE = %d %q, want %s/v2-dev (rule r5)", code, out, dir)
	}
	if code, out, _ := runCLI(t, nil, "where", "--cache", dir); code != 0 || strings.TrimSpace(out) != filepath.Join(dir, "v2-dev") {
		t.Errorf("where --cache = %d %q, want %s/v2-dev (rule r5)", code, out, dir)
	}
	xdg := t.TempDir()
	t.Setenv("XDG_CACHE_HOME", xdg)
	if code, out, _ := runCLI(t, nil, "where"); code != 0 || strings.TrimSpace(out) != filepath.Join(xdg, "chtypes", "v2-dev") {
		t.Errorf("where = %d %q, want ${XDG_CACHE_HOME}/chtypes/v2-dev (rule r5)", code, out)
	}
}

// #530 and #527: `where --all` lists the search directories, the root through
// its v2-dev subroot first, and the built-in system directories are v2-dev's.
func TestDevWhereAllListsTheSubrootedSearchDirs(t *testing.T) {
	t.Cleanup(ocifetch.UseDevChannelForTests())
	dir := t.TempDir()
	want := filepath.Join(dir, "v2-dev") + "\n/usr/local/share/chtypes/v2-dev\n/opt/chtypes/v2-dev\n"
	if code, out, _ := runCLI(t, nil, "where", "--all", "--cache", dir); code != 0 || out != want {
		t.Errorf("where --all = %d %q, want %q", code, out, want)
	}
}

// #528: CHTYPES_OFFLINE=1 is `--offline`: `list` prints what is installed and
// asks the registry for nothing (no "published" line), and `fetch` with
// nothing installed is CHTYPES_ARTIFACT_MISSING, not a network error. The
// zero-request count is in internal/ocifetch (TestDevOfflineEnv...).
func TestDevOfflineEnvIsTheOfflineFlag(t *testing.T) {
	t.Cleanup(ocifetch.UseDevChannelForTests())
	dir := t.TempDir()
	env := map[string]string{"CHTYPES_CACHE": dir, "CHTYPES_OFFLINE": "1"}
	if code, out, errs := runCLI(t, env, "list"); code != 0 || strings.Contains(out, "published") {
		t.Errorf("list under CHTYPES_OFFLINE=1 = %d %q %q; want exit 0 and no published lines", code, out, errs)
	}
	code, _, errs := runCLI(t, env, "fetch", "26.8", "--platform", "linux-amd64")
	if code == 0 || !strings.Contains(errs, "CHTYPES_ARTIFACT_MISSING") {
		t.Errorf("fetch under CHTYPES_OFFLINE=1 = %d %q; want CHTYPES_ARTIFACT_MISSING", code, errs)
	}
}

func TestDevRefusesLockFrozenAndUpdate(t *testing.T) {
	t.Cleanup(ocifetch.UseDevChannelForTests())
	lock := filepath.Join(t.TempDir(), "chtypes.lock")
	for _, args := range [][]string{
		{"fetch", "26.8", "--lock", lock},
		{"fetch", "26.8", "--frozen"},
		{"fetch", "26.8", "--frozen", "--lock", lock},
		{"fetch", "--update", "--lock", lock},
		{"fetch", "--all", "--frozen"},
	} {
		code, out, errText := runCLI(t, map[string]string{"CHTYPES_CACHE": t.TempDir()}, args...)
		if code != 2 || out != "" || !strings.Contains(errText, ocifetch.PinningRefused) {
			t.Errorf("%v = %d stdout %q stderr %q: want exit 2 and the dev-channel refusal", args, code, out, errText)
		}
	}
	if _, err := os.Stat(lock); !os.IsNotExist(err) {
		t.Errorf("a refused --lock wrote %s", lock)
	}
}

// TestRealBinarySpeaksTheDevChannel builds cmd/chtypes as a user's `go
// install` would and runs it: the subroot, the default root, the pinning
// refusals and the one-time warnings for each ignored override all come from
// a binary no test seam reaches.
//
// The build removes GOFLAGS from its environment and passes an empty -tags, so
// the binary is built as a user's is even when this test runs under a GOFLAGS
// that names the seams tag. The answers below cannot tell the two builds apart
// (no selector is called in either), so the build settings and the symbol
// table are what prove it: seamFindings must name the seams in a test binary
// of this package, which carries them (the first plant), must name the seams
// tag in a real build of this command made with it (the second plant), and
// must find nothing in the real binary. The first plant is compiled with `go
// test -c` because the binary `go test` runs has no symbol table to read.
func TestRealBinarySpeaksTheDevChannel(t *testing.T) {
	if _, err := exec.LookPath("go"); err != nil {
		t.Skipf("SKIPPED: no go toolchain on PATH to build the real binary (%v)", err)
	}
	seams := seamDefinitions(t)
	plant := filepath.Join(t.TempDir(), "seams.test")
	if out, err := exec.CommandContext(t.Context(), "go", "test", "-c", "-tags="+seams.tag, "-o", plant, ".").CombinedOutput(); err != nil {
		t.Fatalf("go test -c (the seam guard's plant): %v\n%s", err, out)
	}
	planted := strings.Join(seamFindings(t, plant, seams), "\n") + "\n"
	for _, want := range []string{
		"build setting -tags names " + seams.tag + " ",
		"symbol " + seams.pkg + ".current\n",
		"symbol " + seams.pkg + ".UseDevChannelForTests\n",
		"symbol testing.",
	} {
		if !strings.Contains(planted, want) {
			t.Fatalf("the seam guard did not find %q in a test binary, which carries the seams; it found:\n%s", want, planted)
		}
	}
	exe := func(name string) string {
		if runtime.GOOS == "windows" {
			return name + ".exe"
		}
		return name
	}
	// The second plant is a real build of this command with the seams tag:
	// the guard must name the tag in its build settings, so a real binary
	// built that way can never pass.
	tagged := filepath.Join(t.TempDir(), exe("chtypes-tagged"))
	taggedBuild := exec.CommandContext(t.Context(), "go", "build", "-tags="+seams.tag, "-o", tagged, ".")
	taggedBuild.Env = withoutGOFLAGS(os.Environ())
	if out, err := taggedBuild.CombinedOutput(); err != nil {
		t.Fatalf("go build -tags=%s (the seam guard's second plant): %v\n%s", seams.tag, err, out)
	}
	taggedFound := strings.Join(seamFindings(t, tagged, seams), "\n") + "\n"
	if want := "build setting -tags names " + seams.tag + " "; !strings.Contains(taggedFound, want) {
		t.Fatalf("the seam guard did not find %q in a real binary built with the seams tag; it found:\n%s", want, taggedFound)
	}
	// The real binary is built as a user's is: GOFLAGS removed from the
	// environment, and an empty -tags.
	bin := filepath.Join(t.TempDir(), exe("chtypes"))
	build := exec.CommandContext(t.Context(), "go", "build", "-tags=", "-o", bin, ".")
	build.Env = withoutGOFLAGS(os.Environ())
	if out, err := build.CombinedOutput(); err != nil {
		t.Fatalf("go build: %v\n%s", err, out)
	}
	if found := seamFindings(t, bin, seams); len(found) > 0 {
		t.Fatalf("the real binary carries test seams:\n%s", strings.Join(found, "\n"))
	}
	xdg := t.TempDir()
	run := func(env []string, args ...string) (int, string, string) {
		t.Helper()
		cmd := exec.CommandContext(t.Context(), bin, args...)
		cmd.Env = append([]string{"HOME=" + t.TempDir(), "XDG_CACHE_HOME=" + xdg, "PATH=" + os.Getenv("PATH")}, env...)
		var out, errb strings.Builder
		cmd.Stdout, cmd.Stderr = &out, &errb
		err := cmd.Run()
		code := 0
		if ee, ok := err.(*exec.ExitError); ok {
			code = ee.ExitCode()
		} else if err != nil {
			t.Fatal(err)
		}
		return code, out.String(), errb.String()
	}
	if code, out, _ := run(nil, "where"); code != 0 || strings.TrimSpace(out) != filepath.Join(xdg, "chtypes", "v2-dev") {
		t.Errorf("the real binary's default root = %d %q, want ${XDG_CACHE_HOME}/chtypes/v2-dev", code, out)
	}
	cache := t.TempDir()
	if code, out, _ := run([]string{"CHTYPES_CACHE=" + cache}, "where"); code != 0 || strings.TrimSpace(out) != filepath.Join(cache, "v2-dev") {
		t.Errorf("the real binary under CHTYPES_CACHE = %d %q, want <CHTYPES_CACHE>/v2-dev", code, out)
	}
	if code, _, errText := run([]string{"CHTYPES_CACHE=" + cache}, "fetch", "26.8", "--frozen"); code != 2 || !strings.Contains(errText, ocifetch.PinningRefused) {
		t.Errorf("the real binary's fetch --frozen = %d %q, want exit 2 and the dev-channel refusal", code, errText)
	}
	overrides := []string{
		"CHTYPES_CACHE=" + cache,
		"CHTYPES_ARTIFACTS_URL=http://127.0.0.1:9/chtypes/v1",
		"CHTYPES_TRUSTED_KEYS=" + ocifetch.TestKeys[0].Ed25519Hex,
		"CHTYPES_ALLOW_UNSIGNED=1",
	}
	code, out, errText := run(overrides, "fetch", "26.8", "--offline", "--platform", "linux-amd64")
	if code != 1 || out != "" || !strings.Contains(errText, string(ocifetch.CodeArtifactMissing)) {
		t.Errorf("an offline fetch from an empty dev cache = %d %q %q, want CHTYPES_ARTIFACT_MISSING", code, out, errText)
	}
	for _, name := range []string{"CHTYPES_ARTIFACTS_URL", "CHTYPES_TRUSTED_KEYS", "CHTYPES_ALLOW_UNSIGNED"} {
		if n := strings.Count(errText, "WARNING: "+name+" is set and IGNORED"); n != 1 {
			t.Errorf("%s was warned about %d times by the real binary, want exactly once:\n%s", name, n, errText)
		}
	}
}

// seamSet is what seamFindings looks for, derived from the source of the
// fetch layer, never listed by hand: the build tag seams.go is compiled under,
// the fetch layer's import path and its module's, and the top-level names
// seams.go defines that the build without the tag (active_default.go) does
// not.
type seamSet struct {
	tag, pkg, module string
	only             []string
}

func seamDefinitions(t *testing.T) seamSet {
	t.Helper()
	var s seamSet
	s.pkg = reflect.TypeFor[ocifetch.Options]().PkgPath()
	i := strings.LastIndex(s.pkg, "/internal/")
	if i < 0 {
		t.Fatalf("the fetch layer's import path %q has no /internal/ element to derive its module from", s.pkg)
	}
	s.module = s.pkg[:i]
	dir := filepath.Join("..", "..", "internal", "ocifetch")
	seamsExpr, seamsNames := topLevel(t, filepath.Join(dir, "seams.go"))
	twinExpr, twinNames := topLevel(t, filepath.Join(dir, "active_default.go"))
	tag, ok := seamsExpr.(*constraint.TagExpr)
	if !ok {
		t.Fatalf("seams.go's build constraint is %v, want one tag", seamsExpr)
	}
	s.tag = tag.Tag
	if not, ok := twinExpr.(*constraint.NotExpr); !ok || not.String() != "!"+s.tag {
		t.Fatalf("active_default.go's build constraint is %v, want !%s", twinExpr, s.tag)
	}
	for _, n := range seamsNames {
		if !slices.Contains(twinNames, n) {
			s.only = append(s.only, n)
		}
	}
	// The pin: a derivation that lost the selectors, the channel state or the
	// twin's subtraction would otherwise let the guard pass on anything.
	if !slices.Contains(s.only, "UseFetchV1ForTests") || !slices.Contains(s.only, "current") || slices.Contains(s.only, "active") {
		t.Fatalf("the names only seams.go defines were derived as %v: want UseFetchV1ForTests and current, and not active", s.only)
	}
	return s
}

// topLevel parses one Go file and returns its build constraint and the names
// of its top-level functions (methods excluded), variables, constants and
// types.
func topLevel(t *testing.T, path string) (constraint.Expr, []string) {
	t.Helper()
	src, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var expr constraint.Expr
	for line := range strings.SplitSeq(string(src), "\n") {
		if strings.HasPrefix(line, "package ") {
			break
		}
		if constraint.IsGoBuild(line) {
			if expr, err = constraint.Parse(line); err != nil {
				t.Fatalf("%s: %v", path, err)
			}
		}
	}
	if expr == nil {
		t.Fatalf("%s has no //go:build line", path)
	}
	f, err := parser.ParseFile(token.NewFileSet(), path, src, 0)
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	for _, d := range f.Decls {
		switch d := d.(type) {
		case *ast.FuncDecl:
			if d.Recv == nil {
				names = append(names, d.Name.Name)
			}
		case *ast.GenDecl:
			for _, spec := range d.Specs {
				switch spec := spec.(type) {
				case *ast.ValueSpec:
					for _, n := range spec.Names {
						names = append(names, n.Name)
					}
				case *ast.TypeSpec:
					names = append(names, spec.Name.Name)
				}
			}
		}
	}
	return expr, names
}

// withoutGOFLAGS is env with every GOFLAGS entry removed, so a child go
// command takes its flags from its own command line only.
func withoutGOFLAGS(env []string) []string {
	kept := make([]string, 0, len(env))
	for _, kv := range env {
		if !strings.HasPrefix(kv, "GOFLAGS=") {
			kept = append(kept, kv)
		}
	}
	return kept
}

// seamFindings lists what of the test seams the binary at bin carries: a
// -tags build setting that names the seams tag; a symbol of a name only
// seams.go defines, or of this module and named for tests; and the testing
// package, which seams.go is this module's only non-test importer of. It
// fails the test when it cannot read bin's build settings or symbol table, or
// when the table has no devChannel symbol: a guard that read a stripped
// binary, or another module's, would otherwise find nothing and pass.
func seamFindings(t *testing.T, bin string, s seamSet) []string {
	t.Helper()
	info, err := buildinfo.ReadFile(bin)
	if err != nil {
		t.Fatalf("reading the build settings of %s: %v", bin, err)
	}
	var found []string
	for _, setting := range info.Settings {
		if setting.Key == "-tags" && slices.Contains(strings.Split(setting.Value, ","), s.tag) {
			found = append(found, "build setting -tags names "+s.tag+" (-tags="+setting.Value+")")
		}
	}
	out, err := exec.CommandContext(t.Context(), "go", "tool", "nm", bin).Output()
	if err != nil {
		t.Fatalf("go tool nm %s: %v", bin, err)
	}
	control := false
	for line := range strings.SplitSeq(string(out), "\n") {
		fields := strings.Fields(line)
		if len(fields) == 0 {
			continue
		}
		name := fields[len(fields)-1]
		inPkg, isInPkg := strings.CutPrefix(name, s.pkg+".")
		base, _, _ := strings.Cut(inPkg, ".")
		switch {
		case isInPkg && base == "devChannel":
			control = true
		case isInPkg && slices.Contains(s.only, base),
			(strings.HasPrefix(name, s.module+"/") || strings.HasPrefix(name, s.module+".")) && strings.Contains(name, "ForTest"),
			strings.HasPrefix(name, "testing."):
			found = append(found, "symbol "+name)
		}
	}
	if !control {
		t.Fatalf("go tool nm %s lists no %s.devChannel: the guard cannot read this binary's symbols", bin, s.pkg)
	}
	return found
}
