# Signature test vectors: sources

Public test vectors, vendored so tests can read them offline. Regenerate the
reduced file with `scripts/signature-v2/vendor-vectors.py`; check the folder
with `scripts/signature-v2/check-vectors.py`. This file is rendered from the
pins in `vendor-vectors.py`: write it with `check-vectors.py --write-sources`.

## wycheproof-mldsa-65-verify.json

- Source: `C2SP/wycheproof`, `testvectors_v1/mldsa_65_verify_test.json`
- Commit: `20b256949ea8f21a11375619b1825027ca0668bd` (2026-10-12)
- Upstream file: 1664284 bytes, sha256 `1ca235f61928421a173a171780beb00264ae9155dc33c52a11e1766cc7979034`
- License: Apache License 2.0 (the repository's `LICENSE`, sha256 `58d1e17ffe5109a7ae296caafcadfdbe6a7d176f0bc4ab01e12a689b0499d8bd`)
- Reduction: none; byte-identical to the upstream file
- Vendored file: 1664284 bytes, sha256 `1ca235f61928421a173a171780beb00264ae9155dc33c52a11e1766cc7979034`
- Contents: ML-DSA-65 verification, 210 tests (79 valid, 131 invalid)

## rfc10073-mldsa65-ed25519.json

- Source: `lamps-wg/draft-composite-sigs`, `src/testvectors.json`
- Commit: `f0627ab34acfe1aee0abce4bee91ed2b577eab76` (2026-01-07)
- Upstream file: 491883 bytes, sha256 `a60f697f9fd94c3cd5e4501a40c4396d9a9ffc7cf0f8a1ddd87dedbb46a7abf0`
- Source of record: RFC 10073, `https://www.rfc-editor.org/rfc/rfc10073.txt` (661708 bytes, sha256 `f3c1a1e2499eec60c54a6334281b3341307214c41938230a65dbb711dafb43c0`). With all whitespace removed from the text, the public key, the signature without context, the signature with context, `m` and `ctx` each occur once, whole.
- License: the repository's `license.txt` (sha256 `df6e10567fa902dfe43d23fcfbb3ff2d1e9a01c2aca8f8cdc26b4f2773e92c2c`): IETF Trust Legal Provisions Relating to IETF Documents (BCP 78); code components extracted from the document carry the Simplified BSD License text as described in Section 4.e of the Trust Legal Provisions
- Reduction: the top-level `m` and `ctx`, and from the test whose `tcId` is `id-MLDSA65-Ed25519-SHA512` only `tcId`, `pk`, `s` and `sWithContext`, values unchanged. `sk`, `sk_pkcs8` and `x5c` are dropped.
- Vendored file: 11960 bytes, sha256 `4e28735237f7e057c2fe1508918b543d6812e0c8358a12918566d7f3b3acee65`
