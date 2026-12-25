package main

import (
	"bytes"
	"encoding/base64"
	"fmt"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
)

// A signature's base64 text is random, and now and then it holds text that
// scripts/lint-public.sh refuses in a tracked file. The generator reads the
// linter's own rules and signs such a statement again with one more space at
// its end, which changes the signature and no member of the statement. What still
// matches after maxPadding spaces is never written.

const maxPadding = 16

// lintRules are the linter's rules: text for any file of the corpus, and signed
// for a signature's text, which has no whitespace.
type lintRules struct{ text, signed []*regexp.Regexp }

var rules lintRules

// paddedBundles are the bundles whose statement got spaces: how many, by their bytes.
var paddedBundles = map[string]int{}

// parseLintRules reads what `lint-public.sh --print-rules` prints. A rule it
// cannot read is an error, and so is an empty list.
func parseLintRules(printed string) (lintRules, error) {
	var r lintRules
	kinds := map[string]int{}
	for line := range strings.Lines(printed) {
		kind, rest, ok := strings.Cut(strings.TrimSuffix(line, "\n"), "\t")
		pattern, _, _ := strings.Cut(rest, "\t")
		if !ok || pattern == "" {
			return r, fmt.Errorf("a rule of an unknown form: %q", line)
		}
		kinds[kind]++
		switch kind {
		case "LITERAL":
			pattern = regexp.QuoteMeta(rest)
		case "REGEX", "LOCALPATH":
		default:
			return r, fmt.Errorf("a rule of an unknown kind: %q", kind)
		}
		// Go's regexp has no lookbehind: the character before is matched instead.
		re, err := regexp.Compile("(?i)" + lookbehind.ReplaceAllString(pattern, `(?:^|[^$1])`))
		switch {
		case err != nil && strings.Contains(pattern, `\s+`):
			continue // it needs whitespace, which no signature's text has
		case err != nil:
			return r, fmt.Errorf("a rule this generator cannot read: %w", err)
		}
		r.signed = append(r.signed, re)
		if kind != "LOCALPATH" { // the linter allows some of those by name
			r.text = append(r.text, re)
		}
	}
	for _, kind := range []string{"LITERAL", "REGEX", "LOCALPATH"} {
		if kinds[kind] == 0 {
			return r, fmt.Errorf("no %s rule", kind)
		}
	}
	return r, nil
}

var lookbehind = regexp.MustCompile(`\(\?<!\[([^\]]+)\]\)`)

func loadLintRules(root string) {
	out, err := exec.Command("bash", filepath.Join(root, "scripts", "lint-public.sh"), "--print-rules").Output()
	if err == nil {
		rules, err = parseLintRules(string(out))
	}
	if err != nil {
		fatalf("reading the rules of scripts/lint-public.sh: %v", err)
	}
}

func matchesAny(res []*regexp.Regexp, text []byte) bool {
	for _, re := range res {
		if re.Match(text) {
			return true
		}
	}
	return false
}

// signedBundle is render's bundle over the statement and its signature, with as
// many spaces after the statement as its text needs. Past maxPadding it is
// returned as it is, and refusedFiles names its file.
func signedBundle(statement []byte, payloadType string, sign func(message []byte) []byte, render func(statement []byte, sig string) []byte) []byte {
	for n := 0; ; n++ {
		sig := base64.StdEncoding.EncodeToString(sign(pae(payloadType, statement)))
		if n < maxPadding && matchesAny(rules.signed, []byte(`"`+sig+`"`)) {
			statement = append(bytes.Clone(statement), ' ')
			continue
		}
		bundle := render(statement, sig)
		if n > 0 {
			paddedBundles[string(bundle)] = n
		}
		return bundle
	}
}

var signatureText = regexp.MustCompile(`"sig":\s*("[A-Za-z0-9+/=]*")`)

// refusedFiles names each file of the set that the linter would refuse.
func refusedFiles(fs *FileSet) []string {
	var out []string
	for _, p := range fs.Paths() {
		data, ok := fs.Get(p)
		if !ok {
			continue // a link
		}
		refused := matchesAny(rules.text, data)
		for _, m := range signatureText.FindAllSubmatch(data, -1) {
			refused = refused || matchesAny(rules.signed, m[1])
		}
		if refused {
			out = append(out, p)
		}
	}
	return out
}

// checkLintRules stops the generator over a file the linter would refuse, and
// prints which statements got spaces.
func checkLintRules(fs *FileSet) {
	if len(rules.signed) == 0 || len(rules.text) == 0 {
		fatalf("the rules of scripts/lint-public.sh were not read: nothing is written unchecked")
	}
	if refused := refusedFiles(fs); len(refused) > 0 {
		fatalf("scripts/lint-public.sh would refuse, also with %d spaces after a statement: %s", maxPadding, strings.Join(refused, ", "))
	}
	for _, p := range fs.Paths() {
		if data, ok := fs.Get(p); ok && paddedBundles[string(data)] > 0 {
			fmt.Printf("genfixtures: %d space(s) after the signed statement of %s\n", paddedBundles[string(data)], p)
		}
	}
}

// selftestLintRules plants signatures whose text the linter refuses.
func selftestLintRules() {
	refusedText, err := base64.StdEncoding.DecodeString("AAAA/ci" + "/AAAA")
	if err != nil {
		panic(err)
	}
	// until answers a refused signature until the message ends in n spaces.
	until := func(n int) func([]byte) []byte {
		return func(m []byte) []byte {
			if len(m)-len(bytes.TrimRight(m, " ")) < n {
				return refusedText
			}
			return []byte("clean")
		}
	}
	statement := []byte(`{"a":1}`)
	for _, c := range []struct{ need, spaces int }{{0, 0}, {1, 1}, {3, 3}, {maxPadding, maxPadding}, {maxPadding + 1, maxPadding}} {
		got := signedBundle(statement, dssePayloadType, until(c.need), func(st []byte, sig string) []byte {
			return bundleOf("", dssePayloadType, st, []dsseSignature{{Sig: sig}})
		})
		fs := NewFileSet()
		fs.Put("trees/planted", got)
		refused := refusedFiles(fs)
		if n := paddedBundles[string(got)]; n != c.spaces {
			fatalf("selftest: a signature that is clean after %d spaces got %d", c.need, n)
		}
		if want := c.need > maxPadding; (len(refused) == 1) != want {
			fatalf("selftest: a signature that is clean after %d spaces: refused files %v", c.need, refused)
		}
		delete(paddedBundles, string(got))
	}
	good := "LITERAL\ta b\nREGEX\t(?<![A-Z])planted\nLOCALPATH\t/home/\tx\ty\n"
	if _, err := parseLintRules(good); err != nil {
		fatalf("selftest: %v", err)
	}
	for name, printed := range map[string]string{
		"no rule": "", "no literal": strings.Replace(good, "LITERAL\ta b\n", "", 1), "an unknown kind": good + "OTHER\tx\n",
		"a rule without a pattern": good + "REGEX\t\n", "a rule Go cannot read": good + "REGEX\t(?!x)y\n",
	} {
		if _, err := parseLintRules(printed); err == nil {
			fatalf("selftest: %s among the linter's rules is not refused", name)
		}
	}
	fmt.Printf("genfixtures --selftest: a signature the linter refuses is signed again, and a file it would refuse is never written; %d rules read\n", len(rules.signed))
}
