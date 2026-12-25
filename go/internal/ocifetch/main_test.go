package ocifetch

// main_test.go — which fetch contract this package's tests run under.
//
// This module's non-test binaries speak the ABI v2 dev channel (channel.go).
// Most tests here, and TestConformanceV1 above all, exercise the v1 fetch
// contract the dev channel narrows: the fetch-v1 conformance cases
// (tests/fixtures/fetch-v1) are its specification, and every one names its own
// fixture registry and the test key, sets locks, and reads schema-1 records and
// abi-1 predicates. So the package runs under UseFetchV1ForTests, and the
// tests of the dev channel itself (devchannel_test.go) each switch to it with
// UseDevChannelForTests for their own duration.

import (
	"fmt"
	"os"
	"testing"
)

func TestMain(m *testing.M) {
	// A process the conformance runner started for one case, on pipes: it makes
	// that case's calls and prints nothing of its own.
	if spec := os.Getenv(envPiped); spec != "" {
		// Set by hand, the mark would run no test and judge nothing printed.
		if len(os.Args) != 1 {
			fmt.Fprintf(os.Stderr, "%s is set, and this process was not started by the conformance runner: unset it\n", envPiped)
			os.Exit(2)
		}
		os.Exit(runPipedChild(spec))
	}
	dir, err := os.MkdirTemp("", "ocifetch-tls-")
	if err != nil {
		panic(err)
	}
	fixtureTLSDir = dir
	restore := UseFetchV1ForTests()
	code := m.Run()
	restore()
	_ = os.RemoveAll(dir)
	os.Exit(code)
}
