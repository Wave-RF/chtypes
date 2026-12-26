// Command chtypes is the Go SDK's artifact tool: the one CLI surface every
// chtypes SDK spells identically (docs/guides/fetch-v1.md, sections 6 and 8):
//
//	chtypes fetch <spelling>... | --all [--platform <os-arch>] [--cache <dir>]
//	                                    [--lock <file>] [--frozen] [--offline] [--update] [--strict]
//	                                    [--allow-revoked] [--require-revocation-check] [--allow-unsigned]
//	                                    [--trusted-keys <file>]
//	chtypes verify [--cache <dir>] [--strict] [--trusted-keys <file>]
//	                                    re-verify the installed cache
//	chtypes list   [--cache <dir>] [--offline] [--strict]
//	                                    what is installed, and what is published
//	chtypes where  [--cache <dir>] [--strict] [--all]
//	                                    the cache root; --all: every search directory
//	chtypes resolve <spelling> [--json] [--cache <dir>] [--offline] [--strict] [--allow-unsigned]
//	                [--trusted-keys <file>]
//	                                    the build and manifest each platform resolves to; nothing installed
//	chtypes prune  [--line <line>] [--keep <n>] [--dry-run] [--cache <dir>] [--strict]
//	                                    remove the superseded builds of each line, keeping the newest n
//
// Run it without installing anything:
//
//	go run github.com/wave-rf/chtypes/go/v2/cmd/chtypes@latest fetch 26.8
//
// Progress and warnings go to stderr; `fetch` prints the installed directory
// of each request alone on stdout, so `dir="$(chtypes fetch 26.8)"` composes.
// Exit statuses: 0 ok, 2 usage, and for a failure the status of its error code
// in spec/fetch-v1/constants.json (docs/guides/fetch-v1.md section 8), read
// from the generated table, never hard-coded here.
//
// Environment: CHTYPES_CACHE (the cache), CHTYPES_DOWNLOAD_TOKEN, CHTYPES_TARGET
// (the default --platform) and CHTYPES_CACHE_STRICT=1 (--strict).
//
// The version says which channel the command speaks, and the last paragraph of
// `chtypes --help` says what that means. A development version, 2.0.0-dev.N, is
// UNSTABLE, staging only, not for production: it speaks the ABI v2 dev channel
// (spec/abi-v2/docs.md, rules r5 and r6), so it fetches only from
// https://registry-staging.wavehouse.dev/chtypes/v2-dev and trusts only the
// staging key; every option and variable that names another registry or another
// key, or that allows an unsigned artifact, is ignored with one warning; --lock,
// --frozen and --update are refused before any network call; and its cache is
// v2-dev, under an explicit cache or ${XDG_CACHE_HOME:-~/.cache}/chtypes. A
// released version speaks the production channel, which has overrides and pins,
// and its cache is v2 (docs/guides/fetch-v1.md, "Generation 2 after the lock").
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/signal"
	"runtime"
	"runtime/debug"
	"sort"
	"strings"
	"unicode"

	"github.com/wave-rf/chtypes/go/v2/internal/ocifetch"
	"github.com/wave-rf/chtypes/go/v2/internal/printed"
)

// usageHead is the usage text but for its last paragraph, the channel's.
const usageHead = `usage:
  chtypes fetch <spelling>... | --all [--platform <os-arch>] [--cache <dir>]
                                      [--lock <file>] [--frozen] [--offline] [--update] [--strict]
                                      [--allow-revoked] [--require-revocation-check] [--allow-unsigned]
                                      [--trusted-keys <file>]
  chtypes verify [--cache <dir>] [--strict] [--trusted-keys <file>]
                                      re-verify the installed cache
  chtypes list   [--cache <dir>] [--offline] [--strict]
                                      what is installed, and what is published
  chtypes where  [--cache <dir>] [--strict] [--all]
                                      the cache root; --all: every directory searched, in order
  chtypes resolve <spelling> [--json] [--cache <dir>] [--offline] [--strict] [--allow-unsigned]
                  [--trusted-keys <file>]
                                      the build and manifest each platform resolves to, verified; installs nothing
  chtypes prune  [--line <line>] [--keep <n>] [--dry-run] [--cache <dir>] [--strict]
                                      remove the builds of each line newer ones supersede, keeping the newest n (default 1)
  chtypes --version

--offline (or CHTYPES_OFFLINE=1): read the cache only, make no request
--strict (or CHTYPES_CACHE_STRICT=1): a cache that cannot be read is CHTYPES_CACHE_UNUSABLE, never "not installed"
--allow-revoked: use a revoked build anyway, with a warning (this call only; never a lock or an update)
--require-revocation-check: a revocation status that cannot be read is an error, not a warning
--allow-unsigned: use an artifact no trusted signature covers, with a warning (this call only; never what a lock pins)
--trusted-keys <file>: trust the public keys this JSON file lists, instead of the default ones, with a notice
exit statuses: 0 ok, 2 usage, otherwise the failure's own status (docs/guides/fetch-v1.md section 8)

`

// usageText is the usage text: its last paragraph is the active channel's.
func usageText() string { return usageHead + ocifetch.HelpNotice() }

// usageError is exit 2.
type usageError struct{ msg string }

func (e *usageError) Error() string { return e.msg }

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt)
	defer stop()
	os.Exit(run(ctx, os.Args[1:], os.Stdout, os.Stderr))
}

// printer is an output for people: what is written to it prints as
// printed.Text gives it.
type printer struct{ w io.Writer }

func (p printer) Write(b []byte) (int, error) {
	if _, err := io.WriteString(p.w, printed.Text(string(b))); err != nil {
		return 0, err
	}
	return len(b), nil
}

// printDir prints a directory alone on its line, for a script to read, as
// printed.OneLine gives it.
func printDir(w io.Writer, dir string) {
	if p, ok := w.(printer); ok {
		w = p.w
	}
	fmt.Fprintln(w, printed.OneLine(dir))
}

// jsonLine is v as one line of JSON. encoding/json writes U+007F to U+009F as
// they are, so they are escaped here.
func jsonLine(v any) (string, error) {
	b, err := json.Marshal(v)
	if err != nil {
		return "", err
	}
	var out strings.Builder
	for _, r := range string(b) {
		if unicode.IsControl(r) {
			fmt.Fprintf(&out, `\u%04x`, r)
		} else {
			out.WriteRune(r)
		}
	}
	return out.String(), nil
}

func run(ctx context.Context, args []string, stdout, stderr io.Writer) int {
	stdout, stderr = printer{stdout}, printer{stderr}
	if len(args) == 0 {
		fmt.Fprint(stderr, usageText())
		return 2
	}
	// -h and --help print the usage to stdout and exit 0 wherever they appear.
	for _, a := range args {
		if a == "--" {
			break
		}
		if a == "-h" || a == "--help" {
			fmt.Fprint(stdout, usageText())
			return 0
		}
	}
	var err error
	switch args[0] {
	case "fetch":
		err = cmdFetch(ctx, args[1:], stdout, stderr)
	case "verify":
		err = cmdVerify(args[1:], stdout, stderr)
	case "list":
		err = cmdList(ctx, args[1:], stdout, stderr)
	case "where":
		err = cmdWhere(args[1:], stdout, stderr)
	case "resolve":
		err = cmdResolve(ctx, args[1:], stdout, stderr)
	case "prune":
		err = cmdPrune(args[1:], stdout, stderr)
	case "--version":
		fmt.Fprintf(stdout, "chtypes %s\n", version())
		return 0
	default:
		err = &usageError{fmt.Sprintf("unknown command %q", args[0])}
	}
	if err == nil {
		return 0
	}
	if errors.Is(err, flag.ErrHelp) {
		return 0
	}
	var ue *usageError
	if errors.As(err, &ue) {
		fmt.Fprintf(stderr, "chtypes: %s\n", ue.msg)
		fmt.Fprint(stderr, usageText())
		return 2
	}
	fmt.Fprintf(stderr, "%s\n", err)
	return exitStatus(err)
}

// exitStatus is the process status for a failure: the status of its shared
// error code, from the generated table; any other failure is a refused
// request or option, which is a usage error.
func exitStatus(err error) int {
	var fe *ocifetch.FetchError
	if errors.As(err, &fe) {
		return fe.Code.ExitCode()
	}
	return 2
}

// version is the binding's own version as the build reports it, without the
// module path's "v"; an untagged or dev build is 0.0.0-dev.
func version() string {
	if bi, ok := debug.ReadBuildInfo(); ok && bi.Main.Version != "" && bi.Main.Version != "(devel)" {
		return strings.TrimPrefix(bi.Main.Version, "v")
	}
	return "0.0.0-dev"
}

func newFlagSet(name string, stderr io.Writer) *flag.FlagSet {
	fs := flag.NewFlagSet(name, flag.ContinueOnError)
	fs.SetOutput(stderr)
	fs.Usage = func() { fmt.Fprint(stderr, usageText()) }
	return fs
}

// parseInterleaved parses flags that may come before, between or after the
// positional arguments, which the standard flag package alone does not.
func parseInterleaved(fs *flag.FlagSet, args []string) ([]string, error) {
	var positional []string
	for {
		if err := fs.Parse(args); err != nil {
			if errors.Is(err, flag.ErrHelp) {
				return nil, err
			}
			return nil, &usageError{err.Error()}
		}
		rest := fs.Args()
		if len(rest) == 0 {
			return positional, nil
		}
		if rest[0] == "--" {
			return append(positional, rest[1:]...), nil
		}
		positional = append(positional, rest[0])
		args = rest[1:]
	}
}

type commonFlags struct {
	platform, cache string
	offline, strict bool
	allowUnsigned   bool
	op              ocifetch.Operation // the command, whatever number of calls it makes
}

func (c *commonFlags) bind(fs *flag.FlagSet, withPlatform, withOffline bool) {
	fs.StringVar(&c.cache, "cache", "", "the cache root (default: $CHTYPES_CACHE, else the per-user cache; `chtypes where`)")
	fs.BoolVar(&c.strict, "strict", false, "a cache that cannot be read is CHTYPES_CACHE_UNUSABLE, never not-installed (default: $CHTYPES_CACHE_STRICT=1)")
	if withPlatform {
		fs.StringVar(&c.platform, "platform", "", "platform key <os>-<arch> (default: this host, or $CHTYPES_TARGET)")
	}
	if withOffline {
		fs.BoolVar(&c.offline, "offline", false, "read the cache only; never the network (default: $CHTYPES_OFFLINE=1)")
	}
}

// printWarning prints one warning of the fetch layer. Its texts begin with
// "chtypes: ", some with "WARNING: " after it, for a program that prints them as
// they are; a line of this command says each once.
func printWarning(stderr io.Writer, w string) {
	fmt.Fprintf(stderr, "chtypes: warning: %s\n", strings.TrimPrefix(strings.TrimPrefix(w, "chtypes: "), "WARNING: "))
}

// bindAllowUnsigned adds --allow-unsigned, which fetch and resolve alone take.
func (c *commonFlags) bindAllowUnsigned(fs *flag.FlagSet) {
	fs.BoolVar(&c.allowUnsigned, "allow-unsigned", false, "use an artifact no trusted signature covers, with a warning (this call only; never what a lock pins)")
}

// bindTrustedKeys adds --trusted-keys, which fetch, resolve and verify alone take.
// The file is read by the first call that needs it, not here.
func (c *commonFlags) bindTrustedKeys(fs *flag.FlagSet) {
	fs.Func("trusted-keys", "trust the public keys this JSON `file` lists, instead of the default ones, with a notice", func(path string) error {
		c.op.TrustFile(path)
		return nil
	})
}

// options are the fetch options every command shares: the cache, strict mode
// when --strict asks for it (else CHTYPES_CACHE_STRICT decides), and
// --allow-unsigned and --trusted-keys where the command takes them.
func (c *commonFlags) options() *ocifetch.Options {
	opts := &ocifetch.Options{CacheDir: c.cache, Offline: c.offline, AllowUnsigned: c.allowUnsigned, Operation: &c.op}
	if c.strict {
		strict := true
		opts.StrictCache = &strict
	}
	return opts
}

// strictMode is whether strict mode is on: --strict, else CHTYPES_CACHE_STRICT=1.
func (c *commonFlags) strictMode() bool {
	return c.strict || os.Getenv(ocifetch.EnvCacheStrictName) == "1"
}

// offlineMode is whether the fetch is offline: --offline, else CHTYPES_OFFLINE=1.
func (c *commonFlags) offlineMode() bool {
	return c.offline || os.Getenv(ocifetch.EnvOfflineName) == "1"
}

// printNotes prints what the cache says about itself in the default mode: a
// warning per root or entry it could not read, and the 0.x hint.
func printNotes(stderr io.Writer, opts *ocifetch.Options) {
	for _, note := range ocifetch.MissingNotes(opts) {
		fmt.Fprintf(stderr, "chtypes: %s\n", note)
	}
}

// platformKey is the requested platform, validated, or "" for the host's own.
func (c *commonFlags) platformKey() (string, error) {
	p := c.platform
	if p == "" {
		p = os.Getenv("CHTYPES_TARGET")
	}
	if p == "" {
		return "", nil
	}
	if _, err := ocifetch.CheckPlatform(p); err != nil {
		return "", err
	}
	return p, nil
}

func cmdFetch(ctx context.Context, args []string, stdout, stderr io.Writer) error {
	fs := newFlagSet("fetch", stderr)
	var cf commonFlags
	cf.bind(fs, true, true)
	cf.bindAllowUnsigned(fs)
	cf.bindTrustedKeys(fs)
	var all, frozen, update, allowRevoked, requireRevocationCheck bool
	var lock string
	fs.BoolVar(&all, "all", false, "every line the registry publishes (with --offline, every line installed; with --frozen, every request the lock pins)")
	fs.StringVar(&lock, "lock", "", "write the lock to this file after resolving (with --frozen: the lock to enforce; default chtypes.lock)")
	fs.BoolVar(&update, "update", false, "re-resolve every locked request and rewrite the lock (requires --lock)")
	fs.BoolVar(&frozen, "frozen", false, "fetch exactly what the lock pins, by digest, without resolving")
	fs.BoolVar(&allowRevoked, "allow-revoked", false, "use a build a verified revocation refuses, with one warning (this call only; never --lock or --update)")
	fs.BoolVar(&requireRevocationCheck, "require-revocation-check", false, "a revocation status that cannot be read is the transport's error, not a warning")
	spellings, err := parseInterleaved(fs, args)
	if err != nil {
		return err
	}
	// A dev SDK pins nothing: the refusal comes before anything else, the
	// network above all (rule r6).
	if lock != "" || frozen || update {
		if probe := (&ocifetch.Options{Frozen: frozen, LockPath: lock, Update: update}); ocifetch.PinningRefusedFor(probe) {
			return &usageError{ocifetch.PinningRefused}
		}
	}
	platform, err := cf.platformKey()
	if err != nil {
		return err
	}
	switch {
	case update && frozen:
		return &usageError{"--update re-resolves and --frozen forbids resolving; pass one"}
	case update && lock == "":
		return &usageError{"--update requires --lock <file>"}
	case update && cf.offline:
		return &usageError{"--update resolves against the registry and --offline forbids the network; pass one"}
	case all && len(spellings) > 0:
		return &usageError{fmt.Sprintf("--all fetches every line; drop the version arguments (%s)", strings.Join(spellings, " "))}
	case !all && !update && len(spellings) == 0:
		return &usageError{"a ClickHouse version spelling is required (or --all)"}
	}
	// Every request, before the first one is fetched.
	for _, s := range spellings {
		if err := ocifetch.CheckSpelling(s); err != nil {
			return err
		}
	}
	opts := cf.options()
	opts.Frozen, opts.LockPath = frozen, lock
	if lock != "" && !frozen {
		opts.LockWrite = true
	}
	opts.Update = update
	opts.AllowRevoked, opts.RequireRevocationCheck = allowRevoked, requireRevocationCheck
	if all || update {
		// Before the lines are looked up, which judges no signature by itself.
		if err := ocifetch.CheckTrust(opts); err != nil {
			return err
		}
	}
	if update {
		// An update's requests are the lock's own, whatever was named.
		spellings, err = lockedSpellings(lock)
		if err != nil {
			return err
		}
	} else if all {
		switch {
		case frozen:
			spellings, err = lockedSpellings(lock)
		case cf.offlineMode():
			spellings, err = installedLines(opts, platform)
		default:
			spellings, err = ocifetch.ListTags(ctx, opts)
		}
		if err != nil {
			return err
		}
	}
	// --all --offline goes over the installed lines. One held only by builds
	// this call does not trust fails, and the lines after it are still tried:
	// each such failure is printed, and the last is the command's.
	// (Under --frozen the lines are the lock's, and any failure stops.)
	var refused error
	for _, s := range spellings {
		res, err := ocifetch.Ensure(ctx, ocifetch.Request{Spelling: s, Platform: platform}, opts)
		if all && !frozen && cf.offlineMode() && errors.Is(err, ocifetch.ErrArtifactUntrusted) {
			if refused != nil {
				fmt.Fprintln(stderr, refused)
			}
			refused = err
			continue
		}
		if err != nil {
			return err
		}
		for _, w := range res.Warnings {
			printWarning(stderr, w)
		}
		printDir(stdout, res.Dir)
	}
	return refused
}

// What --all means: every two-part line the registry publishes, or offline
// every line installed for the platform (installedLines), or with --frozen
// every request the lock pins (lockedSpellings), which is also what --update
// re-resolves.

// lockedSpellings is the requests the lock at path holds, sorted.
func lockedSpellings(path string) ([]string, error) {
	if path == "" {
		path = ocifetch.LockDefaultFile
	}
	l, err := ocifetch.ReadLock(path)
	if err != nil {
		return nil, err
	}
	out := make([]string, 0, len(l.Requests))
	for s := range l.Requests {
		out = append(out, s)
	}
	sort.Strings(out)
	return out, nil
}

// installedLines is the lines that have an installed build for platform (""
// means this host), in numeric order, whoever signed it. It makes no request.
// With no such build it is CHTYPES_ARTIFACT_MISSING.
func installedLines(opts *ocifetch.Options, platform string) ([]string, error) {
	if platform == "" {
		platform = runtime.GOOS + "-" + runtime.GOARCH
	}
	inst, err := ocifetch.ListInstalled(opts)
	if err != nil {
		return nil, err
	}
	seen := map[string]bool{}
	var lines []string
	for _, r := range inst {
		if s := lineOf(r.Version); r.Platform == platform && s != "" && !seen[s] {
			seen[s] = true
			lines = append(lines, s)
		}
	}
	if len(lines) == 0 {
		return nil, ocifetch.NothingInstalled(opts, platform)
	}
	ocifetch.SortLines(lines)
	return lines, nil
}

// lineOf is the two-part spelling of a four-part version.
func lineOf(version string) string {
	parts := strings.Split(version, ".")
	if len(parts) < 2 {
		return ""
	}
	return parts[0] + "." + parts[1]
}

func cmdVerify(args []string, stdout, stderr io.Writer) error {
	fs := newFlagSet("verify", stderr)
	var cf commonFlags
	cf.bind(fs, false, false)
	cf.bindTrustedKeys(fs)
	if rest, err := parseInterleaved(fs, args); err != nil {
		return err
	} else if len(rest) > 0 {
		return &usageError{fmt.Sprintf("verify takes no positional arguments (%s)", strings.Join(rest, " "))}
	}
	opts := cf.options()
	results, err := ocifetch.VerifyInstalled(opts)
	if err != nil {
		return err
	}
	root, _ := ocifetch.CacheRoot(opts)
	if len(results) == 0 {
		// An empty pass must never look like a good one (public issue #486):
		// say that nothing was verified, and why when the cache says why. In
		// strict mode it is a failure, so a mounted cache can be health-checked.
		fmt.Fprintf(stderr, "chtypes: verified 0 builds under %s\n", root)
		printNotes(stderr, opts)
		if cf.strictMode() {
			return &ocifetch.FetchError{Code: ocifetch.CodeArtifactMissing,
				Msg: fmt.Sprintf("chtypes: no build is installed under %s, and strict mode needs one [%s]", root, ocifetch.CodeArtifactMissing)}
		}
		return nil
	}
	printNotes(stderr, opts)
	bad, revoked := 0, 0
	for _, r := range results {
		switch {
		case r.Revocation != nil:
			// A build a stored revocation refuses (docs/guides/fetch-v1.md,
			// "Build-level revocation"); it is reported whatever its bytes say.
			revoked++
			fmt.Fprintf(stderr, "REVOKED %s %s %s: %s\n", r.Version, r.Platform, r.Dir, r.Detail)
		case !r.OK:
			bad++
			fmt.Fprintf(stderr, "MISMATCH %-16s %-14s %s: %s\n", r.Version, r.Platform, r.Dir, r.Detail)
		}
	}
	if revoked > 0 {
		// Exit 11 wins over a mismatch's 1: a revocation is the more specific finding.
		return &ocifetch.FetchError{Code: ocifetch.CodeArtifactRevoked,
			Msg: fmt.Sprintf("chtypes: %d of %d installed build(s) under %s are revoked [%s]",
				revoked, len(results), root, ocifetch.CodeArtifactRevoked)}
	}
	if bad > 0 {
		return &ocifetch.FetchError{Code: ocifetch.CodeArtifactCorrupt,
			Msg: fmt.Sprintf("chtypes: %d of %d installed build(s) under %s do not match what was verified when they were installed [%s]",
				bad, len(results), root, ocifetch.CodeArtifactCorrupt)}
	}
	return nil
}

func cmdList(ctx context.Context, args []string, stdout, stderr io.Writer) error {
	fs := newFlagSet("list", stderr)
	var cf commonFlags
	cf.bind(fs, false, true)
	if rest, err := parseInterleaved(fs, args); err != nil {
		return err
	} else if len(rest) > 0 {
		return &usageError{fmt.Sprintf("list takes no positional arguments (%s)", strings.Join(rest, " "))}
	}
	opts := cf.options()
	installed, err := ocifetch.ListInstalled(opts)
	if err != nil {
		return err
	}
	for _, r := range installed {
		fmt.Fprintf(stdout, "installed %s %s %s\n", r.Version, r.Platform, printed.OneLine(r.Dir))
	}
	printNotes(stderr, opts)
	if cf.offlineMode() {
		return nil
	}
	lines, err := ocifetch.ListTags(ctx, opts)
	if err != nil {
		return err
	}
	// The registry lists lines, not platforms or support: whether a line is
	// supported is unknown here (the channel statement is out of v1).
	for _, l := range lines {
		fmt.Fprintf(stdout, "published %s support unknown\n", l)
	}
	return nil
}

func cmdWhere(args []string, stdout, stderr io.Writer) error {
	fs := newFlagSet("where", stderr)
	var cf commonFlags
	cf.bind(fs, false, false)
	all := fs.Bool("all", false, "print every directory searched (the cache root first, then the system directories), one per line")
	if rest, err := parseInterleaved(fs, args); err != nil {
		return err
	} else if len(rest) > 0 {
		return &usageError{fmt.Sprintf("where takes no positional arguments (%s)", strings.Join(rest, " "))}
	}
	opts := cf.options()
	root, err := ocifetch.CacheRoot(opts)
	if err != nil {
		return err
	}
	if cf.strictMode() {
		// Strict mode checks the root before naming it.
		if _, err := ocifetch.ProbeCache(opts); err != nil {
			return err
		}
	}
	if *all {
		dirs, err := ocifetch.SearchDirs(opts)
		if err != nil {
			return err
		}
		for _, d := range dirs {
			printDir(stdout, d)
		}
		return nil
	}
	printDir(stdout, root)
	return nil
}

// resolution is one `chtypes resolve --json` element: the same members, in
// the same order, from every binding's CLI.
type resolution struct {
	Platform string `json:"platform"`
	Version  string `json:"version"`
	Build    string `json:"build"`
	Manifest string `json:"manifest"`
}

func cmdResolve(ctx context.Context, args []string, stdout, stderr io.Writer) error {
	fs := newFlagSet("resolve", stderr)
	var cf commonFlags
	cf.bind(fs, false, true)
	cf.bindAllowUnsigned(fs)
	cf.bindTrustedKeys(fs)
	asJSON := fs.Bool("json", false, "print one JSON array, one object per platform, instead of one line per platform")
	rest, err := parseInterleaved(fs, args)
	if err != nil {
		return err
	}
	if len(rest) != 1 {
		return &usageError{fmt.Sprintf("resolve takes exactly one version spelling (got %d)", len(rest))}
	}
	opts := cf.options()
	out, warnings, err := ocifetch.Resolve(ctx, rest[0], opts)
	if err != nil {
		return err
	}
	for _, w := range warnings {
		printWarning(stderr, w)
	}
	if *asJSON {
		doc := make([]resolution, 0, len(out))
		for _, r := range out {
			doc = append(doc, resolution{Platform: r.Platform, Version: r.Version, Build: r.Build, Manifest: string(r.Manifest)})
		}
		line, err := jsonLine(doc)
		if err != nil {
			return err
		}
		fmt.Fprintln(stdout, line)
		return nil
	}
	for _, r := range out {
		fmt.Fprintf(stdout, "resolved %s %s %s %s\n", r.Version, r.Platform, r.Build, r.Manifest)
	}
	return nil
}

func cmdPrune(args []string, stdout, stderr io.Writer) error {
	fs := newFlagSet("prune", stderr)
	var cf commonFlags
	cf.bind(fs, false, false)
	line := fs.String("line", "", "prune only this line, such as 26.8 (default: every line)")
	keep := fs.Int("keep", 1, "how many of each line's newest builds to keep, per platform (at least 1)")
	dryRun := fs.Bool("dry-run", false, "print what would be removed, and remove nothing")
	if rest, err := parseInterleaved(fs, args); err != nil {
		return err
	} else if len(rest) > 0 {
		return &usageError{fmt.Sprintf("prune takes no positional arguments (%s); a line is --line <line>", strings.Join(rest, " "))}
	}
	if *keep < 1 {
		return &usageError{fmt.Sprintf("--keep is at least 1, not %d", *keep)}
	}
	if *line != "" && !ocifetch.IsLine(*line) {
		return &usageError{fmt.Sprintf("--line takes a two-part line such as 26.8, not %q", *line)}
	}
	opts := cf.options()
	results, err := ocifetch.Prune(opts, ocifetch.PruneOptions{Line: *line, Keep: *keep, DryRun: *dryRun})
	if err != nil {
		return err
	}
	removed := 0
	for _, r := range results {
		word := "pruned"
		switch {
		case r.InUse:
			word = "in-use"
		case *dryRun:
			word = "would-prune"
		}
		if !r.InUse {
			removed++
		}
		fmt.Fprintf(stdout, "%s %s %s %s\n", word, r.Version, r.Platform, printed.OneLine(r.Dir))
	}
	printNotes(stderr, opts)
	root, _ := ocifetch.CacheRoot(opts)
	if *dryRun {
		fmt.Fprintf(stderr, "chtypes: would prune %d build(s) under %s\n", removed, root)
	} else {
		fmt.Fprintf(stderr, "chtypes: pruned %d build(s) under %s\n", removed, root)
	}
	return nil
}
