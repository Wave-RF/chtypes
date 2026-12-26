package ocifetch

import "strings"

// helpnotice.go — the last paragraph of `chtypes --help`: what the channel this
// process speaks means for its user. The four bindings print it word for word;
// scripts/check-cli-parity.sh holds each command line to the notice of its own
// version, in scripts/cli-parity/help-notice-dev.txt and
// help-notice-release.txt.

const helpNoticeDev = `Channel {name}, which a development version speaks: UNSTABLE, staging only, not for production.
It fetches only from {base} and trusts only that registry's key.
An option or a variable that names another registry or another key, or that allows an unsigned
artifact, is ignored with a warning; --lock, --frozen and --update are refused (spec/abi-v2/docs.md, rule r6).
The cache is {cache} under --cache or CHTYPES_CACHE, else ${XDG_CACHE_HOME:-~/.cache}/chtypes/{cache}.
`

const helpNoticeRelease = `Channel {name}, which a released version speaks.
It fetches from {base}, or from the bases that CHTYPES_ARTIFACTS_URL names.
The cache is {cache} under --cache or CHTYPES_CACHE, else ${XDG_CACHE_HOME:-~/.cache}/chtypes/{cache}.
`

// HelpNotice is that paragraph, from the active channel's own values. A channel
// that refuses every pin is the dev channel's kind (rule r6).
func HelpNotice() string {
	c := active()
	text := helpNoticeRelease
	if !c.pinnable {
		text = helpNoticeDev
	}
	return strings.NewReplacer("{name}", c.name, "{base}", c.bases[0], "{cache}", c.rootLeaf).Replace(text)
}
