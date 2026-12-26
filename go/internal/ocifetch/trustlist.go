package ocifetch

// trustlist.go — the keys one call trusts (docs/guides/fetch-v1.md §4). A
// channel verifies exactly one signature algorithm, and every key of a call's
// list is of that algorithm: a trusted key is made only by newTrustedKey, which
// refuses any other. The list is the option's or the --trusted-keys file's, else
// the channel's default. Whatever is wrong with it is a *trustError, the caller's
// misuse: it has no shared code, and its text never repeats what the caller gave.

import (
	"crypto/ed25519"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"unicode/utf8"
)

// trustError is a trust list a call cannot use.
type trustError struct{ msg string }

func (e *trustError) Error() string { return e.msg }

// trustFault is the *trustError of text with its slots filled, in one pass, so a
// slot's name inside a value stays as it is.
func trustFault(text string, slots ...string) error {
	return &trustError{fillText(text, slots...)}
}

// fillText fills text's slots, given as "{name}", value, ...
func fillText(text string, slots ...string) string {
	return strings.NewReplacer(slots...).Replace(text)
}

// trustedKey is one public key a call trusts, whole: its algorithm belongs to it,
// so no key is ever tried under another.
type trustedKey struct {
	id        string // keyIDFor(raw)
	algorithm string
	raw       []byte
}

// verify reports whether signature is k's signature of message. A signature of
// another length than k's algorithm has does not verify. An error says that this
// build cannot check signatures of the algorithm, which is no answer about this one.
func (k trustedKey) verify(message, signature []byte) (bool, error) {
	switch k.algorithm {
	case SignatureAlgorithmEd25519:
		return len(signature) == Ed25519SignatureBytes && ed25519.Verify(k.raw, message, signature), nil
	case SignatureAlgorithmMLDSA65Ed25519SHA512:
		return verifyComposite(k.raw, message, signature)
	}
	return false, &trustError{"chtypes: a trusted key has no signature algorithm"}
}

// cannotVerify reports whether err, from anything that checked a signature, says
// that the check itself could not be made. It ends the call as it is: never as a
// signature that does not verify, a corrupt statement or a build that is not there.
func cannotVerify(err error) bool {
	if err == nil {
		return false
	}
	var unavailable *compositeUnavailableError
	var fault *trustError
	return errors.As(err, &unavailable) || errors.As(err, &fault)
}

// publicKeyBytes is the length of algorithm's raw public key, 0 for a name that
// is no signature algorithm.
func publicKeyBytes(algorithm string) int {
	switch algorithm {
	case SignatureAlgorithmEd25519:
		return Ed25519PublicKeyBytes
	case SignatureAlgorithmMLDSA65Ed25519SHA512:
		return MLDSA65Ed25519SHA512PublicKeyBytes
	}
	return 0
}

// newTrustedKey is entry n, counted from 1, of the list where names, on a channel
// that verifies want. Its checks run in this order: the algorithm's name, that it
// is the channel's, the hex, the length, a key anyone can sign for.
func newTrustedKey(where string, n int, algorithm, keyHex, want string) (trustedKey, error) {
	fault := func(text string, slots ...string) (trustedKey, error) {
		return trustedKey{}, trustFault(text, append(slots, "{where}", where, "{n}", strconv.Itoa(n))...)
	}
	size := publicKeyBytes(algorithm)
	if size == 0 {
		return fault(TextTrustUnknownAlgorithm)
	}
	if algorithm != want {
		return fault(TextTrustWrongAlgorithm, "{got}", algorithm, "{want}", want)
	}
	raw, err := hex.DecodeString(keyHex)
	if err != nil {
		return fault(TextTrustNotHex)
	}
	if len(raw) != size {
		return fault(TextTrustWrongLength, "{got}", strconv.Itoa(len(raw)), "{algorithm}", algorithm, "{want}", strconv.Itoa(size))
	}
	if smallOrderKey(raw) {
		return fault(TextTrustSmallOrder)
	}
	return trustedKey{id: keyIDFor(raw), algorithm: algorithm, raw: raw}, nil
}

// optionKeys reads the entries of the trusted-keys option, each
// [<algorithm>:]<hex>: one without a tag is of the channel's algorithm, want. An
// entry is read as it is, spaces included.
func optionKeys(entries []string, want string) ([]trustedKey, error) {
	keys := make([]trustedKey, 0, len(entries))
	for i, entry := range entries {
		algorithm, keyHex, tagged := strings.Cut(entry, ":")
		if !tagged {
			algorithm, keyHex = want, entry
		}
		k, err := newTrustedKey(TextTrustListOption, i+1, algorithm, keyHex, want)
		if err != nil {
			return nil, err
		}
		keys = append(keys, k)
	}
	return keys, nil
}

// defaultKeys is c's own trust list. The generator checks each entry, so one that
// is refused here is a damaged build.
func (c *channel) defaultKeys() ([]trustedKey, error) {
	keys := make([]trustedKey, 0, len(c.keys))
	for i, e := range c.keys {
		k, err := newTrustedKey("the default trust list", i+1, e.Algorithm, e.PublicKeyHex, c.algorithm)
		if err != nil {
			return nil, err
		}
		if k.id != e.KeyID {
			return nil, trustFault(TextTrustWrongKeyid, "{where}", "the default trust list", "{n}", strconv.Itoa(i+1))
		}
		keys = append(keys, k)
	}
	return keys, nil
}

var (
	trustFileKeyID = regexp.MustCompile(`^[0-9a-f]{16}$`)
	trustFileHex   = regexp.MustCompile(`^([0-9a-f]{2})+$`)
)

// trustFileKeys reads the file --trusted-keys names
// (spec/fetch-v1/schema/trusted-keys.schema.json): the whole file's shape first,
// then entry by entry.
func trustFileKeys(path, want string) ([]trustedKey, error) {
	fault := func(text string, slots ...string) ([]trustedKey, error) {
		return nil, trustFault(text, append(slots, "{where}", TextTrustListFile)...)
	}
	f, err := os.Open(path)
	if err != nil {
		return fault(TextTrustFileUnreadable)
	}
	defer func() { _ = f.Close() }()
	body, err := io.ReadAll(io.LimitReader(f, TrustedKeysFileMaxBytes+1))
	if err != nil {
		return fault(TextTrustFileUnreadable)
	}
	if len(body) > TrustedKeysFileMaxBytes {
		return fault(TextTrustFileTooLarge, "{limit}", strconv.Itoa(TrustedKeysFileMaxBytes))
	}
	if !utf8.Valid(body) || checkNoDuplicateKeys(body) != nil {
		return fault(TextTrustFileMalformed)
	}
	entries, ok := trustFileEntries(body)
	if !ok {
		return fault(TextTrustFileWrongShape)
	}
	if len(entries) == 0 {
		return fault(TextTrustFileNoKeys)
	}
	keys := make([]trustedKey, 0, len(entries))
	for i, e := range entries {
		k, err := newTrustedKey(TextTrustListFile, i+1, e.Algorithm, e.PublicKeyHex, want)
		if err != nil {
			return nil, err
		}
		if k.id != e.KeyID {
			return fault(TextTrustWrongKeyid, "{n}", strconv.Itoa(i+1))
		}
		keys = append(keys, k)
	}
	return keys, nil
}

// trustFileEntries is what a trusted-keys file lists, and whether the file has
// exactly the shape one has. Members are compared by their exact names, which
// encoding/json's structs do not do. An algorithm is any string here: its name is
// the entry's own check.
func trustFileEntries(body []byte) ([]TrustEntry, bool) {
	var doc map[string]json.RawMessage
	var keys []map[string]*string
	if json.Unmarshal(body, &doc) != nil || len(doc) != 2 ||
		string(doc["schema"]) != strconv.Itoa(TrustedKeysFileSchema) || // the integer as it is written: 1.0 is none
		json.Unmarshal(doc["keys"], &keys) != nil || keys == nil {
		return nil, false
	}
	entries := make([]TrustEntry, 0, len(keys))
	for _, k := range keys {
		id, algorithm, keyHex := k["keyid"], k["algorithm"], k["public_key_hex"]
		if len(k) != 3 || id == nil || algorithm == nil || keyHex == nil ||
			!trustFileKeyID.MatchString(*id) || !trustFileHex.MatchString(*keyHex) {
			return nil, false
		}
		entries = append(entries, TrustEntry{KeyID: *id, Algorithm: *algorithm, PublicKeyHex: *keyHex})
	}
	return entries, true
}

// Operation is what the fetch-layer calls of one public operation, one open or
// one command, share: the trusted-keys file, read at most once for all of them,
// and that the operation has said once that it trusts other keys than the default.
// A call whose Options name none is an operation of its own.
type Operation struct {
	trustFile *string

	read sync.Once
	keys []trustedKey
	err  error

	said sync.Once
}

// TrustFile makes the operation trust the keys the file at path lists, in place of
// the channel's default list. The file is opened by the first call that needs it,
// and never on a channel that has no trust override.
func (op *Operation) TrustFile(path string) { op.trustFile = &path }

func (op *Operation) fileKeys(want string) ([]trustedKey, error) {
	op.read.Do(func() { op.keys, op.err = trustFileKeys(*op.trustFile, want) })
	return op.keys, op.err
}

// resolveTrust reads the call's trust list into ro: the file's or the option's,
// else the channel's default. Every entry is checked here, whatever the call goes
// on to do.
func (ro *resolvedOptions) resolveTrust(o *Options) (err error) {
	ch := ro.ch
	ro.op = o.Operation
	if ro.op == nil {
		ro.op = new(Operation)
	}
	entries := o.TrustedKeys
	if len(entries) == 0 && ch.readsTrustVariable {
		for _, k := range strings.Split(os.Getenv(EnvTrustedKeysName), ",") {
			if k = strings.TrimSpace(k); k != "" {
				entries = append(entries, k)
			}
		}
	}
	switch {
	case ch.overridable && ro.op.trustFile != nil:
		ro.trustSource = TextTrustListFile
		ro.trustedKeys, err = ro.op.fileKeys(ch.algorithm)
	case ch.overridable && len(entries) > 0:
		ro.trustSource = TextTrustListOption
		ro.trustedKeys, err = optionKeys(entries, ch.algorithm)
	default:
		ro.trustedKeys, err = ch.defaultKeys()
	}
	return err
}

// requireTrust is the last step before a call judges a signature or a stored
// record: the call has a list, or allows unsigned artifacts itself; this build
// can verify the channel's algorithm; and a list that is not the default is said.
// A call makes no request before it passes, and one that answers from the cache
// passes it too.
func (ro *resolvedOptions) requireTrust() error {
	if len(ro.trustedKeys) == 0 {
		if ro.allowUnsigned {
			return nil // there is no key to verify with
		}
		return &trustError{TextTrustNoDefault}
	}
	if ro.ch.algorithm == SignatureAlgorithmMLDSA65Ed25519SHA512 {
		if err := requireComposite(); err != nil {
			return err
		}
	}
	if ro.trustSource != "" && !ro.ch.readsTrustVariable && !ro.trustsTheDefault() {
		ro.op.said.Do(func() {
			ids := make([]string, 0, len(ro.trustedKeys))
			for _, k := range ro.trustedKeys {
				ids = append(ids, k.id)
			}
			sayTrustReplaced(fillText(TextWarningTrustReplaced,
				"{n}", strconv.Itoa(len(ids)), "{source}", ro.trustSource, "{keyids}", strings.Join(ids, ", ")))
		})
	}
	return nil
}

// trustsTheDefault reports whether the call's list holds the same keys as the
// channel's default, in any order and however often.
func (ro *resolvedOptions) trustsTheDefault() bool {
	set := func(n int, key func(int) string) []string {
		out := make([]string, 0, n)
		for i := range n {
			out = append(out, key(i))
		}
		slices.Sort(out)
		return slices.Compact(out)
	}
	return slices.Equal(
		set(len(ro.trustedKeys), func(i int) string { return hex.EncodeToString(ro.trustedKeys[i].raw) }),
		set(len(ro.ch.keys), func(i int) string { return ro.ch.keys[i].PublicKeyHex }))
}

// CheckTrust is the check of the trust list every call that judges a signature
// makes first (requireTrust), for a command that asks the registry something else
// before such a call.
func CheckTrust(opts *Options) error {
	_, err := resolveOptions(opts)
	return err
}
