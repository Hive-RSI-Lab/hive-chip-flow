"""safe_load on PyYAML's C parser, with the pure-Python parser's answers.

yaml.safe_load always runs the pure-Python scanner, which is about eight times
slower than the libyaml one that ships in the image, and the state, spec and
hash code reads the same few files thousands of times in a test run (#761).

libyaml reads some text the Python scanner refuses, or reads it as something
else. A gate must not pass a file it used to refuse, and a hash in a block's
state.json must not move because the reader changed, so the Python scanner keeps
the last word on:
- a tab, "?", "!" or byte order mark anywhere: libyaml takes `{"a":\\t1}`,
  `[wraps?, yes]`, `!!str%00zz x` and `a: !`, each differently;
- a block scalar header with a comment run into it (`text: |# note`);
- whatever libyaml refuses (a \\ud83d\\ude00 escape pair in json.dumps output is
  legal to the Python scanner): what loads still loads, and what doesn't raises
  the same error text as before.
One difference is left: libyaml loads nesting hundreds of levels deep, where the
Python scanner runs out of stack.

Catch yaml.YAMLError as usual: the exceptions are PyYAML's own.
"""
from __future__ import annotations

import re

import yaml

_FAST = getattr(yaml, "CSafeLoader", None)
_SLOW_CHARS = "\t?!\ufeff"
_BLOCK_COMMENT = re.compile(r"[|>][-+0-9]*#")


def _may_differ(text: str) -> bool:
    return any(c in text for c in _SLOW_CHARS) or (
        "#" in text and _BLOCK_COMMENT.search(text) is not None)


def safe_load(text: str):
    """What yaml.safe_load(text) returns or raises, sooner."""
    if _FAST is None or not isinstance(text, str) or _may_differ(text):
        return yaml.safe_load(text)
    try:
        return yaml.load(text, Loader=_FAST)
    except Exception:  # its own errors are not the Python scanner's: ask that
        return yaml.safe_load(text)
