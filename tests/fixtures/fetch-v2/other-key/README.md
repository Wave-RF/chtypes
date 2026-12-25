# The generation-2 fixture other key

**Test-only. Never trusted by default.**

A composite MLDSA65-Ed25519-SHA512 key pair (RFC 10073), key id `3ccbc0cf687ac262`. It signs the bundles of a signer the call does not trust; the two `*-other-signer-*trusted` cases trust it, alone.

- `public.hex`: the raw public key, the ML-DSA-65 half and then the Ed25519 half, lowercase hex, one line.
- There is no private key file, because the key is no secret. Each half's 32-byte seed is the sha256 of a sentence:
  `chtypes fetch conformance corpus, generation 2, never a trusted key: other key, ML-DSA-65`, and the same ending in `Ed25519`.

Some signed statements end in one or more spaces. They are no case of their own: where a signature's base64 text
holds what `scripts/lint-public.sh` refuses, the generator signs the statement again with a space more.

`scripts/fetch-v1/genfixtures/` derives the key and writes this directory. The v1 corpus has Ed25519 keys of its own.
