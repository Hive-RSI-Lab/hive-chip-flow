"""engine/lib/yamlio.py: yaml.safe_load's own answer, from libyaml's scanner
where the two agree (#761). Every case here compares the two directly, so a
document they read differently shows up as a value or an error that moved."""
import ast
import random
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "engine" / "lib"))

import pytest  # noqa: E402
import yaml  # noqa: E402

import yamlio  # noqa: E402


def answer(load, text):
    """What `load` makes of `text`: its value's repr (which tells 1 from 1.0
    and from True), or its error's type and words."""
    try:
        return repr(load(text))
    except Exception as exc:  # the comparison is the point: any error counts
        return type(exc).__name__, str(exc)


def test_libyaml_is_in_the_toolchain():
    """Without it yamlio is correct but as slow as before."""
    assert yamlio._FAST is yaml.CSafeLoader


@pytest.mark.parametrize("text", [
    "", "~", "a: 1\nb: [1, 2.0, 1e3, 1.0e-3, yes, null, 0x1f, 017, 1_000]\n",
    "d: 2026-01-02\nt: 2026-01-02T03:04:05Z\n", "a: &x {k: 1}\nb: {<<: *x, j: 2}\n",
    "s: |\n  two\n  lines\nf: >-\n  folded\n  text\n", "a: 1\na: 2\n", "é: µ\n",
    '{"face": "\\ud83d\\ude00"}',           # a JSON surrogate pair: libyaml refuses
    '{"a":\t1}', "a:\t1\n", "a: 1\t# note\n",  # tabs: only libyaml takes the first
    "a: [1, 2\n", "a: b: c\n", "- a\nb: 1\n", "a: *nowhere\n", 'a: "open\n',
    "a: !!python/object:os.system x\n", "a: 1\n---\nb: 2\n", "%", "a: @b\n",
    # libyaml reads these, or reads them as something else
    "review: [does it wrap?, yes]\n", "review: {ok?: yes}\n", "text: |# note\n",
    "text: >-2# note\n", "text: !!str%00zz count\n", "a: !\n", "[!!int,5]\n",
    "---\n\ufeffa: 1\n", "a: \ud83d\n",
    "a: \x07\n", "\ufeffa: 1\n", "? [1, 2]\n: 3\n", "{[1]: 2}\n", "a: 2026-13-45\n",
])
def test_the_answer_is_safe_loads(text):
    assert answer(yamlio.safe_load, text) == answer(yaml.safe_load, text)


def test_a_damaged_file_reads_as_safe_load_reads_it():
    """One character of a real spec dropped, doubled or swapped, many ways:
    what a half-edited file looks like to a gate."""
    text = (REPO / "corpus" / "vde" / "counter8" / "spec.yaml").read_text(encoding="utf-8")
    rng = random.Random(761)
    text = text[:900]
    for _ in range(150):
        i = rng.randrange(len(text))
        bad = text[:i] + rng.choice(["", text[i] * 2, *":-[]{}\"'#&*!?|>%@,\t\n\ufeff"]) + text[i + 1:]
        assert answer(yamlio.safe_load, bad) == answer(yaml.safe_load, bad), repr(bad)


def test_without_libyaml_the_answer_is_the_same(monkeypatch):
    monkeypatch.setattr(yamlio, "_FAST", None)
    assert yamlio.safe_load("a: [1, x]\n") == {"a": [1, "x"]}


def test_the_engine_reads_yaml_through_it():
    """A direct yaml.safe_load in the engine is a file read eight times slower."""
    direct = []
    for d in ("lib", "scripts"):
        for p in sorted((REPO / "engine" / d).glob("*.py")):
            if p.name == "yamlio.py" or b"yaml" not in (src := p.read_bytes()):
                continue
            direct += [f"{p.name}:{n.lineno}" for n in ast.walk(ast.parse(src))
                       if isinstance(n, ast.Attribute) and n.attr == "safe_load"
                       and isinstance(n.value, ast.Name) and n.value.id != "yamlio"]
    assert not direct, f"call yamlio.safe_load instead: {direct}"
