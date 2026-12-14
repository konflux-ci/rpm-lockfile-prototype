"""
bashlex vendored from upstream commit 3f6b76c4c8462f4b90d9b1c73a555c45cde42f62.

Local imports are relative so the vendored package works without a separate
bashlex installation.
"""

from . import parser, tokenizer

parse = parser.parse
parsesingle = parser.parsesingle
split = parser.split
