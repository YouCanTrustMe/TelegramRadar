import logging
import re
import unicodedata
from functools import lru_cache
from typing import NamedTuple

log = logging.getLogger(__name__)

_CONFUSABLES = {
    "a": "а", "b": "б", "c": "с", "e": "е", "h": "н", "i": "і",
    "k": "к", "m": "м", "o": "о", "p": "р", "t": "т", "x": "х", "y": "у",
    "α": "а", "ε": "е", "ι": "і", "κ": "к", "μ": "м", "ν": "н",
    "ο": "о", "π": "п", "ρ": "р", "τ": "т", "χ": "х",
}

_LEET = {"0": "о", "1": "і", "3": "е", "4": "а", "6": "б", "8": "в"}

# Tuned for the place names this radar sees (Zagreb, Rijeka, Osijek, Lviv), not
# for official Ukrainian romanisation. No `yi` digraph: it would swallow the `y`
# in "Kyiv".
_TRANSLIT = [
    ("shch", "щ"), ("zh", "ж"), ("kh", "х"), ("ts", "ц"), ("ch", "ч"),
    ("sh", "ш"), ("yu", "ю"), ("ya", "я"), ("ye", "є"), ("je", "є"),
    ("ju", "ю"), ("ja", "я"),
    ("a", "а"), ("b", "б"), ("v", "в"), ("h", "г"), ("g", "г"), ("d", "д"),
    ("e", "е"), ("z", "з"), ("y", "и"), ("i", "і"), ("k", "к"), ("l", "л"),
    ("m", "м"), ("n", "н"), ("o", "о"), ("p", "п"), ("r", "р"), ("s", "с"),
    ("t", "т"), ("u", "у"), ("f", "ф"), ("c", "ц"), ("j", "й"), ("q", "к"),
    ("w", "в"), ("x", "кс"),
]

# A keyword at least this long may match inside a word, catching evasion by word
# merging; a shorter one must start at a word boundary or it fires on any word
# that happens to contain it.
MERGE_MIN_LEN = 5

# Below this length an edit-distance match confuses a typo with a different word,
# so short keywords are compared literally.
FUZZY_MIN_LEN = 5

_LATIN_RUN = re.compile(r"[a-z]{3,}")


def _fuzzy_budget(kw_len: int) -> int:
    if kw_len < FUZZY_MIN_LEN:
        return 0
    return 1 if kw_len < 9 else 2


class Norm(NamedTuple):
    glued: str
    starts: set[int]
    tokens: list[str]


def _normalize(s: str, *, leet: bool = True, keep_digits: bool = False) -> Norm:
    """Fold a string to bare letters.

    `glued` drops separators and collapses repeated letters, so a keyword spelled
    out with spaces or stretched vowels still reads as itself; `starts` marks
    where each word begins in it. `tokens` are the words kept whole and separate:
    when a word ends on the letter the next one opens with, the two share a
    character in `glued` but must not merge into one token.

    With keep_digits, digits survive as themselves rather than folding into
    letters, so a count in a keyword is compared literally."""
    s = unicodedata.normalize("NFKC", s).lower()
    out: list[str] = []
    starts: set[int] = set()
    tokens: list[str] = []
    word: list[str] = []
    at_boundary = True

    def flush() -> None:
        if word:
            tokens.append("".join(word))
            word.clear()

    for ch in s:
        if keep_digits and ch.isdigit():
            mapped = ch
        else:
            mapped = _CONFUSABLES.get(ch) or (_LEET.get(ch) if leet else None) or ch
        if not (mapped.isalpha() or (keep_digits and mapped.isdigit())):
            flush()
            at_boundary = True
            continue
        # Only letters get stretched for emphasis; "22" must stay "22".
        stretchable = mapped.isalpha()
        dup_in_glued = stretchable and bool(out) and out[-1] == mapped
        dup_in_word = stretchable and bool(word) and word[-1] == mapped
        if at_boundary:
            # A word opening with the letter the previous one closed on shares
            # that character in `glued`, yet still starts a word there.
            starts.add(len(out) - 1 if dup_in_glued else len(out))
            at_boundary = False
        if not dup_in_glued:
            out.append(mapped)
        if not dup_in_word:
            word.append(mapped)
    flush()
    return Norm("".join(out), starts, tokens)


def _transliterate(s: str) -> str:
    """Rewrite runs of 3+ latin letters as Cyrillic, so a place name typed in
    latin reaches a Cyrillic keyword. Scattered latin homoglyphs inside a mostly
    Cyrillic word are left to _CONFUSABLES."""

    def repl(m: re.Match) -> str:
        word = m.group(0)
        for lat, cyr in _TRANSLIT:
            word = word.replace(lat, cyr)
        return word

    return _LATIN_RUN.sub(repl, s.lower())


def _osa(a: str, b: str, max_d: int) -> int:
    """Optimal string alignment distance, or exactly max_d + 1 once it exceeds
    max_d — callers rely on that sentinel to tell "one edit too far" from "not
    remotely close". Unlike plain Levenshtein a transposition counts as one edit."""
    la, lb = len(a), len(b)
    if abs(la - lb) > max_d:
        return max_d + 1
    prev2: list[int] = []
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            v = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                v = min(v, prev2[j - 2] + 1)
            cur[j] = v
        if min(cur) > max_d:
            return max_d + 1
        prev2, prev = prev, cur
    # The row-min cut-off is only a lower bound, so the final cell can still
    # overshoot; clamp it or the sentinel stops meaning one thing.
    return prev[lb] if prev[lb] <= max_d else max_d + 1


def _substring_hit(kw: str, norm: Norm, *, numeric: bool = False, merge_min_len: int = MERGE_MIN_LEN) -> bool:
    at = norm.glued.find(kw)
    while at != -1:
        starts_word = at in norm.starts
        if numeric:
            # Anchor both ends of a count, otherwise "20" is found at the head
            # of "2020" and "5" at the head of "50".
            end = at + len(kw)
            runs_on = kw[-1].isdigit() and end < len(norm.glued) and norm.glued[end].isdigit()
            if starts_word and not runs_on:
                return True
        elif starts_word or len(kw) >= merge_min_len:
            return True
        at = norm.glued.find(kw, at + 1)
    return False


def _fuzzy_hit(kw: str, budget: int, tokens: list[str]) -> bool:
    for tok in tokens:
        # An unequal first letter is nearly always a different word rather than
        # an evasion: evaders keep the word recognisable.
        if not tok or tok[0] != kw[0]:
            continue
        # Search one edit past the budget so a true near miss is distinguishable
        # from a token that merely shares a first letter.
        d = _osa(tok, kw, budget + 1)
        if d <= budget:
            return True
        if d == budget + 1:
            log.debug("Radar: near miss token=%r keyword=%r distance=%d budget=%d", tok, kw, d, budget)
    return False


class _Keyword(NamedTuple):
    raw: str
    normalized: str
    numeric: bool
    budget: int


@lru_cache(maxsize=512)
def _compile(raw: str, leet: bool) -> _Keyword:
    """Keywords change once per poll cycle, messages arrive constantly — fold each
    keyword once and let the per-message loop read fields instead of recomputing."""
    if any(ch.isdigit() for ch in raw):
        # A count is the payload, not decoration: it is compared literally, which
        # rules out leetspeak folding, transliteration and edit distance.
        return _Keyword(raw, _normalize(raw, keep_digits=True).glued, True, 0)
    normalized = _normalize(raw, leet=leet).glued
    return _Keyword(raw, normalized, False, _fuzzy_budget(len(normalized)))


def match_keywords(
    text: str,
    keywords: list[str],
    *,
    leet: bool = True,
    fuzzy: bool = True,
    translit: bool = True,
    merge_min_len: int = MERGE_MIN_LEN,
) -> list[str]:
    variants = [_normalize(text, leet=leet)]
    if translit:
        folded = _transliterate(text)
        if folded != text.lower():
            variants.append(_normalize(folded, leet=leet))

    numeric_variant = None

    matched = []
    for kw in keywords:
        compiled = _compile(kw, leet)
        if not compiled.normalized:
            continue
        if compiled.numeric:
            if numeric_variant is None:
                numeric_variant = _normalize(text, keep_digits=True)
            if _substring_hit(compiled.normalized, numeric_variant, numeric=True):
                matched.append(kw)
            continue

        hit = any(
            _substring_hit(compiled.normalized, v, merge_min_len=merge_min_len) for v in variants
        )
        if not hit and fuzzy and compiled.budget:
            hit = any(_fuzzy_hit(compiled.normalized, compiled.budget, v.tokens) for v in variants)
        if hit:
            matched.append(kw)
    return matched


# --- code-pattern keywords ---

CODE_PREFIX = "code:"

# Drop codes are alphanumeric runs standing on their own: "F3QK5",
# "XPMR4AZQH5", "EK6WCVEG2GKMFEJSD". The boundary check keeps a code out of a
# longer word, and out of @usernames ("@Br1ghtdown", "@name_surname404").
_CODE_TOKEN = re.compile(r"(?<![0-9A-Za-z_@])([0-9A-Za-z]{3,40})(?![0-9A-Za-z_])")

# Codes are published uppercase but retyped in any case: "c272pajwfwdvqxwlt",
# or "Qsevmfkn2duy4gvpf" after a phone capitalised the first letter. A short
# lowercase run is ordinary chat ("top10", "gg2ez"), so only a long one with a
# digit is read case-blind ("hmmmmmmmmmm" is not), and only in those two typed
# forms — camelCase like "5LVLFaceIT" is a word glued to a number.
_ANY_CASE_MIN_LEN = 10

# A code is never posted inside a link, but percent-encoding and path segments
# are full of short uppercase alphanumeric runs ("%202V2%20"), so links are cut
# out of the text before the scan rather than filtered out of the results.
_URL = re.compile(r"(?:https?://|www\.|t\.me/)\S+", re.IGNORECASE)

_VOWELS = frozenset("AEIOUY")

# An all-caps word without digits is only a code if its letters are too
# consonant-heavy to be a word: "WIBUSZXBHX" is 0.20 vowels, "TOURNAMENT" 0.40.
_MAX_VOWEL_RATIO = 0.3

CODE_MIN_LEN = 3
CODE_MAX_LEN = 40
_MAX_CODE_LENGTHS = 8


def parse_code_spec(spec: str) -> list[int]:
    """Read the length spec of a code keyword into sorted lengths.

    Accepts what the admin actually types: "5", "code:5", "10,17", "5-7". An
    unusable spec yields no lengths, which makes the keyword inert rather than
    matching everything."""
    body = spec.strip().lower()
    if body.startswith(CODE_PREFIX):
        body = body[len(CODE_PREFIX):]
    lengths: set[int] = set()
    for part in body.replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            lo, _, hi = part.partition("-")
            if not (lo.isdigit() and hi.isdigit()):
                return []
            # Clamp before building the range, not after: "1-50000000" is two
            # keystrokes and would otherwise materialise fifty million integers
            # on the bot's only thread.
            span = range(max(int(lo), CODE_MIN_LEN), min(int(hi), CODE_MAX_LEN) + 1)
        elif part.isdigit():
            span = range(int(part), int(part) + 1)
        else:
            return []
        for n in span:
            if CODE_MIN_LEN <= n <= CODE_MAX_LEN:
                lengths.add(n)
    return sorted(lengths)[:_MAX_CODE_LENGTHS]


def format_code_spec(lengths: list[int]) -> str:
    return CODE_PREFIX + ",".join(str(n) for n in lengths)


def is_code_spec(text: str) -> bool:
    return bool(parse_code_spec(text))


def infer_code_lengths(text: str) -> list[int]:
    """Work out what to watch for from pasted example codes.

    Typing a length means counting characters by hand; pasting the codes
    themselves is what an admin already has to hand. Only tokens that would pass
    as codes are measured, so surrounding words in a copied message are ignored."""
    lengths: set[int] = set()
    for m in _CODE_TOKEN.finditer(_URL.sub(" ", text)):
        if _as_code(m.group(1)):
            lengths.add(len(m.group(1)))
    return sorted(lengths)[:_MAX_CODE_LENGTHS]


def keyword_display(keyword: str) -> str:
    """How a keyword should read on a button. A code keyword's spec is
    machinery — show the shape it watches for instead."""
    if not keyword.startswith(CODE_PREFIX):
        return keyword
    lengths = parse_code_spec(keyword)
    return f"🔑{','.join(str(n) for n in lengths)}" if lengths else keyword


def _as_code(token: str) -> str | None:
    """The code a token spells, uppercased, or None if it is not one."""
    if token != token.upper():
        rest = token[1:]
        if (
            len(token) < _ANY_CASE_MIN_LEN
            or rest != rest.lower()
            or not any(c.isdigit() for c in token)
        ):
            return None
        token = token.upper()
    return token if _looks_like_code(token) else None


def _looks_like_code(token: str) -> bool:
    letters = [c for c in token if c.isalpha()]
    if not letters:
        # A bare number is a quantity, not a code — prices and counts abound.
        return False
    if any(c.isdigit() for c in token):
        return True
    vowels = sum(1 for c in letters if c in _VOWELS)
    return vowels / len(letters) < _MAX_VOWEL_RATIO


# "TRC20", "DUST2", "60FPS", "16RHD": a word glued to a number.
_WORD_AND_NUMBER = re.compile(r"[A-Z]+[0-9]+|[0-9]+[A-Z]+")


def is_doubtful_code(code: str) -> bool:
    """Whether a short code reads more like a word or a model number.

    Real codes do take these shapes now and then ("TRVMX", "KMUF6"), so this may
    only lower the volume of an alert, never drop it."""
    if len(code) >= _ANY_CASE_MIN_LEN:
        return False
    return code.isalpha() or _WORD_AND_NUMBER.fullmatch(code) is not None


def find_codes(text: str, lengths: list[int]) -> list[str]:
    """Codes of the given lengths present in the text, in order, deduplicated."""
    if not lengths:
        return []
    wanted = set(lengths)
    found: list[str] = []
    seen: set[str] = set()
    for m in _CODE_TOKEN.finditer(_URL.sub(" ", text)):
        if len(m.group(1)) not in wanted:
            continue
        token = _as_code(m.group(1))
        if token is None or token in seen:
            continue
        seen.add(token)
        found.append(token)
    return found
