//go:build !linux && !darwin

package ocifetch

import (
	"errors"
	"os"
)

// The conformance runner judges what a call prints, so where it cannot capture
// that, its cases fail by name rather than pass unjudged.
var errNoCapture = errors.New("this platform's standard descriptors cannot be captured")

func dupDescriptor(int) (*os.File, error) { return nil, errNoCapture }

func redirectDescriptor(int, int) error { return errNoCapture }
