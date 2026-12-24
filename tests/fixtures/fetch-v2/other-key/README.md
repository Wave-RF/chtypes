# The v1 fixture "other" key

**Test-only. Never trusted by default.**

A second ed25519 key pair, generated the same way as `../test-key/`
(`openssl genpkey -algorithm ed25519`), used only to sign the
untrusted-signer fixtures: a bundle whose DSSE signature verifies
correctly, but under a key the call does not trust. This is what the
`untrusted-key` case and the `*other-signer*` cases (see
`docs/guides/fetch-v1.md` §10 and `scripts/fetch-v1/genfixtures/`) exercise —
a valid signature is not the same claim as a signature from someone trusted.

Whether a signer is trusted is the call's question, never the key's. Two cases
ask it the other way round: `entry-other-signer-offline-trusted` and
`resolve-installed-entry-other-signer-trusted` run with this key alone as the
trust list (`request.trust` `release`, and `CHTYPES_TRUSTED_KEYS` set to
`public.hex`), and the build it signed is served.

- `private.pem`: the ed25519 private key, PKCS#8 PEM. Used only by the fixture
  generator, at generation time.
- `public.hex`: the raw 32-byte public key, lowercase hex, one line. Recorded
  for the generator's own provenance, and as the trust list of those two cases.

No constants file lists this key, and `request.trust: "test"` never includes
it. If any case but those two is ever changed to trust it, that case has
stopped testing what its name says.
