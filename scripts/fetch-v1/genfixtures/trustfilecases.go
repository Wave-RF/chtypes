package main

import (
	"fmt"
	"slices"
	"strconv"
	"strings"
)

// trustfilecases.go — the file `--trusted-keys` names: the documents a command
// line reads in "trusted-keys/", and what it makes of each in
// "trusted-keys/cases.json". A binding's own tests run its command line over
// them; no conformance runner does.

// trustFileCase is one file and its outcome on the production generation-2
// channel. File is null where the command is given a path that does not exist.
type trustFileCase struct {
	Name string  `json:"name"`
	File *string `json:"file"`
	// OK is whether the list is taken; KeyIDs are then its keys', in order.
	OK     bool     `json:"ok"`
	KeyIDs []string `json:"keyids"`
	// Text is, for a file that is taken, the whole line on standard error that
	// says which keys are trusted; else the whole error, a usage error (exit
	// status 2) that comes before any request.
	Text string `json:"text"`
}

type trustFileEntry struct{ keyid, algorithm, key string }

func (e trustFileEntry) json() string {
	return fmt.Sprintf(`{"keyid": %q, "algorithm": %q, "public_key_hex": %q}`, e.keyid, e.algorithm, e.key)
}

func trustFile(schema string, entries ...string) string {
	return `{"schema": ` + schema + `, "keys": [` + strings.Join(entries, ", ") + "]}\n"
}

func putTrustFileCases(fs *FileSet) {
	own, other := corpusAlgorithm(), otherAlgorithm()
	where := C.Texts.TrustListFile
	var cases []trustFileCase
	put := func(name, text string, ok bool, keys []SigningKey, content *string) {
		c := trustFileCase{Name: name, OK: ok, KeyIDs: []string{}, Text: text}
		if content != nil {
			file := name + ".json"
			fs.Put("trusted-keys/"+file, []byte(*content))
			c.File = &file
		}
		for _, k := range keys {
			c.KeyIDs = append(c.KeyIDs, k.KeyID)
		}
		cases = append(cases, c)
	}
	taken := func(name, content string, keys ...SigningKey) {
		var ids []string
		for _, k := range keys {
			ids = append(ids, k.KeyID)
		}
		put(name, filled(C.Texts.WarningTrustReplaced, "n", strconv.Itoa(len(keys)), "source", where, "keyids", strings.Join(ids, ", ")),
			true, keys, &content)
	}
	refused := func(name, text, content string, slots ...string) {
		put(name, filled(text, append([]string{"where", where}, slots...)...), false, nil, &content)
	}
	malformed := func(name, content string) { refused(name, C.Texts.TrustFileMalformed, content) }
	shape := func(name, content string) { refused(name, C.Texts.TrustFileWrongShape, content) }

	of := func(k SigningKey) trustFileEntry { return trustFileEntry{k.KeyID, own, publicHex(k)} }
	good, second := of(testKey), of(otherKey)
	one := trustFile("1", good.json())
	with := func(edit func(e *trustFileEntry)) string {
		e := good
		edit(&e)
		return e.json()
	}
	wrongID := with(func(e *trustFileEntry) { e.keyid = strings.Repeat("0", 16) })
	otherAlg := with(func(e *trustFileEntry) { e.algorithm = other })
	unknownAlg := with(func(e *trustFileEntry) { e.algorithm = "ML-DSA-65" })
	short := with(func(e *trustFileEntry) { e.key = e.key[2:] })
	smallKey := slices.Clone(testKey.Public)
	copy(smallKey[len(smallKey)-32:], append([]byte{1}, make([]byte, 31)...))
	small := with(func(e *trustFileEntry) { e.key = fmt.Sprintf("%x", smallKey); e.keyid = KeyID(smallKey) })
	smallWrongID := with(func(e *trustFileEntry) { e.key = fmt.Sprintf("%x", smallKey) })

	// Taken.
	taken("one-key", one, testKey)
	taken("two-keys", trustFile("1", second.json(), good.json()), otherKey, testKey)
	limit := C.TrustedKeysFile.MaxBytes
	padded := func(size int) string { return strings.Repeat(" ", size-len(one)) + one }
	taken("at-the-size-limit", padded(limit), testKey)

	// Not read, or no JSON document of its own.
	put("missing", filled(C.Texts.TrustFileUnreadable, "where", where), false, nil, nil)
	refused("over-the-size-limit", C.Texts.TrustFileTooLarge, padded(limit+1), "limit", strconv.Itoa(limit))
	malformed("empty", "")
	malformed("not-json", publicHex(testKey)+"\n")
	malformed("two-documents", one+one)
	malformed("comma-after-the-last-key", `{"schema": 1, "keys": [`+good.json()+",]}\n")
	malformed("byte-order-mark", "\xef\xbb\xbf"+one)
	malformed("not-utf-8", strings.Replace(one, own, "\xc3\x28", 1))
	malformed("schema-twice", `{"schema": 1, "schema": 1, "keys": [`+good.json()+"]}\n")
	malformed("keyid-twice", trustFile("1", strings.Replace(good.json(), "{", `{"keyid": "`+good.keyid+`", `, 1)))

	// Another shape.
	shape("a-list", "["+good.json()+"]\n")
	shape("schema-2", trustFile("2", good.json()))
	// schema is the integer written 1: no other spelling of the number, and no
	// other value a language takes for it.
	shape("schema-1.0", trustFile("1.0", good.json()))
	shape("schema-1e0", trustFile("1e0", good.json()))
	shape("schema-true", trustFile("true", good.json()))
	shape("schema-a-string", trustFile(`"1"`, good.json()))
	shape("schema-missing", `{"keys": [`+good.json()+"]}\n")
	shape("keys-missing", `{"schema": 1}`+"\n")
	shape("keys-an-object", `{"schema": 1, "keys": `+good.json()+"}\n")
	shape("unknown-member", `{"schema": 1, "keys": [`+good.json()+`], "note": ""}`+"\n")
	shape("entry-a-string", trustFile("1", `"`+good.key+`"`))
	shape("entry-unknown-member", trustFile("1", strings.Replace(good.json(), "{", `{"note": "", `, 1)))
	shape("entry-without-keyid", trustFile("1", strings.Replace(good.json(), `"keyid": "`+good.keyid+`", `, "", 1)))
	shape("entry-without-algorithm", trustFile("1", strings.Replace(good.json(), `"algorithm": "`+own+`", `, "", 1)))
	shape("entry-algorithm-null", trustFile("1", strings.Replace(good.json(), `"`+own+`"`, "null", 1)))
	shape("key-upper-case", trustFile("1", with(func(e *trustFileEntry) { e.key = strings.ToUpper(e.key) })))
	shape("key-not-hex", trustFile("1", with(func(e *trustFileEntry) { e.key = "zz" + e.key[2:] })))
	shape("key-odd-digits", trustFile("1", with(func(e *trustFileEntry) { e.key = e.key[1:] })))
	shape("key-line-break", trustFile("1", with(func(e *trustFileEntry) { e.key += "\n" })))
	shape("keyid-upper-case", trustFile("1", with(func(e *trustFileEntry) { e.keyid = strings.ToUpper(e.keyid) })))
	shape("keyid-too-long", trustFile("1", with(func(e *trustFileEntry) { e.keyid += "00" })))

	// The right shape, and no list a call can use.
	refused("no-keys", C.Texts.TrustFileNoKeys, trustFile("1"))
	refused("unknown-algorithm", C.Texts.TrustUnknownAlgorithm, trustFile("1", unknownAlg), "n", "1")
	wrongAlgorithm := []string{"n", "1", "got", other, "want", own}
	refused("other-algorithm", C.Texts.TrustWrongAlgorithm, trustFile("1", otherAlg), wrongAlgorithm...)
	size := func(n int) []string {
		return []string{"n", strconv.Itoa(n), "got", strconv.Itoa(len(testKey.Public) - 1), "algorithm", own, "want", strconv.Itoa(len(testKey.Public))}
	}
	refused("wrong-length", C.Texts.TrustWrongLength, trustFile("1", short), size(1)...)
	refused("small-order", C.Texts.TrustSmallOrder, trustFile("1", small), "n", "1")
	refused("wrong-keyid", C.Texts.TrustWrongKeyID, trustFile("1", wrongID), "n", "1")
	refused("wrong-keyid-second", C.Texts.TrustWrongKeyID, trustFile("1", second.json(), wrongID), "n", "2")

	// Two faults: the whole file's shape first, then entry by entry; in an
	// entry the algorithm, the length, small order, the key id.
	shape("shape-after-other-algorithm", trustFile("1", otherAlg, with(func(e *trustFileEntry) { e.keyid = "" })))
	refused("wrong-keyid-before-other-algorithm", C.Texts.TrustWrongKeyID, trustFile("1", wrongID, otherAlg), "n", "1")
	refused("other-algorithm-and-wrong-length", C.Texts.TrustWrongAlgorithm,
		trustFile("1", with(func(e *trustFileEntry) { e.algorithm, e.key = other, e.key[2:] })), wrongAlgorithm...)
	refused("wrong-length-and-wrong-keyid", C.Texts.TrustWrongLength, trustFile("1", short), size(1)...)
	refused("small-order-and-wrong-keyid", C.Texts.TrustSmallOrder, trustFile("1", smallWrongID), "n", "1")

	fs.Put("trusted-keys/cases.json", canonicalJSON(struct {
		Schema int             `json:"schema"`
		Cases  []trustFileCase `json:"cases"`
	}{1, cases}))
}
