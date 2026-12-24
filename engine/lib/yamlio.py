"""safe_load on PyYAML's C parser, with the pure-Python parser's answers.

yaml.safe_load always runs the pure-Python scanner, which is about eight times
slower than the libyaml one that ships in the image, and the state, spec and
hash code reads the same few files thousands of times in a test run (#761).

libyaml and the Python scanner disagree in a few places, and a hash in a
block's state.json must not move because the reader changed, so the slow parser
keeps the last word wherever they can differ:
- text with a tab: libyaml takes a tab as a separator where the Python scanner
  refuses it, so tabbed text goes to the Python scanner;
- text libyaml refuses (a \\ud83d\\ude00 escape pair in json.dumps output is
  legal to the Python scanner): it is read again by the Python scanner, so what
  loads still loads, and what doesn't raises the same error text as before.

Catch yaml.YAMLError as usual: the exceptions are PyYAML's own.
"""
from __future__ import annotations

import yaml

_FAST = getattr(yaml, "CSafeLoader", None)


def safe_load(text: str):
    """What yaml.safe_load(text) returns or raises, sooner."""
    if _FAST is None or not isinstance(text, str) or "\t" in text:
        return yaml.safe_load(text)
    try:
        return yaml.load(text, Loader=_FAST)
    except yaml.YAMLError:
        return yaml.safe_load(text)
