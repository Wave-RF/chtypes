//go:build !chtypes_testseams

package ocifetch

// active_default.go — the contract a build without the chtypes_testseams tag
// fetches under. That build is every consumer's: it has no test-only selector
// (seams.go is compiled only under the tag), so it speaks the dev channel,
// always.

// active is the contract this process fetches under: the dev channel.
func active() *channel { return &devChannel }
