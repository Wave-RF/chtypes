package ocifetch

// json.go — the one JSON reader every other file in this package uses. A
// document that repeats a key is not valid (docs/guides/fetch-v1.md §4): every
// document this package reads (statements, manifests, indexes, tag lists, lock
// files, cases) is walked once for repeats, at any depth, before it is
// unmarshalled. What a document fails on is a class and a byte offset,
// never a key or any other text of it (§8).

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
)

// jsonError is why a document could not be read.
type jsonError struct {
	class  string
	offset int64 // of the byte after which it is known; 0 for none
}

const (
	jsonSyntax        = "syntax error"
	jsonRepeatedKey   = "duplicate key"
	jsonLoneSurrogate = "a lone surrogate escape"
	jsonNotUTF8       = "not UTF-8"
	jsonNoObject      = "not an object"
	jsonShape         = "a member of another type than its own"
)

func (e *jsonError) Error() string {
	if e.offset == 0 {
		return e.class
	}
	return fmt.Sprintf("%s at byte %d", e.class, e.offset)
}

// repeatsKey reports whether err is a document that repeats a key.
func repeatsKey(err error) bool {
	var je *jsonError
	return errors.As(err, &je) && je.class == jsonRepeatedKey
}

// jsonFailure is an error of encoding/json without the text it quotes.
func jsonFailure(err error) error {
	var syntax *json.SyntaxError
	var shape *json.UnmarshalTypeError
	switch {
	case err == nil:
		return nil
	case errors.As(err, &syntax):
		return &jsonError{jsonSyntax, syntax.Offset}
	case errors.As(err, &shape):
		return &jsonError{jsonShape, shape.Offset}
	default:
		return &jsonError{class: jsonSyntax}
	}
}

// strictUnmarshal decodes data into v, refusing any object in it (at any
// nesting depth) that repeats a key. It does not reject unknown fields: the
// predicate and statement shapes intentionally tolerate fields this package
// does not read (docs/guides/fetch-v1.md §4.1's "core's firm predicate").
func strictUnmarshal(data []byte, v any) error {
	if err := checkNoDuplicateKeys(data); err != nil {
		return err
	}
	return jsonFailure(json.Unmarshal(data, v))
}

// strictUnmarshalObject is strictUnmarshal of a document that is an object.
func strictUnmarshalObject(data []byte, v any) error {
	if err := checkNoDuplicateKeys(data); err != nil {
		return err
	}
	if jsonKind(data) != kindObject {
		return &jsonError{class: jsonNoObject}
	}
	return jsonFailure(json.Unmarshal(data, v))
}

// noObject is why err's document cannot be read at all: it is no JSON, no
// object, or repeats a key. It is nil for an object that has a member of
// another type than its own.
func noObject(err error) error {
	var je *jsonError
	if errors.As(err, &je) && je.class != jsonShape {
		return je
	}
	return nil
}

// checkNoDuplicateKeys refuses data that is not one JSON value, or that repeats
// a key in any object of it. Two spellings of one key are the same key.
func checkNoDuplicateKeys(data []byte) error {
	// The syntax first, by the parser, which also bounds how deep it nests.
	var whole json.RawMessage
	if err := json.Unmarshal(data, &whole); err != nil {
		return jsonFailure(err)
	}
	return skipValue(json.NewDecoder(bytes.NewReader(data)))
}

// skipValue consumes exactly one JSON value (scalar, array or object) from
// dec, recursing into objects and arrays to check every nested object for a
// repeated key.
func skipValue(dec *json.Decoder) error {
	tok, err := dec.Token()
	if err != nil {
		return jsonFailure(err)
	}
	delim, ok := tok.(json.Delim)
	if !ok {
		return nil // a scalar: string, number, bool or null
	}
	seen := make(map[string]bool)
	for dec.More() {
		if delim == '{' {
			keyTok, err := dec.Token()
			if err != nil {
				return jsonFailure(err)
			}
			key, _ := keyTok.(string) // the syntax is checked: a key is a string
			if seen[key] {
				return &jsonError{jsonRepeatedKey, dec.InputOffset()}
			}
			seen[key] = true
		}
		if err := skipValue(dec); err != nil {
			return err
		}
	}
	_, err = dec.Token() // the closing bracket
	return jsonFailure(err)
}
