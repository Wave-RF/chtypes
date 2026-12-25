package main

// unsignedcases.go: who may allow an unsigned build, and where. The option and
// the flag do, for a fetch and a resolve; the environment variable does
// nothing but be warned about, once per process; nothing does for a build a
// lock pins; and under generation 2 a verified revocation refuses an unsigned
// build as it refuses a signed one (docs/guides/fetch-v1.md §4, §6,
// "Build-level revocation"). The builds, locks and entries are the
// "installed-signer" tree's (signercases.go).

// offersNoWayRound is what a refusal no option changes must not say. A message
// may name its request's URL, and with it the case, so the flag and the option
// are given as they are written, not as the words in a case's id.
func offersNoWayRound() []string {
	return []string{"--allow-unsigned", "allow-unsigned option", C.Env.AllowUnsigned}
}

// pinnedRefusal is the answer to a pin whose bundle does not verify: refused
// before the layer is requested, in words that offer no way round it.
func pinnedRefusal(c *Case, art PlatformArtifact) {
	c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", C.Texts.PinnedBundleNotVerified)
	c.Expect.MessageExcludes = offersNoWayRound()
	c.noLayer(art)
}

// variable: calls with the allow-unsigned variable set in their environment.
func (s *signerCases) variable() {
	const signed, unsigned = "26.18.3.1", "26.18.1.1"
	add := func(id, cache, spelling, value string, allow bool, edit func(c *Case)) {
		c := s.newCase(id, cache, spelling, allow)
		c.Env[C.Env.AllowUnsigned] = value
		if value != "" {
			c.Expect.Notices = []string{variableNotRead()}
		}
		edit(&c)
		s.add(c)
	}
	servedSigned := func(c *Case) { c.serves(s.signed, signedBy(testKey)) }

	// The variable alone allows nothing. The refusal says what would.
	refusedWithHint := func(c *Case) {
		c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", "("+C.Texts.HintAllowUnsigned+")")
		c.Expect.MessageExcludes = []string{C.Env.AllowUnsigned}
		c.noLayer(s.unsigned)
	}
	add("variable-1-unsigned", "", unsigned, "1", false, refusedWithHint)
	add("resolve-build-variable-1-unsigned", "", unsigned, "1", false, refusedWithHint)
	add("resolve-installed-variable-1-entry-no-signer", "no-signer", unsigned, "1", false, func(c *Case) {
		c.offline()
		c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", notUsedMessage(C.Texts.EntryNoSigner, unsigned))
		c.intact(s.unsigned)
	})

	// Any value that is not empty is named, whatever it is, untrimmed; an empty
	// one is no value. A signed build is served either way.
	add("variable-0-signed", "", signed, "0", false, servedSigned)
	add("variable-true-signed", "", signed, "true", false, servedSigned)
	add("variable-space-signed", "", signed, " ", false, servedSigned)
	add("variable-empty-signed", "", signed, "", false, servedSigned)

	// The option works beside the variable: each has its own line.
	add("variable-1-unsigned-allow-unsigned", "", unsigned, "1", true, func(c *Case) {
		c.serves(s.unsigned, noSigner(), statusUnread(s.unsigned, C.Texts.WarningUnsigned)...)
	})

	// Two calls in one process: one line.
	add("variable-1-signed-two-calls", "", signed, "1", false, func(c *Case) {
		c.Request.Calls = intp(2)
		servedSigned(c)
	})
}

// pinnedNeverUnsigned: a lock's pin whose bundle does not verify is refused in
// a call that allows an unsigned build exactly as in one that does not, with
// nothing installed, beside an entry of the same build, and offline; the
// controls are the same calls on a pin whose bundle verifies.
func (s *signerCases) pinnedNeverUnsigned() {
	const spelling = "26.18.2.1"
	other := s.otherSigned // the lock signer-other-signer pins it, with its own bundle
	installedEntry(s.layout("pinned-no-signer"), other, s.library(other, "other-signer"), canonicalJSON(noSignerRecord(other, nil)))
	frozen := func(id, cache, spelling, lock string, allow bool) Case {
		c := s.newCase(allowID(id, allow), cache, spelling, allow)
		c.Request.Frozen = true
		c.Setup.Lock = strp(lock)
		return c
	}
	const pin = "signer-other-signer"
	for _, allow := range []bool{false, true} {
		c := frozen("frozen-other-signer", "", spelling, pin, allow)
		pinnedRefusal(&c, other)
		s.add(c)
		for _, e := range []struct{ cache, entry string }{
			{"pinned-no-signer", C.Texts.EntryNoSigner},
			{"other-signer", C.Texts.EntryUnknownSigner},
		} {
			c = frozen("frozen-entry-"+e.cache, e.cache, spelling, pin, allow)
			pinnedRefusal(&c, other)
			c.intact(other)
			s.add(c)

			// Offline there is no bundle to read: the refusal is about the entry.
			id := "frozen-offline-entry-" + e.cache
			if id == "frozen-offline-entry-other-signer" && !allow {
				continue // untrustedEntries has it
			}
			c = frozen(id, e.cache, spelling, pin, allow)
			c.offline()
			c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", notUsedMessage(e.entry, spelling))
			c.Expect.MessageExcludes = offersNoWayRound()
			c.intact(other)
			s.add(c)
		}
	}

	// The variable changes no more than the option does.
	c := frozen("frozen-variable-1-other-signer", "", spelling, pin, false)
	c.Env[C.Env.AllowUnsigned] = "1"
	c.Expect.Notices = []string{variableNotRead()}
	pinnedRefusal(&c, other)
	s.add(c)

	// The controls: the pinned bundle verifies, and nothing is said.
	for _, e := range []struct {
		id, cache       string
		offline, intact bool
	}{
		{"frozen-signed", "", false, false},
		{"frozen-entry-signed", "signed", false, true},
		{"frozen-offline-entry-signed", "signed", true, true},
		// The entry holds other bytes, and no signature: it is replaced.
		{"frozen-entry-no-signer-signature-verifies", "no-signer-other-bytes", false, false},
	} {
		c := frozen(e.id, e.cache, "26.18.3.1", "signer-signed", true)
		if e.offline {
			c.offline()
		}
		c.serves(s.signed, signedBy(testKey))
		if e.intact {
			c.intact(s.signed)
		}
		s.add(c)
	}
	// Offline, that entry cannot be replaced, and is not used.
	c = frozen("frozen-offline-entry-no-signer", "no-signer-other-bytes", "26.18.3.1", "signer-signed", true)
	c.offline()
	c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", notUsedMessage(C.Texts.EntryNoSigner, "26.18.3.1"))
	c.intact(s.signed)
	s.add(c)
}

// unsignedRevocations: a revocation the test key signed, of a build that key
// did not sign ("Build-level revocation"). It is matched by the two digests it
// signs, the build's manifest and its layer: nothing else about an unsigned
// build is signed. The other key signed each build, so that its listing is one
// that names a signature and can show a revocation.
func (s *signerCases) unsignedRevocations() {
	mk := func(n int, opts ArtifactOptions) (PlatformArtifact, string) {
		version := "26.18.9." + string(rune('0'+n))
		art := s.build(s.tree, version, "revoked", otherKey, opts)
		s.tag(version, art)
		return art, version
	}
	entry := func(name string, art PlatformArtifact, record recordDoc, revocation string) {
		l := s.layout(name)
		installedEntry(l, art, s.library(art, "revoked"), canonicalJSON(record))
		if revocation != "" {
			l.AddFile(unpackedPath(art, C.Cache.RevocationRecord), mustGetBlob(s.tree, revocation))
		}
	}
	add := func(id, cache, spelling string, allow bool, edit func(c *Case)) {
		c := s.newCase(allowID(id, allow), cache, spelling, allow)
		edit(&c)
		s.add(c)
	}

	// Cold: refused as revoked before the layer, whether or not the call allows an
	// unsigned build. The revocation is looked for before the signature's answer
	// is given, because a trusted key signed it.
	art, version := mk(1, signedOnly)
	adv := advisoryN(21, "over-accept", "20261019.000021")
	_, bundle := attachRevocation(s.tree, art, adv, revocationVariant{})
	revoked := func(art PlatformArtifact, adv fixtureAdvisory) func(c *Case) {
		return func(c *Case) {
			c.refuses("CHTYPES_ARTIFACT_REVOKED", revokedMessage(art, adv))
			c.noLayer(art)
		}
	}
	add("install-revoked-other-signer", "", version, false, revoked(art, adv))
	add("install-revoked-other-signer", "", version, true, revoked(art, adv))
	add("install-revoked-other-signer-allow-revoked", "", version, true, func(c *Case) {
		c.Request.AllowRevoked = true
		c.serves(art, noSigner(), C.Texts.WarningUnsigned, "chtypes: "+allowingWarning+revokedMessage(art, adv))
	})

	// Warm: the entry of the same build, from its listing, by an open, and from
	// the stored record with no request.
	stored := []StoredRevocation{{Manifest: art.ManifestDesc.Digest, Bundle: bundle}}
	entry("revoked-other-signer", art, signedRecord(s.tree, art, otherKey), "")
	entry("revoked-other-signer-stored", art, signedRecord(s.tree, art, otherKey), bundle)
	warm := func(art PlatformArtifact, adv fixtureAdvisory, stored []StoredRevocation) func(c *Case) {
		return func(c *Case) {
			revoked(art, adv)(c)
			c.Expect.StoredRevocations = stored
		}
	}
	add("entry-revoked-other-signer-online", "revoked-other-signer", version, true, warm(art, adv, stored))
	add("open-entry-revoked-other-signer", "revoked-other-signer", version, true, func(c *Case) {
		c.Request.Opens = intp(1)
		warm(art, adv, stored)(c)
		if c.Request.AllowUnsigned { // the lookup's, before the check refuses the build
			c.Expect.Warnings, c.Expect.WarningsMax = []string{C.Texts.WarningUnsigned}, intp(1)
		}
	})
	add("entry-revoked-other-signer-stored-offline", "revoked-other-signer-stored", version, true, func(c *Case) {
		c.offline()
		warm(art, adv, stored)(c)
	})

	// The config blob, which nobody trusted signed, names another build id than
	// the revocation does. The digests agree, so the build is revoked, cold and
	// warm, and the message names the signed one.
	const claimed = "20991231.235959"
	differs, version := mk(2, ArtifactOptions{SkipSigning: true, ConfigEdit: func(d map[string]any) { d["build"] = claimed }})
	attachSignatureReferrer(s.tree, differs.ManifestDesc, signBundle(otherKey.KeyID, otherKey.Private,
		buildStatement(libraryNameFor(differs.PlatformKey)+"-"+differs.PlatformKey+".tar.zst",
			digestHexPart(differs.LayerDesc.Digest), C.PredicateTypes.Artifact, differs.Predicate)))
	advDiffers := advisoryN(22, "crash", "20261019.000022")
	_, bundle = attachRevocation(s.tree, differs, advDiffers, revocationVariant{})
	record := noSignerRecord(differs, nil)
	record.Build, record.Predicate.Build = claimed, claimed
	entry("revoked-config-build-differs", differs, record, "")
	add("install-revoked-config-build-differs", "", version, true, revoked(differs, advDiffers))
	add("entry-revoked-config-build-differs-online", "revoked-config-build-differs", version, true,
		warm(differs, advDiffers, []StoredRevocation{{Manifest: differs.ManifestDesc.Digest, Bundle: bundle}}))

	// The controls: a revocation that is not one of this build is ignored with
	// a warning, and the build is served unsigned.
	for n, v := range []struct {
		id      string
		variant revocationVariant
	}{
		{"other-manifest", revocationVariant{mutate: func(p map[string]any) { p["manifest"] = art.ManifestDesc.Digest }}},
		{"other-layer", revocationVariant{subjectHex: digestHexPart(art.LayerDesc.Digest)}},
		{"other-key", revocationVariant{key: &otherKey}},
	} {
		art, version := mk(3+n, signedOnly)
		referrer, _ := attachRevocation(s.tree, art, advisoryN(23+n, "other", ""), v.variant)
		add("install-other-signer-revocation-"+v.id, "", version, true, func(c *Case) {
			c.serves(art, noSigner(), C.Texts.WarningUnsigned, ignoredWarning(referrer, art.ManifestDesc.Digest))
		})
	}

	// A listing that names no signature shows no status: refused where the call
	// requires one (served with a warning, it is variable-1-unsigned-allow-unsigned).
	add("install-no-signer-check-required", "", "26.18.1.1", true, func(c *Case) {
		c.Request.RequireRevocationCheck = true
		c.refuses("CHTYPES_SOURCE_UNREACHABLE", notCheckedWarning(s.unsigned.ManifestDesc.Digest))
		c.noLayer(s.unsigned)
	})
}
