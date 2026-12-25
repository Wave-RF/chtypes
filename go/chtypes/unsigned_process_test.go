package chtypes

// unsigned_process_test.go — what the fetch layer prints once per process, in
// a process of its own: the real standard error and the real once-only set,
// through the public entry point (docs/guides/fetch-v1.md §4).

import (
	"bytes"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/wave-rf/chtypes/go/v2/internal/ocifetch"
)

const unsignedProcessEnv = "CHTYPES_TEST_UNSIGNED_PROCESS"

// trustedProcessEnv holds the key that process passes as its TrustedKeys option.
const trustedProcessEnv = "CHTYPES_TEST_UNSIGNED_PROCESS_KEY"

// A process whose environment sets CHTYPES_ALLOW_UNSIGNED and CHTYPES_TRUSTED_KEYS
// and that fetches one spelling twice, the second time through another registry,
// prints one line for each, and one per fetch for the keys it trusts.
func TestTheUnsignedVariableIsNamedOncePerProcess(t *testing.T) {
	root, err := filepath.Abs("../../tests/fixtures/fetch-v2")
	if err != nil {
		t.Fatal(err)
	}
	key, err := os.ReadFile(filepath.Join(root, "test-key", "public.hex"))
	if err != nil {
		t.Skipf("SKIPPED: the fetch-v2 fixtures are not beside this checkout (%v)", err)
	}
	const notRead = " is set, and this channel does not read it; it is ignored"
	for _, value := range []string{"", "1"} {
		child := exec.CommandContext(t.Context(), os.Args[0], "-test.run=^TestUnsignedVariableProcess$", "-test.count=1", "-test.v")
		child.Env = append(os.Environ(), unsignedProcessEnv+"=1", ocifetch.EnvAllowUnsignedName+"="+value,
			"CHTYPES_CACHE="+t.TempDir(), trustedProcessEnv+"="+strings.TrimSpace(string(key)), "CHTYPES_TRUSTED_KEYS="+value,
			"CHTYPES_ARTIFACTS_URL=file://"+filepath.Join(root, "trees", "trust", "v2", "chtypes", "v1"))
		var stdout, stderr bytes.Buffer
		child.Stdout, child.Stderr = &stdout, &stderr
		if err := child.Run(); err != nil || strings.Count(stdout.String(), "fetched ") != 2 {
			t.Fatalf("value %q: the process ended with %v\n%s%s", value, err, &stdout, &stderr)
		}
		want := 0
		if value != "" {
			want = 1
		}
		for _, name := range []string{"CHTYPES_ALLOW_UNSIGNED", "CHTYPES_TRUSTED_KEYS"} {
			if got := strings.Count(stderr.String(), "chtypes: WARNING: "+name+notRead+"\n"); got != want || strings.Count(stderr.String(), name) != want {
				t.Errorf("value %q: the line of %s was printed %d times, want %d: %q", value, name, got, want, &stderr)
			}
		}
		if got := strings.Count(stderr.String(), "chtypes: WARNING: trusting 1 key(s) from the trusted-keys option instead of the default trust list: "); got != 2 {
			t.Errorf("value %q: the keys trusted were named %d times, want once for each of the two fetches: %q", value, got, &stderr)
		}
	}
}

// TestUnsignedVariableProcess is the process the test above starts.
func TestUnsignedVariableProcess(t *testing.T) {
	if os.Getenv(unsignedProcessEnv) == "" {
		t.Skip("SKIPPED: only the process TestTheUnsignedVariableIsNamedOncePerProcess starts runs this")
	}
	defer ocifetch.UseProdV2ForTests()()
	for range 2 {
		reg, err := NewRegistry(WithFetchOptions(FetchOptions{SystemDirs: []string{}, AllowUnsigned: true, TrustedKeys: []string{os.Getenv(trustedProcessEnv)}}))
		if err != nil {
			t.Fatal(err)
		}
		res, err := reg.Fetch(t.Context(), "t-no-bundle-allow-unsigned")
		if host := runtime.GOOS + "-" + runtime.GOARCH; host != "linux-arm64" {
			// The fixture has this one platform. The variable is read before the index is.
			var refused *ArtifactError
			if !errors.As(err, &refused) || refused.Code != CodeArtifactUnpublished {
				t.Fatalf("on %s: %v", host, err)
			}
			t.Log("fetched nothing for " + host)
			continue
		}
		if err != nil {
			t.Fatal(err)
		}
		t.Log("fetched " + res.Build)
	}
}
