package ocifetch

// printed.go — what a message may hold of what a server sent
// (docs/guides/fetch-v1.md §8, "What an error may print"). A value that no
// signature covers is named by its length and hash, unless it has one of the
// few forms that can be printed; a signed one is printed when it has its
// field's form, and named by its kind otherwise. The config blob's values have
// the rule of §4 (printableValue, printableJSON), and a 410's the one of §2
// (retired.go).

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"regexp"
	"strconv"
)

// textBareMax is the longest server value a refusal prints as itself.
const textBareMax = 64

var bareTextRegex = regexp.MustCompile(`^[A-Za-z0-9._+-]*$`)

// printableValue is how a refusal prints a value of the config blob, of the
// lock file, or of the document a lock's pin disagrees with (§4): the text
// itself when it is at most 64 characters, all from [A-Za-z0-9._+-]; otherwise
// its length and hash, so nothing hostile (a terminal escape, a very long line)
// reaches a log or a terminal.
func printableValue(text string) string {
	if len(text) <= textBareMax && bareTextRegex.MatchString(text) {
		return text
	}
	return lengthAndHash(text)
}

// lengthAndHash names a value without showing any of it: its length in UTF-8
// bytes and the first 16 lowercase hex digits of its sha256.
func lengthAndHash(text string) string {
	sum := sha256.Sum256([]byte(text))
	return fmt.Sprintf("(%d bytes, sha256 %s)", len(text), hex.EncodeToString(sum[:8]))
}

// printableJSON is printableValue of one member of the config blob, as the
// server sent it: a string's decoded text, the received bytes of anything else,
// and "null" for an absent one.
func printableJSON(raw json.RawMessage) string {
	if raw == nil {
		return "null"
	}
	if text, ok := jsonText(raw); ok {
		return printableValue(text)
	}
	return printableValue(string(raw))
}

// jsonText is the text of raw when it is a JSON string.
func jsonText(raw json.RawMessage) (text string, ok bool) {
	if len(raw) == 0 || raw[0] != '"' {
		return "", false
	}
	return text, json.Unmarshal(raw, &text) == nil
}

// printableDigest is a descriptor's digest: whole when it is one.
func printableDigest(d Digest) string {
	if d.Valid() {
		return string(d)
	}
	return lengthAndHash(string(d))
}

// The forms of the signed fields a message prints.
var (
	buildForm       = regexp.MustCompile(`^[0-9]{8}\.[0-9]{6}$`)
	fingerprintForm = regexp.MustCompile(`^(sha256:)?[0-9a-f]{64}$`)
)

// hasSignedForm reports whether text has the form a signed statement's field
// requires. A field with no form here is never printed.
func hasSignedForm(field, text string) bool {
	switch field {
	case "_type", "predicateType":
		switch text {
		case StatementType, PredicateTypeArtifact, PredicateTypeGoldens, PredicateTypeFixtures,
			PredicateTypeChannel, PredicateTypeRevocation:
			return true
		}
	case "manifest":
		return Digest(text).Valid()
	case "library_sha256":
		return recordHexPattern.MatchString(text)
	case "abi_fingerprint":
		return fingerprintForm.MatchString(text)
	case "clickhouse_version":
		return recordVersionPattern.MatchString(text)
	case "build":
		return buildForm.MatchString(text)
	case "os", "arch":
		for _, p := range Platforms {
			if (field == "os" && text == p.OS) || (field == "arch" && text == p.Architecture) {
				return true
			}
		}
	}
	return false
}

// printableOf is the value v of the field a message names of an installed or an
// offered build's document: the config blob's (§4) or the signed predicate's.
func printableOf(what, field, v string) string {
	if what == whatConfigBlob {
		return printableValue(v)
	}
	return printableSigned(field, v)
}

// printableSigned is the value v of a signed statement's field: itself when it
// has the field's form, else its JSON kind.
func printableSigned(field string, v any) string {
	switch v := v.(type) {
	case nil:
		return "absent or null"
	case string:
		if hasSignedForm(field, v) {
			return v
		}
		return kindString
	case bool:
		return kindBool
	case float64:
		if n, ok := asInt(v); ok && field == "abi" {
			return strconv.Itoa(n)
		}
		return kindNumber
	case []any:
		return kindArray
	default:
		return kindObject
	}
}

// What a message calls a value it does not print.
const (
	kindString = "a string of another form"
	kindBool   = "a boolean"
	kindNumber = "a number of another form"
	kindArray  = "an array"
	kindObject = "an object"
)

// jsonKind is what a message calls a signed value it does not print, from the
// value as it was signed.
func jsonKind(raw json.RawMessage) string {
	raw = bytes.TrimSpace(raw)
	if len(raw) == 0 {
		return "absent"
	}
	switch raw[0] {
	case '"':
		return kindString
	case 't', 'f':
		return kindBool
	case 'n':
		return "null"
	case '[':
		return kindArray
	case '{':
		return kindObject
	}
	return kindNumber
}
