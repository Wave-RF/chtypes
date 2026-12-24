#!/usr/bin/env python3
"""mutants.py: plant one bug at a time in a binding's composite-signature check
and require that binding's own tests to fail.

    scripts/signature-v2/mutants.py go|python|ts|rust [...]

Each plant is applied to a copy of the binding in a temporary folder, never to
this tree. The copy's files are newer than any earlier build of them, so cargo
never runs a test binary it built from another copy. The unchanged copy runs first and must pass; then every plant must
change the source exactly where it says and make the tests fail, with a named
test in the output. A plant that survives, or one whose text is no longer in the
source, fails the run. The binding must be set up already (`uv sync`,
`pnpm install`); the Rust copy builds in $CARGO_TARGET_DIR, else in a temporary
folder. Standard library only.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = "tests/fixtures/signature-v2"
SKIP = shutil.ignore_patterns("node_modules", ".venv", "target", "dist", "__pycache__", ".pytest_cache")

SOURCE = {
    "go": "go/internal/ocifetch/composite.go",
    "python": "python/src/chtypes/_ocifetch/_composite.py",
    "ts": "ts/src/ocifetch/composite.ts",
    "rust": "rust/src/ocifetch/composite.rs",
}

# Where each binding reads a trust-list entry, for the plants that say so.
ENTRY = {
    "go": "go/internal/ocifetch/ensure.go",
    "python": "python/src/chtypes/_ocifetch/_dsse.py",
    "ts": "ts/src/env.ts",
    "rust": "rust/src/ocifetch/dsse.rs",
}
TS_ED25519 = "ts/src/ocifetch/dsse.ts"

# What a failing test looks like in each runner's output.
FAILED = {"go": "--- FAIL: TestComposite", "python": "FAILED tests/ocifetch/test_composite.py::",
          "ts": "FAIL  test/ocifetch/", "rust": "ocifetch::composite::tests::"}

# (what the plant breaks, [(text, replacement), ...]); each text occurs once in
# SOURCE, or in the file a third member names.
PLANTS = {
    "go": [
        ("the ML-DSA half is not required", [("if err != nil || !ok {\n\t\treturn false, err\n\t}\n\treturn ed25519", "_ = ok\n\tif err != nil {\n\t\treturn false, err\n\t}\n\treturn ed25519")]),
        ("the Ed25519 half is not required", [("return ed25519.Verify(edKey, framed, edSig), nil", "return ed25519.Verify(edKey, framed, edSig) || true, nil")]),
        ("the ML-DSA context is empty", [("mldsaSig, MLDSA65Ed25519SHA512Label)", 'mldsaSig, "")')]),
        ("the context argument is ignored", [("&mldsa.Options{Context: context}", "&mldsa.Options{Context: MLDSA65Ed25519SHA512Label}")]),
        ("no prefix", [("[]byte(MLDSA65Ed25519SHA512Prefix), ", "")]),
        ("no label in the message", [("[]byte(MLDSA65Ed25519SHA512Label), []byte{0}", "[]byte{0}")]),
        ("no context length", [("[]byte{0}, digest[:]", "digest[:]")]),
        ("the message is not pre-hashed", [("digest := sha512.Sum512(message)", "_ = sha512.Sum512"), ("digest[:])", "message)")]),
        ("the signature halves are swapped", [("ok, err := verifyMLDSA65(", "mldsaSig, edSig = signature[64:], signature[:64]\n\tok, err := verifyMLDSA65(")]),
        ("a longer signature is cut to length", [("|| len(signature) != MLDSA65Ed25519SHA512SignatureBytes {\n\t\treturn false, nil\n\t}", "|| len(signature) < MLDSA65Ed25519SHA512SignatureBytes {\n\t\treturn false, nil\n\t}\n\tsignature = signature[:MLDSA65Ed25519SHA512SignatureBytes]")]),
        ("a longer key is cut to length", [("if len(publicKey) != MLDSA65Ed25519SHA512PublicKeyBytes ||", "if len(publicKey) > MLDSA65Ed25519SHA512PublicKeyBytes {\n\t\tpublicKey = publicKey[:MLDSA65Ed25519SHA512PublicKeyBytes]\n\t}\n\tif len(publicKey) != MLDSA65Ed25519SHA512PublicKeyBytes ||")]),
        ("an ML-DSA key of the wrong length is not refused", [("if len(publicKey) != MLDSA65Ed25519SHA512MLDSAPublicKeyBytes {\n\t\treturn false, nil\n\t}\n", "")]),
        ("a known answer that does not verify passes", [("if !ok {\n\t\treturn &", "if !ok && false {\n\t\treturn &")]),
        ("a library's own error is dropped", [("ok, err := v.verify(publicKey, message, signature)\n\tif err != nil {\n\t\treturn err\n\t}", "ok, _ := v.verify(publicKey, message, signature)")]),
        ("a pass is not remembered", [("v.passed = true", "v.passed = false")]),
        ("a failure is remembered as a pass", [("ok, err := v.verify(publicKey, message, signature)\n", "ok, err := v.verify(publicKey, message, signature)\n\tv.passed = true\n")]),
        ("a changed copy of the known answer may verify", [("if ok {\n\t\t\treturn &", "if ok && false {\n\t\t\treturn &")]),
        ("the ML-DSA half with one bit changed is not tried", [("{oneBit, slices", "{slices")]),
        ("the S past the group's order is not tried", [("{oneBit, slices.Concat(signature[:len(signature)-len(highS)], highS)}", "{oneBit, oneBit[:len(highS)]}")]),
        ("a verification does not run the capability check", [("if err := composite.require(); err != nil {\n\t\treturn false, err\n\t}\n", "")]),
        ("a verification ignores the check's failure", [("if err := composite.require(); err != nil {\n\t\treturn false, err\n\t}", "_ = composite.require()")]),
        ("a build without ML-DSA reads as does not verify", [("return false, &compositeUnavailableError{missing: err.Error()}", "return false, nil")]),
        ("only the first 64 bytes of the message are hashed", [("sha512.Sum512(message)", "sha512.Sum512(message[:min(len(message), 64)])")]),
        ("a key of small order is not refused", [("\tif smallOrderKey(publicKey) {\n\t\treturn false, nil\n\t}\n", "")]),
        ("a trust entry of small order is taken", [("if smallOrderKey(b) {", "if smallOrderKey(b) && false {")], ENTRY["go"]),
    ],
    "python": [
        ("the ML-DSA half is not required", [(") and _ed25519.verify(", ") | True and _ed25519.verify(")]),
        ("the Ed25519 half is not required", [(") and _ed25519.verify(public_key[key_split:], framed, signature[signature_split:])", ")")]),
        ("the ML-DSA context is empty", [("signature[:signature_split], label", 'signature[:signature_split], b""')]),
        ("the context argument is ignored", [("key.verify(signature, message, context)", "key.verify(signature, message, C.MLDSA65_ED25519_SHA512_LABEL.encode())")]),
        ("no prefix", [('C.MLDSA65_ED25519_SHA512_PREFIX.encode("ascii")\n        + ', "")]),
        ("no label in the message", [('        + C.MLDSA65_ED25519_SHA512_LABEL.encode("ascii")\n', "")]),
        ("no context length", [('        + b"\\x00"\n', "")]),
        ("the message is not pre-hashed", [("hashlib.sha512(message).digest()", "message")]),
        ("the signature halves are swapped", [("signature[:signature_split], label", "signature[64:], label"), ("signature[signature_split:]", "signature[:64]")]),
        ("a longer signature is cut to length", [("if len(signature) != C.MLDSA65_ED25519_SHA512_SIGNATURE_BYTES:", "signature = signature[: C.MLDSA65_ED25519_SHA512_SIGNATURE_BYTES]\n    if len(signature) != C.MLDSA65_ED25519_SHA512_SIGNATURE_BYTES:")]),
        ("a longer key is cut to length", [("if len(public_key) != C.MLDSA65_ED25519_SHA512_PUBLIC_KEY_BYTES or", "public_key = public_key[: C.MLDSA65_ED25519_SHA512_PUBLIC_KEY_BYTES]\n    if len(public_key) != C.MLDSA65_ED25519_SHA512_PUBLIC_KEY_BYTES or")]),
        ("an ML-DSA key of the wrong length is not refused", [("    if len(public_key) != C.MLDSA65_ED25519_SHA512_MLDSA_PUBLIC_KEY_BYTES:\n        return False\n", "")]),
        ("a known answer that does not verify passes", [('raise CompositeUnavailableError("its known answer does not verify")', "pass")]),
        ("a library without ML-DSA-65 reads as does not verify", [("raise CompositeUnavailableError(f\"the installed cryptography has no ML-DSA-65 ({e})\") from e", "return False")]),
        ("a missing library is not a configuration error", [("except ImportError as e:", "except ZeroDivisionError as e:")]),
        ("a pass is not remembered", [("        _checked = True", "        pass")]),
        ("a failure is remembered as a pass", [("        if not _verify_parts(", "        _checked = True\n        if not _verify_parts(")]),
        ("a changed copy of the known answer may verify", [('raise CompositeUnavailableError("a changed copy of its known answer verifies")', "pass")]),
        ("the ML-DSA half with one bit changed is not tried", [("in (one_bit, signature[: -len(high_s)] + high_s)", "in (signature[: -len(high_s)] + high_s,)")]),
        ("the S past the group's order is not tried", [("in (one_bit, signature[: -len(high_s)] + high_s)", "in (one_bit,)")]),
        ("a verification does not run the capability check", [("    require_composite()\n    return", "    return")]),
        ("a verification ignores the check's failure", [("    require_composite()\n    return", "    try:\n        require_composite()\n    except ValueError:\n        pass\n    return")]),
        ("only the first 64 bytes of the message are hashed", [("hashlib.sha512(message)", "hashlib.sha512(message[:64])")]),
        ("a key of small order is not refused", [(" or small_order_key(public_key):", ":")]),
        ("a trust entry of small order is taken", [("if small_order_key(b):", "if False:")], ENTRY["python"]),
        ("cryptography is imported with the module", [("from chtypes import _ed25519\n", "import cryptography.hazmat.primitives.asymmetric.mldsa  # noqa: F401\n\nfrom chtypes import _ed25519\n")]),
    ],
    "ts": [
        ("the ML-DSA half is not required", [("return verifyMlDsa65(mldsaKey, framed, mldsaSignature, label) && ", "verifyMlDsa65(mldsaKey, framed, mldsaSignature, label);\n  return ")]),
        ("the Ed25519 half is not required", [(" && verifyEd25519(edKey.toString('hex'), framed, edSignature)", "")]),
        ("the ML-DSA context is empty", [("mldsaSignature, label)", "mldsaSignature, Buffer.alloc(0))")]),
        ("the context argument is ignored", [("publicKey, { context })", "publicKey, { context: Buffer.from(MLDSA65_ED25519_SHA512_LABEL) })")]),
        ("no prefix", [("    Buffer.from(MLDSA65_ED25519_SHA512_PREFIX, 'ascii'),\n", "")]),
        ("no label in the message", [("    Buffer.from(MLDSA65_ED25519_SHA512_LABEL, 'ascii'),\n", "")]),
        ("no context length", [("    Buffer.from([0]),\n", "")]),
        ("the message is not pre-hashed", [("createHash('sha512').update(message).digest()", "message")]),
        ("the signature halves are swapped", [("signature.subarray(0, MLDSA65_ED25519_SHA512_MLDSA_SIGNATURE_BYTES)", "signature.subarray(64)"), ("signature.subarray(MLDSA65_ED25519_SHA512_MLDSA_SIGNATURE_BYTES)", "signature.subarray(0, 64)")]),
        ("a longer signature is cut to length", [("  if (signature.length !== ", "  signature = signature.subarray(0, MLDSA65_ED25519_SHA512_SIGNATURE_BYTES);\n  if (signature.length !== ")]),
        ("a longer key is cut to length", [("  if (publicKey.length !== MLDSA65_ED25519_SHA512_PUBLIC_KEY_BYTES ||", "  publicKey = publicKey.subarray(0, MLDSA65_ED25519_SHA512_PUBLIC_KEY_BYTES);\n  if (publicKey.length !== MLDSA65_ED25519_SHA512_PUBLIC_KEY_BYTES ||")]),
        ("an ML-DSA key of the wrong length is not refused", [("  if (publicKey.length !== MLDSA65_ED25519_SHA512_MLDSA_PUBLIC_KEY_BYTES) return false;\n", "")]),
        ("a known answer that does not verify passes", [("if (!ok) throw", "if (false) throw")]),
        ("a library's own error reads as something else", [("throw new CompositeUnavailableError(`its known answer cannot be checked (${String(err)})`, { cause: err });", "ok = true;")]),
        ("a pass is not remembered", [("this.passed = true;", "")]),
        ("a failure is remembered as a pass", [("    let ok: boolean;\n", "    let ok: boolean;\n    this.passed = true;\n")]),
        ("a changed copy of the known answer may verify", [("if (changedOk) throw", "if (false) throw")]),
        ("the ML-DSA half with one bit changed is not tried", [("[oneBit, Buffer", "[Buffer")]),
        ("the S past the group's order is not tried", [("[oneBit, Buffer.concat([signature.subarray(0, -highS.length), highS])]", "[oneBit]")]),
        ("a verification does not run the capability check", [("  requireComposite();\n", "")]),
        ("a verification ignores the check's failure", [("  requireComposite();\n", "  try {\n    requireComposite();\n  } catch {}\n")]),
        ("only the first 64 bytes of the message are hashed", [(".update(message)", ".update(message.subarray(0, 64))")]),
        ("a key of small order is not refused", [(" || isSmallOrderKey(publicKey)) return false;", ") return false;")]),
        ("a trust entry of small order is taken", [("if (isSmallOrderKey(", "if (false && isSmallOrderKey(")], ENTRY["ts"]),
        ("an Ed25519 key of the wrong length verifies", [("if (keyBytes.length !== 32) return false;", "if (keyBytes.length !== 32) return true;")], TS_ED25519),
        ("an Ed25519 key the library refuses verifies", [("      format: 'jwk',\n    });\n  } catch {\n    return false;", "      format: 'jwk',\n    });\n  } catch {\n    return true;")], TS_ED25519),
        ("an Ed25519 verification that throws verifies", [("keyObject, signature);\n  } catch {\n    return false;", "keyObject, signature);\n  } catch {\n    return true;")], TS_ED25519),
    ],
    "rust": [
        ("the ML-DSA half is not required", [("verify_mldsa65(mldsa_key, &framed, mldsa_signature, label)\n        && ", "let _ = verify_mldsa65(mldsa_key, &framed, mldsa_signature, label);\n    ")]),
        ("the Ed25519 half is not required", [("\n        && verify_ed25519(ed_key, &framed, ed_signature)", " || verify_ed25519(ed_key, &framed, ed_signature) && false")]),
        ("the ML-DSA context is empty", [("mldsa_signature, label)", 'mldsa_signature, &label[..0])')]),
        ("the context argument is ignored", [("verify_with_context(message, context, &signature)", "verify_with_context(message, &[context, c::MLDSA65_ED25519_SHA512_LABEL.as_bytes()].concat()[context.len()..], &signature)")]),
        ("no prefix", [("        c::MLDSA65_ED25519_SHA512_PREFIX.as_bytes(),\n", "")]),
        ("no label in the message", [("        c::MLDSA65_ED25519_SHA512_LABEL.as_bytes(),\n", "")]),
        ("no context length", [("        &[0],\n", "")]),
        ("the message is not pre-hashed", [("Sha512::digest(message).as_slice()", "[message, &Sha512::digest(message)[..0]].concat().as_slice()")]),
        ("the signature halves are swapped", [("    let framed = composite_message(message);", "    let _ = (mldsa_signature, ed_signature);\n    let (ed_signature, mldsa_signature) = signature.split_at(64);\n    let framed = composite_message(message);")]),
        ("a longer signature is cut to length", [("    if public_key.len() != ", "    let signature = &signature[..signature.len().min(c::MLDSA65_ED25519_SHA512_SIGNATURE_BYTES)];\n    if public_key.len() != ")]),
        ("a longer key is cut to length", [("    if public_key.len() != ", "    let public_key = &public_key[..public_key.len().min(c::MLDSA65_ED25519_SHA512_PUBLIC_KEY_BYTES)];\n    if public_key.len() != ")]),
        ("a known answer that does not verify passes", [("if !(self.parts)(", "if false & !(self.parts)(")]),
        ("a pass is not remembered", [("self.passed.store(true, Ordering::Release);", "")]),
        ("a failure is remembered as a pass", [("            return Err(unavailable(\"its known", "            self.passed.store(true, Ordering::Release);\n            return Err(unavailable(\"its known")]),
        ("a changed copy of the known answer may verify", [("if (self.parts)(", "if false & (self.parts)(")]),
        ("the ML-DSA half with one bit changed is not tried", [("in [one_bit, high_s]", "in [high_s]")]),
        ("the S past the group's order is not tried", [("in [one_bit, high_s]", "in [one_bit]")]),
        ("a verification does not run the capability check", [("        self.require()?;\n", "")]),
        ("a verification ignores the check's failure", [("        self.require()?;\n", "        let _ = self.require();\n")]),
        ("only the first 64 bytes of the message are hashed", [("Sha512::digest(message)", "Sha512::digest(&message[..message.len().min(64)])")]),
        ("an Ed25519 half that is no point verifies", [("VerifyingKey::try_from(public_key) else {\n        return false;", "VerifyingKey::try_from(public_key) else {\n        return true;")]),
        ("a key of small order is not refused", [("        || small_order_key(public_key)\n", "")]),
        ("a trust entry of small order is taken", [("if small_order_key(&out) {", "if small_order_key(&out) && false {")], ENTRY["rust"]),
    ],
}


def commands(lang, tree, scratch):
    """Each command of the binding's tests, with its environment. All must pass."""
    env = {**os.environ, "CHTYPES_REQUIRE_FIXTURES": "1"}
    if lang == "go":
        argv = ["go", "test", "-tags", "chtypes_testseams", "-count=1", "-run", "^TestComposite", "./internal/ocifetch/"]
        # The second selects a FIPS 140-3 module without ML-DSA.
        return [(argv, env), (argv, {**env, "GOFIPS140": "v1.0.0"})]
    if lang == "python":
        env["PYTHONPATH"] = str(tree / "python" / "src")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        python = ROOT / "python" / ".venv" / "bin" / "python"
        return [([str(python), "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/ocifetch/test_composite.py"], env)]
    if lang == "ts":
        tests = [f"test/ocifetch/{name}.test.ts" for name in ("composite", "composite-unavailable", "ed25519-refusals")]
        return [(["node", "node_modules/vitest/vitest.mjs", "run", *tests], {**env, "NO_COLOR": "1"})]
    env.setdefault("CARGO_TARGET_DIR", str(scratch / "target"))
    return [(["cargo", "test", "--locked", "--lib", "ocifetch::composite::"], env)]


def run(lang, tree, scratch):
    code, output = 0, ""
    for argv, env in commands(lang, tree, scratch):
        p = subprocess.run(argv, cwd=tree / lang, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False)
        code, output = code or p.returncode, output + p.stdout
    return code, output


def failing_tests(lang, output):
    """The lines naming a test that failed (a build error names none)."""
    lines = [line.strip() for line in output.splitlines() if FAILED[lang] in line]
    if lang == "rust":
        lines = [line for line in lines if line.endswith("FAILED")]
    return lines


def check(lang, scratch):
    tree = scratch / lang
    shutil.copytree(ROOT / lang, tree / lang, ignore=SKIP, symlinks=True, copy_function=shutil.copy)
    shutil.copytree(ROOT / FIXTURES, tree / FIXTURES)
    if lang == "ts":
        (tree / "ts" / "node_modules").symlink_to(ROOT / "ts" / "node_modules")
    code, output = run(lang, tree, scratch)
    if code != 0:
        print(f"{lang}: the unchanged copy does not pass, so no plant proves anything:\n{output}")
        return False
    caught = 0
    for name, edits, *where in PLANTS[lang]:
        source = tree / (where[0] if where else SOURCE[lang])
        original = text = source.read_text(encoding="utf-8")
        for old, new in edits:
            if text.count(old) != 1:
                print(f"NOT PLANTED {lang}: {name}: {old!r} occurs {text.count(old)} times")
                break
            text = text.replace(old, new)
        else:
            source.write_text(text, encoding="utf-8")
            code, output = run(lang, tree, scratch)
            source.write_text(original, encoding="utf-8")
            tests = failing_tests(lang, output)
            if code != 0 and tests:
                caught += 1
                print(f"caught      {lang}: {name}: {tests[0][:110]}")
            else:
                print(f"{'SURVIVED   ' if code == 0 else 'NO TEST RAN'} {lang}: {name}" + ("" if code == 0 else f"\n{output[-1500:]}"))
    print(f"{lang}: {caught} of {len(PLANTS[lang])} plants caught")
    return caught == len(PLANTS[lang])


def main(argv):
    if not argv or any(a not in SOURCE for a in argv):
        print("usage: mutants.py go|python|ts|rust [...]", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="composite-mutants-") as scratch:
        results = [check(lang, Path(scratch)) for lang in argv]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
