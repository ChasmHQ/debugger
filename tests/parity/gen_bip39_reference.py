"""Record multi-language BIP-39 derivation for the Rust parity test.

Run with the debugger virtualenv:
    .venv/Scripts/python.exe tests/parity/gen_bip39_reference.py

For every wordlist eth-account ships: a deterministic mnemonic built from fixed entropy,
`deriveKey` at two indices (the cheat path, through `apply_cheat`), prefix expansion, and
the language-detection refusals (unknown word, mixed phrase, ambiguous word, bad
checksum, NFC-typed accents). Writes reference/bip39.json.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from eth_account.hdaccount.mnemonic import Mnemonic  # noqa: E402
from eth_account.types import Language  # noqa: E402
from eth_utils import function_signature_to_4byte_selector  # noqa: E402
from eth_abi import encode as abi_encode  # noqa: E402

from chasm_debugger.cheatcodes import CheatError, CheatState, apply_cheat  # noqa: E402

REFERENCE = Path(__file__).resolve().parent / "reference" / "bip39.json"
CALLER = bytes.fromhex("2000000000000000000000000000000000000002")


class EmptyState:
    """The cheat host the generator needs: derivation touches no chain state."""

    def get_balance(self, address):
        return 0

    def set_balance(self, address, value):
        pass

    def get_code(self, address):
        return b""

    def set_code(self, address, code):
        pass

    def get_storage(self, address, slot):
        return 0

    def set_storage(self, address, slot, value):
        pass

    def get_nonce(self, address):
        return 0

    def set_nonce(self, address, value):
        pass

    def get_block_number(self):
        return 0

    def set_block_number(self, value):
        pass

    def get_timestamp(self):
        return 0

    def set_timestamp(self, value):
        pass

    def get_chain_id(self):
        return 1

    def get_base_fee(self):
        return 0

    def set_base_fee(self, value):
        pass

    def get_block_gas_limit(self):
        return 30_000_000

    def get_origin(self):
        return CALLER

    def mark_storage_warm(self, address, slot):
        pass

    def get_transient_storage(self, address, slot):
        return 0

    def set_transient_storage(self, address, slot, value):
        pass


def call(cheats, selector: bytes, body: bytes) -> dict:
    output = None
    error = None
    try:
        output = apply_cheat(cheats, EmptyState(), selector + body, CALLER)
    except Exception as exc:  # the class is part of the record
        error = f"{type(exc).__name__}: {exc}"
    return {"calldata": (selector + body).hex(), "output": None if output is None else output.hex(), "error": error}


def main() -> None:
    derive = function_signature_to_4byte_selector("deriveKey(string,uint32)")
    cheats = CheatState()
    languages = []
    for language in Mnemonic.list_languages():
        entropy = bytes([0x11]) * 16 if language != "japanese" else bytes([0x22]) * 16
        mnemonic = Mnemonic(Language(language)).to_mnemonic(entropy)
        cases = []
        for index in (0, 1):
            cases.append(call(cheats, derive, abi_encode(["string", "uint32"], [mnemonic, index])))
        cases.append(call(cheats, derive, abi_encode(["string", "uint32"], ["  " + mnemonic.replace(" ", "   ", 1) + " ", 0])))
        languages.append({"language": language, "wordlist_size": len(Mnemonic(Language(language)).wordlist), "mnemonic": mnemonic, "cases": cases})

    # Prefix expansion: the first four letters of four words of the English phrase.
    english = Mnemonic().wordlist
    entropy = bytes([0x33]) * 16
    mnemonic = Mnemonic().to_mnemonic(entropy)
    words = mnemonic.split(" ")
    prefixes = " ".join(word[:4] for word in words)
    expansion = [call(cheats, derive, abi_encode(["string", "uint32"], [prefixes, 0]))]

    # Language detection refusals and the NFC/NFKD boundary, through deriveKey.
    spanish = Mnemonic(Language("spanish"))
    spanish_words = spanish.to_mnemonic(bytes([0x44]) * 16)
    composed = spanish_words
    for word in spanish.wordlist:
        composed_word = __import__("unicodedata").normalize("NFC", word)
        if composed_word != word:
            composed = composed.replace(word, composed_word)
    french = Mnemonic(Language("french"))
    french_nfc = french.to_mnemonic(bytes([0x55]) * 16)
    for word in french.wordlist:
        composed_word = __import__("unicodedata").normalize("NFC", word)
        if composed_word != word:
            french_nfc = french_nfc.replace(word, composed_word)

    # Korean typed as composed syllables (NFC), which NFKD must split into jamo,
    # including syllables with a final consonant.
    korean = Mnemonic(Language("korean"))
    korean_nfc = __import__("unicodedata").normalize("NFC", korean.to_mnemonic(bytes([0x66]) * 16))
    # A Chinese phrase made only of characters both Chinese lists share: Python resolves
    # the two-way match to simplified rather than refusing it.
    simplified = Mnemonic(Language("chinese_simplified")).wordlist
    traditional = set(Mnemonic(Language("chinese_traditional")).wordlist)
    shared = [word for word in simplified if word in traditional]
    shared_index = {word: index for index, word in enumerate(simplified)}
    shared_phrase = None
    for seed in range(256):
        candidate = Mnemonic(Language("chinese_simplified")).to_mnemonic(bytes([seed]) * 16)
        if all(word in traditional for word in candidate.split(" ")):
            shared_phrase = candidate
            break
    if shared_phrase is None:
        # Fall back to a phrase of shared words; it fails the checksum but still
        # exercises detection, which is the rule under test.
        shared_phrase = " ".join(shared[:12])
    del shared_index

    detection = [
        call(cheats, derive, abi_encode(["string", "uint32"], [korean_nfc, 0])),
        call(cheats, derive, abi_encode(["string", "uint32"], [shared_phrase, 0])),
        call(cheats, derive, abi_encode(["string", "uint32"], [spanish_words.replace(" ", " ", 0), 0])),
        call(cheats, derive, abi_encode(["string", "uint32"], [composed, 0])),
        call(cheats, derive, abi_encode(["string", "uint32"], [french_nfc, 0])),
        call(cheats, derive, abi_encode(["string", "uint32"], [" ".join(["abandon"] * 12), 0])),
        call(cheats, derive, abi_encode(["string", "uint32"], ["abandon ability able about above absent absorb abstract absurd abuse access accident", 0])),
        call(cheats, derive, abi_encode(["string", "uint32"], ["notaword " + " ".join(english[:11]), 0])),
        call(cheats, derive, abi_encode(["string", "uint32"], ["", 0])),
        call(cheats, derive, abi_encode(["string", "uint32"], ["abandon abandon", 0])),
    ]

    payload = {
        "languages": languages,
        "expansion": expansion,
        "expansion_words": prefixes,
        "detection": detection,
        "spanish_mnemonic": spanish_words,
        "french_mnemonic": french_nfc,
        "korean_nfc_mnemonic": korean_nfc,
        "chinese_shared_mnemonic": shared_phrase,
    }
    REFERENCE.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {REFERENCE}: {len(languages)} languages, {sum(len(entry['cases']) for entry in languages)} derivation cases")


if __name__ == "__main__":
    main()
