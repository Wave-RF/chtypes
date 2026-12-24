# What the library writes and honors

The ABI v2 description names only what the library writes or honors. `scripts/abi-v2/check-emitted.py` compares the whole of [`abi.json`](../abi.json) with the list here: every member of every document, every value of every vocabulary, every option with its values, every status a function may return, and every decline id. These files are outside `abi.json`, so the fingerprint never moves with them.

- `emitted.json` is the list, read from the library at the commit it names in `library_commit`. Each item maps to its proof: `run <id>`, a case of the library's own tests, or `source <id>`, a place in its source. `written` holds what documents carry; `honored` holds the options and values the library accepts and acts on. An option value it declines is not honored, whether or not the library reads it. `presence` is what the library did in each case of `presence.json`. The file arrives with the first list read from the library; the comparison runs from then on.
- `exceptions.json` holds what is described and not in the list, each with a `state` (`planned`, `undecided`, `input-only` or `removing`), an owner, a public issue, `why` it is open and, but for `input-only`, `until` what. `removing` is the other way round: the description has dropped it and the library still writes it. An exception that is no longer needed fails the check. Once the description is locked, only `input-only` is left.
- `presence.json` holds the members a document carries only sometimes: the member, the case, and `present`, `absent` or the one number it must be.

`check-emitted.py --print-items` prints every item the description names, in the spelling both files use.
