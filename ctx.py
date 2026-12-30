#!/usr/bin/env python3
"""ctx — the Context Protocol CLI. Standard library only, no dependencies.

Objective, in strictly this order:

  1. INTELLIGENCE      — put the answer in front of the model. Emit the enclosing
                         block of every match before spending anything on maps.
  2. TOKEN EFFICIENCY  — spend as few tokens as possible *subject to* (1).
  3. SPEED             — one pass, precompiled regexes, no index to build.

A cheap answer that is wrong loses to an expensive one that is right. That is the
opposite of a compression benchmark, and it is why `ctx bench` reports recall
first, tokens second, and time third.

Commands
    ctx map <path>                        file map with line counts
    ctx query <path> "<question>"         intelligence-first context, budgeted
    ctx ask "<question>" [path]           query with the path defaulting to .
    ctx path <a> <b> [path]               files mentioning both symbols
    ctx bench <path>                      recall / tokens / ms per policy
    ctx next <path>                       the misses, resolved to file:line
    ctx plan                              the ladder as a checklist
    ctx selftest                          fixtures; exit 0 means it works
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import io
import json
import math
import posixpath
import random
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path, PureWindowsPath

SKIP_DIRS = {
    ".git", "node_modules", "venv", ".venv", "dist", "build", "__pycache__",
    ".next", ".mypy_cache", ".pytest_cache", "target", "vendor", "Pods",
    ".tox", ".idea", ".vscode", ".gradle", "bin", "obj", "coverage", ".cache",
}

# Dependency lockfiles: generated, huge, and never the answer to a question about
# the code. `*.lock` covers yarn.lock, Cargo.lock, poetry.lock, uv.lock and the
# like; the JSON ones need their names because `.json` is otherwise source.
LOCK_FILES = {
    "package-lock.json", "npm-shrinkwrap.json", "composer.lock", "gradle.lockfile",
    "go.sum", "flake.lock", "pnpm-lock.yaml", "shrinkwrap.yaml",
}

TEXT_EXT = {
    ".py", ".js", ".jsx", ".mjs", ".ts", ".tsx", ".go", ".rs", ".java", ".kt",
    ".rb", ".cs", ".php", ".swift", ".c", ".h", ".cc", ".cpp", ".hpp", ".m",
    ".mm", ".scala", ".sh", ".lua", ".ex", ".exs", ".erl", ".hs", ".ml",
    ".clj", ".sql", ".vue", ".svelte", ".dart", ".zig", ".md", ".rst", ".txt",
    ".toml", ".yaml", ".yml", ".json",
    # 3.1.0 — the declarative half of a project. A JS rewrite's HTML entry
    # point and CSS, an Android manifest, a Gradle build file. All are text
    # and all hold facts a model needs; none were visible before.
    ".html", ".htm", ".css", ".xml", ".gradle", ".kts",
}

PROSE_EXT = {".md", ".rst", ".txt"}

# 3.2.0 — files that are in the corpus but are not code. 3.1.0 made them
# loadable; their outlines and import edges need their own shapes, because a
# tag, a CSS selector and a Gradle block header are the declarations here.
DECLARATIVE_EXT = {".html", ".htm", ".css", ".xml", ".gradle", ".kts"}

MAX_FILE_BYTES = 400_000
MAX_OUTLINE_LINES = 60
MAX_BODY_LINES = 80
__version__ = "3.5.1"

# Language keywords are not facts a codebase lookup should ask about. Kept apart
# from STOPWORDS so natural-language queries keep words like "try" or "new".
CODE_KEYWORDS = {
    "def", "fn", "func", "function", "class", "struct", "enum", "interface",
    "trait", "impl", "const", "let", "var", "async", "await", "yield", "return",
    "import", "from", "export", "public", "private", "protected", "static",
    "final", "abstract", "override", "internal", "void", "int", "float",
    "double", "bool", "boolean", "string", "number", "object", "array", "true",
    "false", "null", "none", "nil", "undefined", "this", "self", "super", "new",
    "if", "else", "elif", "for", "while", "try", "except", "catch", "finally",
    "throw", "raise", "pass", "break", "continue", "switch", "case", "default",
    "with", "as", "is", "in", "of", "and", "or", "not", "lambda", "package",
    "module", "namespace", "type", "extends", "implements", "instanceof",
    "typeof", "delete", "require", "exports", "use", "using", "pub", "mod",
    "crate", "where", "match", "loop", "defer", "range", "chan", "map", "go",
    "mut", "ref", "move", "dyn", "unsafe", "extern",
}

STOPWORDS = {
    "the", "and", "how", "does", "what", "where", "which", "that", "this",
    "from", "with", "into", "are", "was", "for", "not", "you", "its", "work",
    "return", "import", "public", "private", "static", "string", "number",
    "object", "module", "exports", "default", "function", "const", "class",
    "value", "result", "error", "false", "true", "null", "self", "used", "use",
}

DEF_RE = re.compile(
    r"^\s*(?:export\s+|pub\s+|public\s+|private\s+|protected\s+|static\s+"
    r"|async\s+|final\s+|abstract\s+|open\s+|override\s+|internal\s+)*"
    r"(?:class|def|function|func|fn|interface|struct|enum|trait|impl|type"
    r"|const|record|module|namespace|object)\s+([A-Za-z_$][\w$]*)"
)
IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
# Query tokens keep 2-character identifiers (`db`, `id`) and non-ASCII words;
# IDENT_RE stays 3+ ASCII for corpus identifier generation and symbols.
TOKEN_RE = re.compile(r"[^\W\d]\w*", re.UNICODE)
# Standalone 2-letter function words are noise in prose questions. They are not
# in STOPWORDS because 2-letter *parts* of real identifiers (`is_valid`,
# `by_ident`) must keep matching as before.
SHORT_STOPWORDS = {
    "is", "in", "of", "to", "on", "by", "or", "as", "be", "it", "if", "do",
    "at", "an", "we", "me", "my", "no", "so", "up", "us", "am",
}

# A declaration, for the description questions. Only the forms whose name is on
# the same line as the keyword; that is where a comment can point at one symbol.
DECL_RE = re.compile(
    r"^\s*(?:pub\s+)?(?:async\s+)?"
    r"(?:def|fn|func|function|class|struct|enum|interface|trait)\s+([A-Za-z_][A-Za-z0-9_]*)"
)

# One line of a comment, in the comment styles this tool reads.
COMMENT_RE = re.compile(r"^\s*(?:#|//|/\*|\*)\s*(.*)$")
# TypeScript and modern JS declare most functions as `const name = ...`, which
# DEF_RE does not see. Without this, enclosing blocks and call-site expansion
# skip the dominant form in the corpus we test against.
CONST_RE = re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=")


def declaration_name(line: str) -> str | None:
    """The name this line declares, if any: class/def/func… or const name =."""
    match = DEF_RE.match(line) or CONST_RE.match(line)
    return match.group(1) if match else None


SPLIT_RE = re.compile(r"[_\W]+|(?<=[a-z])(?=[A-Z])")
IMPORT_RES = (
    # Python/Java import lists (`import alpha, beta`, `import com.foo.Bar;`).
    # The trailing lookahead excludes JS `import foo from './a'`: the old
    # pattern captured the local binding `foo` as if it were an imported path.
    re.compile(
        r"^\s*import\s+([A-Za-z_][\w.]*(?:\s+as\s+\w+)?(?:\s*,\s*[A-Za-z_][\w.]*(?:\s+as\s+\w+)?)*)"
        r"\s*(?:[;#]|$)",
        re.MULTILINE,
    ),
    re.compile(r"^\s*from\s+([\w.]+)\s+import", re.MULTILINE),
    re.compile(r"""^\s*import\s+[^'"]*?from\s+['"]([^'"]+)['"]""", re.MULTILINE),
    re.compile(r"""^\s*import\s+['"]([^'"]+)['"]""", re.MULTILINE),
    re.compile(r"""require\(\s*['"]([^'"]+)['"]\s*\)"""),
    re.compile(r"^\s*using\s+([\w.]+)", re.MULTILINE),
    re.compile(r"^\s*use\s+([\w:]+)", re.MULTILINE),
)


@dataclass
class Source:
    path: str
    text: str
    symbols: set[str] = field(default_factory=set)
    # Whole identifiers, unsplit. `symbols` holds their parts, which is what
    # ranking wants; a declared name can only be found by its whole form.
    identifiers: set[str] = field(default_factory=set)
    lines: list[str] = field(default_factory=list)
    lowered: list[str] = field(default_factory=list)
    low: str = ""

    def __post_init__(self) -> None:
        # Split and lowercase once per file rather than once per query: ranking and
        # the hit scanners touch every line of every file on every question.
        if not self.lines:
            self.lines = self.text.splitlines()
        if not self.low:
            self.low = self.text.lower()
        if not self.lowered:
            self.lowered = [line.lower() for line in self.lines]
        if not self.identifiers:
            self.identifiers = {ident.lower() for ident in IDENT_RE.findall(self.text)}


def tokens(text: str) -> int:
    return 0 if not text else max(1, len(text) // 4)


def split_identifier(token: str) -> list[str]:
    """refreshToken / refresh_token / RefreshToken -> ['refresh', 'token']."""
    return [part.lower() for part in SPLIT_RE.split(token) if part]


def stem(word: str) -> str:
    """Crude suffix stripping so 'errors' finds 'error' and 'handled' finds 'handle'.

    Deliberately not a real stemmer: no dependency, no dictionary, and every rule
    only ever shortens, so it can widen a match but never invent one.
    """
    for suffix in ("ing", "ed", "es", "s"):
        if len(word) > len(suffix) + 3 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def words_of(question: str) -> list[str]:
    found: list[str] = []
    for token in TOKEN_RE.findall(question):
        parts = split_identifier(token)
        for part in parts:
            if len(part) <= 1 or part in STOPWORDS:
                continue
            if len(parts) == 1 and part in SHORT_STOPWORDS:
                continue
            for form in (part, stem(part)):
                if form and form not in STOPWORDS and form not in found:
                    found.append(form)
    return found


def _gitignore_glob(pattern: str) -> str:
    """Translate one .gitignore glob to a regular expression body."""
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                # **/ at start or after / matches zero or more directories.
                if (i == 0 or pattern[i - 1] == "/") and i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                    continue
                if i + 2 == n and i > 0 and pattern[i - 1] == "/":
                    out.append(".*")
                    i += 2
                    continue
                out.append("[^/]*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = i + 1
            if j < n and pattern[j] in "!^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape("["))
                i += 1
            else:
                stuff = pattern[i + 1:j]
                if stuff.startswith(("!", "^")):
                    stuff = "^" + stuff[1:]
                out.append("[" + stuff + "]")
                i = j + 1
        elif c == "\\" and i + 1 < n:
            out.append(re.escape(pattern[i + 1]))
            i += 2
        else:
            out.append(re.escape(c))
            i += 1
    return "".join(out)


@lru_cache(maxsize=None)
def _compile_ignore_pattern(pattern: str):
    p = pattern
    if not p:
        return None
    negated = False
    if p.startswith("!"):
        negated = True
        p = p[1:]
    if not p:
        return None
    dir_only = p.endswith("/")
    if dir_only:
        p = p[:-1]
    if not p:
        return None
    anchored = p.startswith("/") or "/" in p
    if p.startswith("/"):
        p = p[1:]
    if not p:
        return None
    try:
        regex = re.compile(_gitignore_glob(p))
    except re.error:
        regex = re.compile(re.escape(p))
    return negated, dir_only, anchored, regex


def _clean_ignore_line(raw: str) -> str | None:
    """Strip unescaped trailing spaces; drop blanks and column-0 comments.

    Git treats a tab or a leading space as part of the pattern, so only a
    line that starts with `#` at column 0 is a comment, and only spaces (not
    tabs) are trailing whitespace.
    """
    line = raw
    while line.endswith(" ") and not line.endswith("\\ "):
        line = line[:-1]
    if not line or line.startswith("#"):
        return None
    return line


def _patterns_from_file(path: Path) -> list[str]:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return []
    out: list[str] = []
    for raw in lines:
        line = _clean_ignore_line(raw)
        if line:
            out.append(line)
    return out


def ignore_patterns(root: Path) -> list[str]:
    """The ordered .gitignore rules in the scan root, comments and blanks removed.

    Pattern syntax follows git: `!` negates an earlier match, a leading or inner
    `/` anchors the match to the .gitignore's directory, a trailing `/` applies
    only to directories, and `*`, `?`, `[...]` and `**` are honoured. A wrong
    include costs tokens; a wrong exclude costs the answer, so the matching is
    pinned against git's own rules rather than approximated.
    """
    return _patterns_from_file(root / ".gitignore")


def _is_ignored_scoped(rel: Path, scopes) -> bool:
    parts = [p for p in rel.as_posix().split("/") if p and p != "."]
    if not parts:
        return False

    def state(prefix_parts: list[str], is_dir: bool) -> bool:
        result = False
        rel_text = "/".join(prefix_parts)
        basename = prefix_parts[-1]
        for base, rules in scopes:
            if base:
                prefix = base + "/"
                if not rel_text.startswith(prefix):
                    continue
                sub = rel_text[len(prefix):]
            else:
                sub = rel_text
            for negated, dir_only, anchored, regex in rules:
                if dir_only and not is_dir:
                    continue
                target = sub if anchored else basename
                if regex.fullmatch(target):
                    result = not negated
        return result

    for i in range(1, len(parts)):
        if state(parts[:i], True):
            return True
    return state(parts, False)


def is_ignored(rel: Path, patterns: list[str]) -> bool:
    rules = [r for r in (_compile_ignore_pattern(p) for p in patterns) if r]
    if not rules:
        return False
    return _is_ignored_scoped(rel, [("", rules)])


def is_ignored_tree(
    root: Path, rel: Path, patterns: list[str], cache: dict[str, list]
) -> bool:
    """Apply the root .gitignore and every nested .gitignore above `rel`."""
    parts = [p for p in rel.as_posix().split("/") if p and p != "."]
    if not parts:
        return False
    root_rules = [r for r in (_compile_ignore_pattern(p) for p in patterns) if r]

    def scopes_for(container_parts: list[str]):
        scopes = [("", root_rules)] if root_rules else []
        for i in range(1, len(container_parts) + 1):
            base_parts = container_parts[:i]
            base = "/".join(base_parts)
            if base not in cache:
                nested = _patterns_from_file(root.joinpath(*base_parts, ".gitignore"))
                cache[base] = [
                    r for r in (_compile_ignore_pattern(p) for p in nested) if r
                ]
            if cache[base]:
                scopes.append((base, cache[base]))
        return scopes

    def state(prefix_parts: list[str], is_dir: bool) -> bool:
        result = False
        rel_text = "/".join(prefix_parts)
        basename = prefix_parts[-1]
        for base, rules in scopes_for(prefix_parts[:-1]):
            if base:
                prefix = base + "/"
                if not rel_text.startswith(prefix):
                    continue
                sub = rel_text[len(prefix):]
            else:
                sub = rel_text
            for negated, dir_only, anchored, regex in rules:
                if dir_only and not is_dir:
                    continue
                target = sub if anchored else basename
                if regex.fullmatch(target):
                    result = not negated
        return result

    for i in range(1, len(parts)):
        if state(parts[:i], True):
            return True
    return state(parts, False)


def load(root: Path) -> list[Source]:
    files: list[Source] = []
    ignores = ignore_patterns(root)
    ignore_cache: dict[str, list] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        # `.venv-ctx`, `.venv312`, `venv`, `env` … any of these is the tool's own
        # environment, not the user's code. Scanning it produced a file map of
        # site-packages in CI.
        if any(
            part in SKIP_DIRS or part.startswith(".venv") or part == "site-packages"
            for part in rel.parts[:-1]
        ):
            continue
        if is_ignored_tree(root, rel, ignores, ignore_cache):
            continue
        if path.name in LOCK_FILES or path.suffix.lower() == ".lock":
            continue
        if path.suffix.lower() not in TEXT_EXT:
            continue
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not text.strip() or "\x00" in text:
            continue
        symbols: set[str] = set()
        identifiers: set[str] = set()
        for ident in IDENT_RE.findall(text):
            identifiers.add(ident.lower())
            for part in split_identifier(ident):
                if len(part) > 2:
                    symbols.add(part)
        files.append(Source(str(rel), text, symbols, identifiers))
    return files


def stem_index(files: list[Source]) -> dict[str, str]:
    """Stem -> path, and (3.2.0) full path -> path.

    A declarative reference names a file by path, not by stem, so
    `related()` needs the exact key before it falls back to the stem. Two
    files can share a stem (`a/core.js`, `b/core.js`); only one of them is
    the file a given `src=` points at.
    """
    index: dict[str, str] = {}
    for source in files:
        index.setdefault(source.path.lower(), source.path)
        suffix = Path(source.path).suffix
        if suffix:
            index.setdefault(source.path[: -len(suffix)].lower(), source.path)
        index.setdefault(Path(source.path).stem.lower(), source.path)
    return index


# 3.2.0 — a declarative file's references are quoted and carry extensions:
# `src="game.js"`, `href="app.css"`, Gradle's `implementation("dep")`. They need
# their own patterns: IMPORT_RES splits on `.` and would look up the stem `js`.
REF_RES = (
    re.compile(r"""(?:src|href)\s*=\s*['"]([^'"]+)['"]""", re.IGNORECASE),
    re.compile(r"""@import\s+['"]([^'"]+)['"]""", re.IGNORECASE),
    re.compile(r"""url\(\s*['"]?([^'")]+)['"]?\s*\)""", re.IGNORECASE),
    re.compile(r"""(?:implementation|api|compileOnly|runtimeOnly)\s*\(([^)]+)\)"""),
)


def ref_stem(ref: str) -> str:
    """`./game.js?x=1` -> `game`. Query strings, fragments and leading `./` or
    `/` are not part of a file's name, so they are not part of its stem either."""
    ref = ref.strip().split("?", 1)[0].split("#", 1)[0]
    while ref.startswith(("./", "/")):
        ref = ref[2:] if ref.startswith("./") else ref[1:]
    return Path(ref.rstrip("/")).stem.lower()


def _external_ref(ref: str) -> bool:
    """URLs, protocol-relative URLs and anchors are not local files."""
    ref = ref.strip()
    return (
        not ref
        or ref.startswith(("#", "//"))
        or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", ref) is not None
    )


def _resolve_ref(ref: str, source_path: str, index: dict[str, str]) -> str | None:
    """Resolve one reference: exact path (relative to the source), then stem."""
    ref = ref.strip()
    if _external_ref(ref):
        return None
    clean = ref.split("?", 1)[0].split("#", 1)[0].strip()
    if not clean:
        return None
    posix = clean.replace("\\", "/")
    base = posixpath.dirname(source_path.replace("\\", "/"))
    explicit = posix.startswith(("./", "../", "/"))
    candidates: list[str] = []
    if posix.startswith("/"):
        candidates.append(posixpath.normpath(posix.lstrip("/")))
    elif explicit:
        candidates.append(posixpath.normpath(posixpath.join(base, posix)))
    else:
        if base:
            candidates.append(posixpath.normpath(posixpath.join(base, posix)))
        candidates.append(posixpath.normpath(posix))
    for candidate in candidates:
        if candidate in ("", "."):
            continue
        target = index.get(candidate.lower())
        if target:
            return target
    # A relative or extension-bearing path that did not resolve where it points
    # must not fall back to an unrelated same-stem file elsewhere in the corpus.
    if explicit or Path(posix).suffix.lower() in TEXT_EXT:
        return None
    tail = re.split(r"[.:/\\]", posix.rstrip("/"))[-1]
    stems: list[str] = []
    if "/" in posix or posix.startswith("."):
        stems.append(ref_stem(clean))
        if tail:
            stems.append(Path(tail).stem.lower())
    elif Path(posix).suffix.lower() in TEXT_EXT:
        stems.append(Path(posix).stem.lower())
        if tail:
            stems.append(Path(tail).stem.lower())
    else:
        if tail:
            stems.append(Path(tail).stem.lower())
        stems.append(ref_stem(clean))
    for candidate in stems:
        target = index.get(candidate)
        if target:
            return target
    return None


def related(source: Source, index: dict[str, str]) -> list[str]:
    """Files this one imports, one hop. Outlines only, so this is cheap.

    Two vocabularies, because a corpus has two kinds of file. Code imports by
    stem (`import alpha`); a declarative file references by path
    (`<script src="game.js">`), and the old split on `.` reduced that to the
    stem `js`, which no file has — so the HTML entry point of a JS rewrite
    could not reach the JavaScript it loads, and the related phase emitted
    nothing for it. A reference also has to keep its directory: `src="a/core.js"`
    and `src="b/core.js"` are different files sharing a stem, and a stem-only
    index silently picks the first. Exact paths are tried first, stems second.
    Relative references resolve against the referencing file's directory, and
    external URLs are not local files.
    """
    found: list[str] = []

    def add(ref: str) -> None:
        target = _resolve_ref(ref, source.path, index)
        if target and target != source.path and target not in found:
            found.append(target)

    if Path(source.path).suffix.lower() in DECLARATIVE_EXT:
        refs: list[str] = []
        for pattern in REF_RES:
            refs.extend(pattern.findall(source.text))
        for ref in refs:
            add(ref)
        return found
    for position, pattern in enumerate(IMPORT_RES):
        for ref in pattern.findall(source.text):
            if position == 0:
                for piece in ref.split(","):
                    add(re.sub(r"\s+as\s+\w+$", "", piece.strip()))
            else:
                add(ref)
    if Path(source.path).suffix.lower() == ".go":
        for block in re.findall(
            r"^\s*import\s*\((.*?)^\s*\)", source.text, re.MULTILINE | re.DOTALL
        ):
            for ref in re.findall(r"""["`]([^"`\n]+)["`]""", block):
                add(ref)
        for ref in re.findall(
            r"""^\s*import\s+(?:[\w.]+\s+)?["`]([^"`\n]+)["`]""",
            source.text,
            re.MULTILINE,
        ):
            add(ref)
    return found


HTML_TAG_RE = re.compile(r"<\s*([A-Za-z][\w-]*)", re.IGNORECASE)
HTML_ID_RE = re.compile(r"""\bid\s*=\s*['"]([^'"]+)['"]""", re.IGNORECASE)
HTML_CLASS_RE = re.compile(r"""\bclass\s*=\s*['"]([^'"]+)['"]""", re.IGNORECASE)
CSS_SELECTOR_RE = re.compile(r"([^{}\n;]+)\{")
XML_TAG_RE = re.compile(r"<\s*([A-Za-z_][\w.-]*)", re.IGNORECASE)
GRADLE_BLOCK_RE = re.compile(r"^\s*([A-Za-z_][\w.]*)\s*(?:\{|\(|=(?![=>]))")


def declarative_outline(source: Source) -> list[str]:
    """The outline a declarative file actually has (3.2.0).

    `outline()` recognises only code declarations, so before this a CSS or
    HTML file produced *no* map at all — the map phase skipped it, the
    related phase had nothing to emit for it, and `ctx query --lean` spent
    none of its map budget looking at it. Each shape here is the line a
    person scanning the file would read: an HTML tag carrying its id or
    classes, a CSS selector, an XML element, a Gradle block header.
    """
    lines: list[str] = []
    suffix = Path(source.path).suffix.lower()
    for number, line in enumerate(source.lines, start=1):
        stripped = line.strip()
        if not stripped:
            continue
        if suffix in (".html", ".htm"):
            match = HTML_TAG_RE.search(line)
            if not match:
                continue
            id_match = HTML_ID_RE.search(line)
            class_match = HTML_CLASS_RE.search(line)
            label = match.group(1).lower()
            if id_match:
                label += f"#{id_match.group(1)}"
            if class_match:
                label += "." + ".".join(class_match.group(1).split())
            lines.append(f"{number}: <{label}>")
        elif suffix == ".css":
            match = CSS_SELECTOR_RE.match(stripped)
            if match and match.group(1).strip():
                lines.append(f"{number}: {match.group(1).strip()[:120]}")
        elif suffix == ".xml":
            match = XML_TAG_RE.search(line)
            if match:
                name = match.group(1)
                if ":" in name:
                    name = name.rsplit(":", 1)[-1]
                lines.append(f"{number}: <{name}>")
        elif suffix in (".gradle", ".kts"):
            match = GRADLE_BLOCK_RE.match(line)
            if match and match.group(1) not in ("if", "else", "return", "throw"):
                lines.append(f"{number}: {match.group(1)}")
        if len(lines) >= MAX_OUTLINE_LINES:
            break
    return lines


def outline(source: Source) -> list[str]:
    if Path(source.path).suffix.lower() in DECLARATIVE_EXT:
        return declarative_outline(source)
    lines: list[str] = []
    for number, line in enumerate(source.lines, start=1):
        if declaration_name(line):
            lines.append(f"{number}: {line.strip()[:120]}")
            if len(lines) >= MAX_OUTLINE_LINES:
                break
    return lines


def hit_lines(source: Source, words: list[str]) -> list[int]:
    hits: list[int] = []
    for index, low_line in enumerate(source.lowered):
        if any(word in low_line for word in words):
            hits.append(index)
    return hits


def best_hit_lines(source: Source, words: list[str], limit: int = 2) -> list[int]:
    """The most informative lines, not the first ones.

    A line carrying three query words says more about the answer than a line
    carrying one, and a declaration line more than a mention. Deterministic:
    ties fall back to the earlier line.
    """
    scored: list[tuple[int, int, int]] = []
    for index, low_line in enumerate(source.lowered):
        distinct = sum(1 for word in words if word in low_line)
        if not distinct:
            continue
        bonus = 2 if declaration_name(source.lines[index]) else 0
        scored.append((distinct + bonus, -index, index))
    scored.sort(reverse=True)
    return [index for _score, _neg, index in scored[:limit]]


@lru_cache(maxsize=32)
def python_blocks(text: str) -> tuple[tuple[int, int], ...] | None:
    """Line spans (0-based, end exclusive) of every Python def and class.

    Cached because the same file is queried for several hits per question, and
    parsing it once is the difference between AST bounds costing milliseconds
    and costing tens of milliseconds per query. Returns None when the file does
    not parse, so a valid file with no block around the hit is not confused with
    an unparseable one.
    """
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    spans: list[tuple[int, int]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        end = getattr(node, "end_lineno", None)
        if end is not None:
            spans.append((node.lineno - 1, end))
    return tuple(spans)


def python_block_bounds(text: str, hit: int) -> tuple[int, int] | None:
    """The innermost Python def/class whose line span contains `hit` (0-based).

    AST line bounds are exact: a short function ends at its last statement
    instead of the old fixed hit+8 window dragging in the next declaration.
    Returns None when the file does not parse or `hit` is not in a def/class.
    """
    blocks = python_blocks(text)
    if not blocks:
        return None
    best: tuple[int, int] | None = None
    for start, end in blocks:
        if start <= hit < end and (best is None or end - start < best[1] - best[0]):
            best = (start, end)
    return best


def indented_block_end(lines: list[str], start: int, hit: int) -> int | None:
    """End (exclusive) of the block declared at `start`, found by indentation.

    Scans forward from the hit to the first non-blank line at or below the
    declaration's indentation. A closing brace or bracket belongs to the block;
    any other line at that level starts the next declaration. Trailing blank
    lines are trimmed. Returns None when there is no such boundary (for example
    the block runs to the end of the file).
    """
    if not (0 <= start < len(lines)):
        return None
    first = lines[start]
    base = len(first) - len(first.lstrip())
    end: int | None = None
    for index in range(max(hit, start) + 1, len(lines)):
        line = lines[index]
        stripped = line.strip()
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip())
        if indent > base:
            continue
        end = index + 1 if stripped[0] in "})]" else index
        break
    if end is None:
        return None
    while end - 1 > hit and not lines[end - 1].strip():
        end -= 1
    return end


def declaration_encloses(lines: list[str], start: int, hit: int) -> bool:
    """True when the declaration on line `start` still covers `hit`.

    Local `const` lines are declarations too, so the nearest declaration before
    a hit is not always the one that encloses it.
    """
    if start == hit:
        return True
    line = lines[start]
    base = len(line) - len(line.lstrip())
    for index in range(start + 1, hit + 1):
        stripped = lines[index].strip()
        if not stripped:
            continue
        indent = len(lines[index]) - len(lines[index].lstrip())
        if indent > base:
            continue
        if stripped == "{":
            # Allman style puts the opening brace on its own line.
            continue
        if stripped[0] in "})]":
            return index == hit
        return False
    return True


def enclosing_declaration(lines: list[str], hit: int) -> int | None:
    """Nearest declaration before `hit` whose block still contains `hit`."""
    for index in range(min(hit, len(lines) - 1), -1, -1):
        if declaration_name(lines[index]) and declaration_encloses(lines, index, hit):
            return index
    return None


def block_bounds(lines: list[str], hit: int, path: str = "") -> tuple[int, int]:
    """The function or block containing `hit`, from its declaration down past it.

    Intelligence-first: a fixed +-4 window cuts the answer off whenever the
    question is about what a function *does* rather than which line matches.
    The end is the block's real end: AST line bounds for Python, indentation
    for other languages, and the old hit+8 window as the fallback when neither
    is available. The MAX_BODY_LINES cap still applies to the result.
    Takes the already-split lines so callers that hold a `Source` do not split the
    whole file again for every hit.
    """
    start: int | None = None
    end: int | None = None
    suffix = Path(path).suffix.lower() if path else ""
    if suffix == ".py":
        text = "\n".join(lines)
        blocks = python_blocks(text)
        if blocks is not None:
            # Valid Python: AST bounds are exact. A hit outside every def/class
            # has no enclosing block, so use the fallback window instead of a
            # declaration from earlier in the file.
            bounds = python_block_bounds(text, hit)
            if bounds is not None:
                start, end = bounds
        else:
            start = enclosing_declaration(lines, hit)
    else:
        start = enclosing_declaration(lines, hit)
    if start is None:
        start = max(0, hit - 6)
    if end is None:
        end = indented_block_end(lines, start, hit)
    if end is None:
        end = min(len(lines), max(hit + 8, start + 8))
    if end - start > MAX_BODY_LINES:
        # Never cut the matched line out of its own block. Capping from the
        # declaration alone drops the hit whenever it sits deep in a long
        # function, which is exactly when the block was worth including.
        start = max(start, hit - MAX_BODY_LINES // 2)
        end = min(end, start + MAX_BODY_LINES)
    return start, end


def enclosing_block(text: str, hit: int, path: str = "") -> tuple[int, int]:
    """`block_bounds` for a caller holding text rather than a `Source`."""
    return block_bounds(text.splitlines(), hit, path)


LINE_CAP = 240
ELLIPSIS = "…"


def clip_line(line: str, words: list[str] = ()) -> str:
    """One line, shortened to LINE_CAP characters *around the query*, not at its head.

    2.23.0's own `next` found this and nothing else could have. Nine hard misses,
    seven of them reported as "line emitted, but the needle sits past its
    200-character cut": the blocks were correct, and the line cap was discarding
    the word. The lines in question are single-paragraph markdown and long prompt
    strings, so the answer sat at column 300 of a line whose first 200 characters
    are kept. Keeping the head of a long line is the wrong end to keep.
    """
    if len(line) <= LINE_CAP:
        return line
    lowered = line.lower()
    at = -1
    for word in words:
        index = lowered.find(word)
        if index >= 0 and (at < 0 or index < at):
            at = index
    if at < 0:
        return line[: LINE_CAP - 1] + ELLIPSIS
    start = max(0, at - LINE_CAP // 3)
    end = min(len(line), start + LINE_CAP)
    start = max(0, end - LINE_CAP)
    piece = line[start:end]
    if start:
        piece = ELLIPSIS + piece
    if end < len(line):
        piece = piece + ELLIPSIS
    return piece


def numbered_lines(
    lines: list[str], start: int, end: int, words: list[str] = ()
) -> str:
    return "\n".join(
        f"{start + i + 1}: {clip_line(line, words)}"
        for i, line in enumerate(lines[start:end])
    )


def rank(
    files: list[Source], words: list[str], phrase: str = ""
) -> list[tuple[float, Source]]:
    """Score by evidence the answer is here, not by how cheap the file is.

    - lookup: the query is one identifier and the file contains it verbatim (a tier,
      above everything else)
    - exact phrase: the whole query string appears verbatim (strongest signal)
    - symbol match: a query word is part of an identifier somewhere in the file
    - co-occurrence: two distinct query words on one line (the relation asked about)
    - raw hits: how often the words appear at all
    Length damping stays as a weak prior: a huge file mentioning a word once is
    usually not the answer.

    The phrase boost exists because diagnosis showed missed answers sitting at a
    median rank of 40: their files matched the *parts* of an identifier but were
    outscored by files full of generic occurrences of one part.
    """
    phrase_low = (phrase or "").strip().lower()
    if not words and (len(phrase_low) <= 1 or phrase_low in STOPWORDS
                      or phrase_low in SHORT_STOPWORDS):
        return []
    use_phrase = len(phrase_low) > 1
    # A query that is a single identifier is a lookup, not a topic. Any file that
    # contains that exact identifier outranks every file that merely contains its
    # parts, whatever the part counts say. 2.24.0 ranked three needles that live in
    # exactly one file at 13, 37 and 130 for this reason: `maxMb` and
    # `ensureApiKeysBaseUrlColumn` split into common words, and a file mentioning
    # `max` forty times outscored the one file holding the answer. A x3 multiplier
    # cannot beat a hundred partial hits; a tier can. The match is bounded so
    # `auth` does not match inside `author`, and it applies to 2-3 character
    # identifiers (`api`, `db`) as well: the boundary makes them safe.
    lookup = (
        bool(phrase_low)
        and len(phrase_low) > 1
        and not any(character.isspace() for character in phrase_low)
    )
    phrase_re = None
    if use_phrase and re.fullmatch(r"[a-z_$][a-z0-9_$]*", phrase_low):
        phrase_re = re.compile(
            r"(?<![a-z0-9_$])" + re.escape(phrase_low) + r"(?![a-z0-9_$])"
        )
    word_roots = {word: stem(word) for word in words}
    scored: list[tuple[float, bool, Source]] = []
    for source in files:
        if phrase_re is not None:
            has_phrase = phrase_re.search(source.low) is not None
        else:
            has_phrase = use_phrase and phrase_low in source.low
        matched = any(word in source.low for word in words)
        if not has_phrase and not matched:
            continue
        hits = 0
        co_occur = 0
        for low_line in source.lowered:
            present = sum(1 for word in words if word in low_line)
            roots = len({word_roots[word] for word in words if word in low_line})
            if present:
                hits += present
                if roots >= 2:
                    co_occur += 1
        symbol_hits = sum(1 for word in words if word in source.symbols)
        score = (hits + 4 * symbol_hits + 3 * co_occur) / (1.0 + len(source.text) / 4000.0)
        if has_phrase and not lookup:
            # A sentence that happens to appear verbatim is strong but not decisive.
            score *= 3.0
        scored.append((score, has_phrase, source))
    scored.sort(key=lambda item: (not item[1], -item[0], item[2].path))
    return [(score, source) for score, _has_phrase, source in scored]


def declared_symbols(source: Source, limit: int = 6) -> list[str]:
    """Names this file declares, lowercased, longest first.

    Longest first because `refresh_token` is a better search key than `get`.
    """
    names: list[str] = []
    for line in source.lines:
        name = declaration_name(line)
        if not name:
            continue
        lowered = name.lower()
        if len(lowered) > 3 and lowered not in names:
            names.append(lowered)
    names.sort(key=len, reverse=True)
    return names[:limit]


@dataclass
class Corpus:
    """The files once, and every index over them, built once.

    These indexes used to be rebuilt into local names inside the phase that
    wanted one, and `index = stem_index(files)` in the import phase overwrote the
    symbol index that the call-site phase was about to use. That phase therefore
    searched file stems for symbol names and emitted nothing at all, for every
    query, from the moment it was written. One owner removes the possibility.
    """

    files: list[Source]
    by_path: dict[str, Source] = field(default_factory=dict)
    by_stem: dict[str, str] = field(default_factory=dict)
    by_ident: dict[str, list[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for source in self.files:
            self.by_path.setdefault(source.path, source)
            for ident in source.identifiers:
                self.by_ident.setdefault(ident, []).append(source.path)
        self.by_stem = stem_index(self.files)

    def paths_with(self, name: str) -> list[str]:
        """Files containing this exact identifier, unsplit.

        A declaration is snake_case or camelCase while `Source.symbols` holds its
        parts, so looking `refresh_token` up by whole name in a parts index misses
        however correct that index is — the second reason the call-site phase was
        empty. This is the index that can answer it.
        """
        return self.by_ident.get(name, [])


SMALL_FILE_LINES = 60
# Narrower views of the same hit, tried in order when the better one will not fit.
SHRINK_SPANS = (24, 14, 8, 4)


def candidate_ranges(source: Source, hit: int) -> list[tuple[int, int]]:
    """Ranges for one hit, best first: the whole small file, its block, windows.

    A block that did not fit the remaining budget used to be discarded outright,
    so the last few hundred tokens of every query bought nothing at all — the
    policy spent ~2,900 of 4,000 and stopped. Each alternative after the first is
    strictly narrower, so falling through can only add coverage the refusal
    threw away, never displace coverage that already fit.
    """
    total = len(source.lines)
    ranges: list[tuple[int, int]] = []
    if total <= SMALL_FILE_LINES:
        ranges.append((0, total))
    start, end = block_bounds(source.lines, hit, source.path)
    if (start, end) not in ranges:
        ranges.append((start, end))
    for span in SHRINK_SPANS:
        if span >= end - start:
            continue
        low = max(0, min(hit - span // 2, total - span))
        high = min(total, low + span)
        if low <= hit < high and (low, high) not in ranges:
            ranges.append((low, high))
    return ranges


PHASES = ("body", "excerpt", "map", "related", "call", "twohop")


@dataclass
class Chunk:
    """One range chosen for the context, before it becomes text.

    Selection and rendering used to be the same expression, which made three
    things impossible at once: saying what a phase contributed, saying whether a
    missed line was inside an emitted range, and charging for the label the model
    actually reads.
    """

    path: str
    start: int
    end: int
    kind: str
    label: str
    text: str


def make_chunk(
    source: Source, start: int, end: int, kind: str, words: list[str] = ()
) -> Chunk:
    label = f"{source.path}:{start + 1}-{end} ({kind})"
    return Chunk(
        source.path, start, end, kind, label,
        numbered_lines(source.lines, start, end, words),
    )


def outline_chunk(source: Source, label: str) -> Chunk | None:
    block = "\n".join(outline(source))
    if not block:
        return None
    return Chunk(source.path, 0, 0, "map", label, block)


def plan_context(
    corpus: Corpus,
    words: list[str],
    budget: int,
    expand: bool = True,
    phrase: str = "",
    phases: set[str] | None = None,
) -> list[Chunk]:
    """Choose ranges under the budget. Rendering happens afterwards, in one place.

    Phases run in a fixed order because the order is the objective: the answer's
    own blocks, then every other ranked match, then the map, then one hop out,
    then callers, then two hops. `phases` makes any of them removable, which is
    what lets a version be blamed on one phase instead of on the whole policy.
    """
    active = set(PHASES) if phases is None else set(phases) & set(PHASES)
    if not expand:
        active -= {"related", "call", "twohop"}
    ranked = rank(corpus.files, words, phrase)
    if not ranked or not active:
        return []

    budget_chars = budget * 4
    chars = 0
    chunks: list[Chunk] = []
    ranges: set[tuple[str, int, int]] = set()
    mapped: set[str] = set()
    seen_text: set[str] = set()
    seen_path_text: set[tuple[str, str]] = set()

    def total_chars() -> int:
        count = max(1, len(chunks))
        return chars + 2 * (count - 1) + len(f"# context ({count} chunks)\n")

    def spent() -> int:
        return total_chars() // 4

    def contains_known(path: str, start: int, end: int) -> bool:
        """True when this range is nested in, or wraps, one already emitted.

        Partially overlapping functions of one file are allowed; a block that
        merely repeats a range already in the context is not.
        """
        for name, low, high in ranges:
            if name != path:
                continue
            if (low <= start and end <= high) or (start <= low and high <= end):
                return True
        return False

    def take(chunk: Chunk) -> bool:
        """Gate on the exact rendered size, never on a per-block estimate.

        2.23.0 reserved a flat 24 tokens for the header and charged each block with
        its own floored token count. Floors lose up to one token per block and the
        "\\n\\n" separators between blocks were never counted at all, so a context of
        ~30 small blocks overshot by ~30 tokens: the bench reported 15 of 100
        queries over budget, and because `intelligence` then failed its own budget
        check the "best within budget" line picked `read_all` — a 1.9M-token dump.
        Counting characters and converting once, against the same expression
        `render_context` uses, cannot drift.
        """
        nonlocal chars
        stripped = chunk.text.strip()
        if not stripped:
            return False
        key = (chunk.path, stripped)
        if key in seen_path_text:
            return False
        if chunk.kind != "map" and stripped in seen_text:
            return False
        extra = len(f"### {chunk.label}\n") + len(chunk.text)
        count = len(chunks) + 1
        if chars + extra + 2 * (count - 1) + len(f"# context ({count} chunks)\n") > budget_chars:
            return False
        chunks.append(chunk)
        seen_path_text.add(key)
        if chunk.kind != "map":
            seen_text.add(stripped)
        chars += extra
        return True

    def too_big(source: Source, start: int, end: int) -> bool:
        """True only when the range provably cannot fit; a cheap pre-check.

        The floor ignores the label and the line-number gutter, so it is a genuine
        lower bound: it can only skip a range that `take` would have refused anyway.
        """
        span = source.lines[start:end]
        if not span:
            return True
        floor = sum(1 + min(len(line), LINE_CAP) for line in span)
        return (chars + floor) // 4 > budget

    def emit(source: Source, hit: int, kind: str) -> bool:
        """The best range for this hit that the remaining budget can pay for."""
        for start, end in candidate_ranges(source, hit):
            if too_big(source, start, end):
                continue
            if contains_known(source.path, start, end):
                continue
            if take(make_chunk(source, start, end, kind, words)):
                ranges.add((source.path, start, end))
                return True
        return False

    def emit_outline(source: Source, label: str) -> bool:
        if source.path in mapped:
            return False
        chunk = outline_chunk(source, label)
        if chunk is None or not take(chunk):
            return False
        mapped.add(source.path)
        return True

    # Phase 1 — the answer itself: the best matches of the files that ranked first.
    # 2.18.0's diagnose found the remaining misses inside the top 10, so the top of
    # the list is where coverage is bought rather than further down it.
    if "body" in active:
        for position, (_score, source) in enumerate(ranked[:3]):
            limit = 4 if position == 0 else 3
            for hit in best_hit_lines(source, words, limit):
                emit(source, hit, "body")

    # Phase 2 — every other ranked match, spending the budget rather than stopping
    # at an arbitrary rank. The ranking had already found the file; refusing to
    # emit it was the measured failure ("ranked but not emitted").
    if "excerpt" in active:
        reserve = int(budget * 0.15)
        for position, (_score, source) in enumerate(ranked[3:], start=4):
            if spent() > budget - reserve:
                break
            per_file = 3 if position <= 10 else 1
            for hit in best_hit_lines(source, words, per_file):
                emit(source, hit, "excerpt")

    # Phase 3 — the map: signatures, so the model knows what else exists. Every
    # ranked file is tried: an outline is small, so a later one can still fit after
    # an earlier one did not, and cutting the loop short would drop that coverage.
    if "map" in active:
        for _score, source in ranked:
            emit_outline(source, source.path)

    # Phase 4 — one hop out: what the top file imports. Often where the
    # definition lives, and cheap because it is outlines only.
    if "related" in active:
        for _score, source in ranked[:2]:
            for target in related(source, corpus.by_stem)[:4]:
                other = corpus.by_path.get(target)
                if other:
                    emit_outline(other, f"{target} (related to {source.path})")

    # Phase 5 — who calls what was found. The definition says how; the caller says
    # when and why. This phase emitted nothing at all before 2.23.0, for two
    # separate reasons: the import phase overwrote the symbol index with the stem
    # index, and a declared name was looked up whole in an index keyed by its
    # split parts. Both are regression-tested in `selftest`.
    if "call" in active:
        symbols: list[str] = []
        for _score, source in ranked[:2]:
            for name in declared_symbols(source):
                if name not in symbols:
                    symbols.append(name)
        included = {source.path for _score, source in ranked[:3]}
        made = 0
        for symbol in symbols:
            for path in corpus.paths_with(symbol):
                if path in included:
                    continue
                other = corpus.by_path.get(path)
                if other is None:
                    continue
                hits = hit_lines(other, [symbol])[:1]
                if not hits:
                    continue
                if emit(other, hits[0], "call"):
                    included.add(path)
                    made += 1
                if made >= 4:
                    break
            if made >= 4:
                break

    # Phase 6 — only if the budget is still mostly unspent, go one hop further.
    # Cheap-in, high-signal-out, and never at the expense of phases 1-5.
    if "twohop" in active and spent() < int(budget * 0.6):
        for _score, source in ranked[:1]:
            for first in related(source, corpus.by_stem)[:3]:
                middle = corpus.by_path.get(first)
                if middle is None:
                    continue
                for second in related(middle, corpus.by_stem)[:2]:
                    other = corpus.by_path.get(second)
                    if other is None or other.path == source.path:
                        continue
                    emit_outline(other, f"{second} (two hops from {source.path})")

    return chunks


def render_context(chunks: list[Chunk]) -> tuple[str, int]:
    """Text and its exact cost.

    This is the expression the budget gate in `plan_context` mirrors, character
    for character: the header, every label, every line-number gutter and the
    "\\n\\n" between blocks. If the two ever diverge, a policy reports a number it
    did not emit, which is the defect 2.23.0 shipped.
    """
    body = "\n\n".join(f"### {chunk.label}\n{chunk.text}" for chunk in chunks)
    header = f"# context ({len(chunks)} chunks)\n"
    text = header + body
    return text, tokens(text)


def build_context(
    corpus: Corpus,
    words: list[str],
    budget: int,
    expand: bool = True,
    phrase: str = "",
    phases: set[str] | None = None,
):
    """Intelligence first, then cost. Returns (text, tokens_used, chunks)."""
    chunks = plan_context(corpus, words, budget, expand, phrase, phases)
    if not chunks:
        return "", 0, 0
    text, used = render_context(chunks)
    return text, used, len(chunks)


def build_context_lean(
    corpus: Corpus, words: list[str], budget: int, phrase: str = "",
    phases: set[str] | None = None,
):
    """Token-first baseline: map within 40% of the budget, then short windows.

    Charged in characters against the exact rendered size, the same way
    `build_context` is. The previous version charged floored per-block token
    counts against `budget - 24` and reported 6 of 100 hard queries over budget;
    a baseline that overshoots is not a baseline.

    3.4.0 — `phases` works here too, instead of being accepted and ignored. The
    lean policy only has two phases of its own: `map` (outlines) and `excerpt`
    (the short windows). Naming any other phase with `--lean` removes nothing
    it uses, and removing both returns the empty context the other phases do.
    """
    active = set(PHASES) if phases is None else set(phases) & set(PHASES)
    ranked = rank(corpus.files, words, phrase)
    map_limit = max(1, int(budget * 0.4)) * 4
    budget_chars = budget * 4
    chunks: list[tuple[str, str]] = []
    chars = 0

    def take(label: str, text: str, limit: int) -> bool:
        nonlocal chars
        extra = len(f"### {label}\n") + len(text)
        count = len(chunks) + 1
        total = chars + extra + 2 * (count - 1) + len(f"# context ({count} chunks)\n")
        if total > limit:
            return False
        chunks.append((label, text))
        chars += extra
        return True

    if "map" in active:
        for _score, source in ranked:
            block = "\n".join(outline(source))
            if not block:
                continue
            # `take` checks the exact rendered size, header and separators
            # included, against the 40% map share.
            take(source.path, block, map_limit)

    if "excerpt" in active:
        for _score, source in ranked:
            hits = hit_lines(source, words)[:1]
            if not hits:
                continue
            start = max(0, hits[0] - 4)
            end = min(len(source.lines), hits[0] + 5)
            take(
                f"{source.path} (excerpt)",
                numbered_lines(source.lines, start, end, words),
                budget_chars,
            )

    if not chunks:
        return "", 0, 0
    body = "\n\n".join(f"### {label}\n{text}" for label, text in chunks)
    header = f"# context ({len(chunks)} chunks)\n"
    return header + body, tokens(header + body), len(chunks)


def recall_of(context: str, needles: list[str]) -> float:
    if not needles:
        return 0.0
    low = context.lower()
    return sum(1 for needle in needles if needle.lower() in low) / len(needles)


def complete_of(context: str, needles: list[str]) -> bool:
    """True only when every required fact is present.

    The metric that measures intelligence rather than coverage. A question needing
    three facts that receives two scores 0.67 recall and is still unanswerable —
    the answer is wrong, not two-thirds right. Recall says how much of the evidence
    arrived; complete says whether the context can answer the question at all, and
    the objective is about the second one. A model given a partial context will
    either refuse or invent the missing part, and inventing is worse.
    """
    if not needles:
        return False
    low = context.lower()
    return all(needle.lower() in low for needle in needles)


def wilson(successes: float, total: int, z: float = 1.96) -> tuple[float, float]:
    """The 95% interval for a proportion, so a one-query change is not called a gain.

    At 100 queries each one is worth exactly 0.010 recall, and this project has
    twice described a single query as a result. The interval says how much of a
    difference the sample cannot distinguish; the lower bound is the number that
    deserves to be quoted.
    """
    if total <= 0:
        return 0.0, 0.0
    p = successes / total
    denominator = 1.0 + z * z / total
    centre = (p + z * z / (2.0 * total)) / denominator
    spread = z * math.sqrt(p * (1.0 - p) / total + z * z / (4.0 * total * total))
    margin = spread / denominator
    return max(0.0, centre - margin), min(1.0, centre + margin)


def brackets(interval: tuple[float, float], value: float, slack: float = 1e-6) -> bool:
    """True when an interval contains the value it is meant to describe.

    The invariant 2.26.0's bug broke: recall 0.940 was printed beside the interval
    (0.002-0.054), and nothing complained because the bracket looked like a
    bracket. A statistic attached to a caller nobody verified is exactly the
    defect that survives versions, so the check lives at both ends — in the
    selftest, and in the bench that prints it.
    """
    return interval[0] - slack <= value <= interval[1] + slack


def auto_queries(
    files: list[Source], count: int, seed: int = 0, rare: int = 2, code_only: bool = False
) -> list[dict]:
    """Questions built from identifiers that appear in at most `rare` files.

    rare=1 is the hard case and the realistic one: a fact that exists in exactly
    one place. rare=2 is easier, because a second mention is a second chance.

    `code_only` skips prose when *choosing* the identifier, not when searching.
    A word that appears once in a translated README qualifies as a rare
    identifier and is not a fact anyone would query a codebase for; 5 of the 10
    remaining misses were exactly that. The corpus still contains those files, so
    a real question about them is still answerable — only the generated questions
    get narrower. Reported alongside the default rate rather than replacing it,
    because quietly dropping hard cases is how a benchmark flatters itself.
    """
    where: dict[str, set[str]] = {}
    for source in files:
        if code_only and Path(source.path).suffix.lower() in PROSE_EXT:
            continue
        for ident in set(IDENT_RE.findall(source.text)):
            where.setdefault(ident, set()).add(source.path)
    candidates = sorted(
        ident for ident, paths in where.items()
        if len(paths) <= rare and ident.lower() not in STOPWORDS
        and ident.lower() not in CODE_KEYWORDS
    )
    if not candidates:
        return []
    random.Random(seed).shuffle(candidates)
    return [{"question": ident, "needles": [ident]} for ident in candidates[:count]]


def docstring_of(lines: list[str], start: int) -> list[str]:
    """The opening lines of a Python docstring that begins at `start`, or [].

    A docstring is where most code says what a declaration is for, so it is the
    most honest source of a description question. Only the first 12 lines are
    read: the point is the summary sentence, not the whole contract.
    """
    if start >= len(lines):
        return []
    first = lines[start].strip()
    quote = first[:3]
    if quote not in ('"""', "'''"):
        return []
    rest = first[3:]
    if quote in rest:
        summary = rest.split(quote, 1)[0].strip()
        return [summary] if summary else []
    parts = [rest]
    for line in lines[start + 1:start + 13]:
        if quote in line:
            parts.append(line.split(quote, 1)[0])
            break
        parts.append(line)
    text = " ".join(part.strip() for part in parts).strip()
    return [text] if text else []


def describe_queries(
    files: list[Source], count: int, seed: int = 0, rare: int = 2,
    code_only: bool = False,
) -> list[dict]:
    """Questions asked in prose: the comment above a declaration, answered by it.

    A lookup benchmark asks for an identifier that appears in the question, so
    the retrieval ladder never has to read meaning. These questions do not name
    the symbol: the comment says what the thing does, and the answer is the
    declaration it sits on. `needles` stays the symbol, so the existing scorer
    grades them without a second definition of success.

    The symbol must be rare enough to be a fact (`rare`), and the comment must
    carry at least four real words, or the question is a keyword in disguise.
    """
    where: dict[str, set[str]] = {}
    for source in files:
        if code_only and Path(source.path).suffix.lower() in PROSE_EXT:
            continue
        for ident in set(IDENT_RE.findall(source.text)):
            where.setdefault(ident, set()).add(source.path)

    found: dict[str, dict] = {}
    for source in files:
        if code_only and Path(source.path).suffix.lower() in PROSE_EXT:
            continue
        lines = source.lines
        for index, line in enumerate(lines):
            match = DECL_RE.match(line)
            if not match:
                continue
            name = match.group(1)
            if len(name) < 4 or name.lower() in STOPWORDS or name.lower() in CODE_KEYWORDS:
                continue
            if len(where.get(name, ())) > rare:
                continue
            comment: list[str] = []
            above = index - 1
            while above >= 0:
                part = COMMENT_RE.match(lines[above].strip())
                if not part:
                    break
                comment.insert(0, part.group(1).strip())
                above -= 1
            if not comment and index + 1 < len(lines):
                comment = docstring_of(lines, index + 1)
            if not comment:
                continue
            prose = " ".join(comment).strip()
            if name.lower() in prose.lower():
                # The description names the symbol, so the question would be a
                # lookup wearing prose. Skip it rather than measure the wrong thing.
                continue
            words = [
                word for word in re.findall(r"[A-Za-z]{3,}", prose)
                if word.lower() not in STOPWORDS
            ]
            if len(words) < 4:
                continue
            found.setdefault(name, {"question": prose, "needles": [name]})
    ordered = sorted(found.values(), key=lambda item: item["needles"][0])
    random.Random(seed).shuffle(ordered)
    return ordered[:count]


def mixed_queries(
    files: list[Source], count: int, seed: int = 0, rare: int = 2,
    code_only: bool = False,
) -> list[dict]:
    """Half identifier lookups, half description questions, alternating.

    Two query kinds in one run, because a benchmark made of one kind measures
    one kind of reading. The identifier half keeps the old numbers comparable;
    the description half says whether ranking reads meaning or only names.
    """
    lookups = auto_queries(files, count, seed, rare, code_only=code_only)
    described = describe_queries(files, count, seed, rare, code_only=code_only)
    out: list[dict] = []
    for i in range(count):
        if i < len(lookups):
            out.append(lookups[i])
        if i < len(described):
            out.append(described[i])
    return out[:count]


def load_rc(root: Path) -> dict[str, str]:
    """`.ctxrc` in the scan root: key=value, one per line, # comments.

    Only two keys are honoured. A project that wants a bigger default budget can
    say so once instead of on every invocation.
    """
    path = root / ".ctxrc"
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            text = line.strip()
            if not text or text.startswith("#") or "=" not in text:
                continue
            key, _, value = text.partition("=")
            out[key.strip()] = value.strip()
    except OSError:
        return {}
    return out


def phases_of(spec: str | None) -> set[str] | None:
    """`--phases body,call` -> that set, or None for all of them.

    Naming an unknown phase is an error rather than a silent no-op: a run that
    measures nothing because of a typo is worse than one that refuses to start.
    """
    if not spec:
        return None
    wanted = {part.strip().lower() for part in spec.split(",") if part.strip()}
    if not wanted:
        return None
    unknown = wanted - set(PHASES)
    if unknown:
        raise SystemExit(
            f"unknown phase(s): {', '.join(sorted(unknown))}; "
            f"known: {', '.join(PHASES)}"
        )
    return wanted


def empty_corpus(path: Path | str) -> int:
    """Say why there is nothing to rank, and what to do about it.

    A mistyped path and a repository that has no code yet are different failures,
    and "no source files" distinguished neither. Both exit 1, because no context
    was produced; they differ in what the user should do next. One is a typo. The
    other is a project that has not started, where the retrieval half genuinely
    has nothing to do and the rest of the protocol still applies.
    """
    root = Path(path)
    if not root.exists():
        print(f"ctx: {root} does not exist", file=sys.stderr)
        return 1
    if root.is_file():
        print(f"ctx: {root} is a file, not a directory", file=sys.stderr)
        return 1
    print(
        f"no source files under {root} yet -- nothing to rank.\n"
        "Retrieval starts at rung 1; rung 0 applies now. `ctx plan` lists it.",
        file=sys.stderr,
    )
    return 1


def cmd_map(args) -> int:
    files = load(Path(args.path))
    if not files:
        return empty_corpus(args.path)
    for source in sorted(files, key=lambda f: -len(f.text)):
        print(f"{len(source.text.splitlines()):6d}  {source.path}")
    print(f"\n{len(files)} files", file=sys.stderr)
    return 0


def rc_budget(rc: dict[str, str], fallback: int = 1000) -> int:
    """The budget from `.ctxrc`, or the fallback when it is not a usable integer.

    A typo in `.ctxrc` used to raise `ValueError` and take the command down with a
    traceback. A config file is user input, so a bad value should say what is wrong
    and fall back rather than crash. Reported as issue #1 by JONIMONI09.
    """
    raw = rc.get("budget")
    if raw is None:
        return fallback
    try:
        value = int(raw)
    except ValueError:
        print(f".ctxrc: budget={raw!r} is not an integer; using {fallback}", file=sys.stderr)
        return fallback
    if value <= 0:
        print(f".ctxrc: budget={value} must be positive; using {fallback}", file=sys.stderr)
        return fallback
    return value


def cmd_query(args) -> int:
    corpus = Corpus(load(Path(args.path)))
    files = corpus.files
    if not files:
        return empty_corpus(args.path)
    words = words_of(args.question)
    phases = phases_of(getattr(args, "phases", None))
    if getattr(args, "rank_only", False):
        # The ranking without the content: for an agent that wants to choose its
        # own reads, or a human checking that the question is even landing.
        ranked = rank(files, words, args.question)
        if not ranked:
            print(f"no match for {args.question!r} in {len(files)} files", file=sys.stderr)
            return 0
        for score, source in ranked:
            print(f"{score:8.2f}  {source.path}")
        print(f"\n{len(ranked)} of {len(files)} files matched", file=sys.stderr)
        return 0

    if getattr(args, "explain", False):
        print("rank (score  path)", file=sys.stderr)
        for score, source in rank(files, words, args.question)[:5]:
            print(f"{score:8.2f}  {source.path}", file=sys.stderr)
    started = time.perf_counter()
    rc = load_rc(Path(args.path))
    budget = args.budget if args.budget is not None else rc_budget(rc)
    expand = args.expand
    if rc.get("expand", "").lower() in {"off", "false", "0", "no"}:
        expand = False
    if args.lean:
        body, used, chunks = build_context_lean(
            corpus, words, budget, args.question, phases=phases
        )
    else:
        body, used, chunks = build_context(
            corpus, words, budget, expand=expand, phrase=args.question,
            phases=phases,
        )
    elapsed = (time.perf_counter() - started) * 1000

    if not body.strip():
        if args.json:
            print(json.dumps({
                "question": args.question,
                "words": words,
                "tokens": used,
                "chunks": chunks,
                "ms": round(elapsed, 1),
                "context": "",
            }, indent=2))
        print(
            f"no match for {args.question!r} in {len(files)} files",
            file=sys.stderr,
        )
        return 0

    if args.json:
        print(json.dumps({
            "question": args.question,
            "words": words,
            "tokens": used,
            "chunks": chunks,
            "ms": round(elapsed, 1),
            "context": body,
        }, indent=2))
        return 0

    print(body)
    print(
        f"\n-- {chunks} chunks, ~{used} tokens, {len(files)} files, {elapsed:.0f} ms",
        file=sys.stderr,
    )
    return 0


def cmd_path(args) -> int:
    """Files that mention both symbols, and the lines that connect them.

    The cheapest structural answer there is: if a file mentions A and B, that
    file is where the relationship lives. No graph needed.
    """
    files = load(Path(args.path))
    if not files:
        return empty_corpus(args.path)
    first, second = args.a.lower(), args.b.lower()
    found = 0
    for source in files:
        low = source.text.lower()
        if first not in low or second not in low:
            continue
        lines_a = hit_lines(source, [first])[:1]
        lines_b = hit_lines(source, [second])[:1]
        if not lines_a or not lines_b:
            continue
        found += 1
        print(f"{source.path}")
        print(f"  {args.a}: {lines_a[0] + 1}")
        print(f"  {args.b}: {lines_b[0] + 1}")
    if not found:
        print(f"no file mentions both {args.a!r} and {args.b!r}", file=sys.stderr)
        return 1
    return 0


LADDER = (
    "0. Frame        one line: what would count as the answer",
    "1. Map          grep -rl for the question's keywords; files, not contents",
    "2. Rank         definition hit > usage hit; near > far; small > large",
    "3. Outline      signatures only, to choose a body before reading one",
    "4. Scope        read the enclosing block of the best hit, not a +-4 window",
    "5. Write        small verified units; past ~120 lines you will not re-read it",
    "6. Verify       read back, sweep callers, and run it if it runs",
    "7. Persist      write what you learned into the repo, not just the chat",
)


def cmd_plan(_args) -> int:
    """The ladder as a checklist, for agents with no shell and no install."""
    print("Context Protocol -- objective: intelligence, then tokens, then speed.\n")
    for rung in LADDER:
        print(f"  [ ] {rung}")
    print("\nStop: ~1k tokens per question. Two misses means change rung, not read a third file.")
    print(
        "\nNo files yet? Rungs 0, 5, 6 and 7 apply; 1-4 need something to rank.\n"
        "Write the frame and the acceptance check into the repo, plus a `.ctxrc`,\n"
        "before the first source file -- rung 7, applied to the plan."
    )
    return 0


def queries_from_file(path: Path) -> list[dict]:
    """Queries from JSON, in either of two shapes.

    The harness shape is a list of {question, needles}. The task shape is
    {tasks: [{question, answer}]}, where the answer string is the needle. A file
    of questions with known answers is the only way to measure the thing this
    tool exists for — answering a question — instead of only looking up a symbol.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SystemExit(f"cannot read --queries file {path}: {exc}")
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise SystemExit(f"cannot parse --queries file {path}: {exc}")
    if isinstance(raw, dict):
        items = raw.get("tasks")
        if items is None and any(k in raw for k in ("needles", "answer", "answers")):
            items = [raw]
    else:
        items = raw
    if not isinstance(items, list):
        raise SystemExit(
            f"--queries file {path} must be a list of questions or {{\"tasks\": [...]}}"
        )

    def needle_list(value) -> list[str]:
        if isinstance(value, str):
            return [value] if value else []
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return [str(value)]
        if isinstance(value, (list, tuple)):
            return [
                str(item) for item in value
                if isinstance(item, (str, int, float)) and not isinstance(item, bool)
                and str(item)
            ]
        return []

    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        needles = needle_list(item.get("needles"))
        if not needles:
            needles = needle_list(item.get("answers"))
        if not needles:
            needles = needle_list(item.get("answer"))
        if not needles:
            continue
        question = item.get("question")
        out.append({
            "question": str(question) if question is not None and str(question).strip()
            else needles[0],
            "needles": needles,
        })
    return out


def queries_for(args, files: list[Source]) -> list[dict]:
    """`--queries 100` generates; `--queries tasks.json` reads the file."""
    raw = str(getattr(args, "queries", "25"))
    if raw.isdigit():
        count = int(raw)
        seed = args.seed
        rare = getattr(args, "rare", 2)
        code_only = getattr(args, "code_only", False)
        if getattr(args, "mix", "ident") == "mixed":
            return mixed_queries(files, count, seed, rare, code_only=code_only)
        return auto_queries(files, count, seed, rare, code_only=code_only)
    return queries_from_file(Path(raw))


def missing_facts(context: str, queries: list[dict]) -> list[str]:
    """Every fact a question needed that its context did not carry.

    One entry per fact, in query order. This is the unit of both reports:
    `bench --diagnose` counts these, and `next` names them. Before 3.3.1 `next`
    took one entry per file holding a missing fact, so a name that lives in ten
    files read as ten misses while diagnose counted one — the same run, two
    numbers, and the reviewer has no way to tell which fixes what.
    """
    low = context.lower()
    out: list[str] = []
    for query in queries:
        for needle in query["needles"]:
            if needle.lower() not in low:
                out.append(needle)
    return out


def query_search(query: dict) -> tuple[list[str], str]:
    """The words to rank on and the phrase to match, from a question.

    The question text is what was asked, so it is what retrieval searches;
    `needles` are the facts the answer must contain, not the query. For a
    generated identifier lookup the question is the identifier, so nothing
    changes there. A task-file or description question now searches its own
    words, and the symbol in `needles` scores the result instead of giving the
    search the answer. A question with no searchable words falls back to its
    needles.

    Every fact the question needs is still scored for, not just the first. A
    multi-fact task searches the question and has no single phrase; a
    single-fact task keeps its question as the phrase for the lookup tier.

    One derivation for every caller: bench, diagnose, next and the scorer's
    baseline. Before 3.3.1 diagnose and next kept private copies that searched
    only a multi-fact question's first fact; only bench searched every fact.
    """
    needles = query["needles"]
    question = str(query.get("question") or "").strip()
    search = question or " ".join(needles)
    words: list[str] = []
    for word in words_of(search):
        if word not in words:
            words.append(word)
    if not words:
        # A question with no searchable words carries no evidence; fall back to
        # the facts rather than ranking nothing.
        for needle in needles:
            for word in words_of(needle):
                if word not in words:
                    words.append(word)
        search = needles[0] if len(needles) == 1 else ""
    phrase = search if len(needles) == 1 else ""
    return words, phrase


def bench_rows(
    corpus: Corpus,
    queries: list[dict],
    budget: int,
    phases: set[str] | None = None,
) -> list[tuple[float, float, int, float, str, float]]:
    """One pass at one budget: every policy over every query.

    Extracted from cmd_bench so a sweep and an ablation can call it with other
    budgets and other phase sets. One implementation, many measurements.
    """
    files = corpus.files
    # The whole corpus is the same string for every question, so it is built once.
    # 100 queries were each rebuilding two million tokens of text for a number that
    # cannot change between them.
    whole: list[tuple[str, int]] = []

    def read_all(_words, _phrase):
        if not whole:
            body = "\n\n".join(f"### {s.path}\n{s.text}" for s in files)
            whole.append((body, tokens(body)))
        return whole[0]

    def grep(words, _phrase):
        body = "\n\n".join(
            f"### {s.path}\n{s.text}" for s in files
            if any(word in s.low for word in words)
        )
        return body, tokens(body)

    def lean(words, phrase):
        return build_context_lean(corpus, words, budget, phrase, phases=phases)[:2]

    def intelligence(words, phrase):
        return build_context(
            corpus, words, budget, phrase=phrase, phases=phases
        )[:2]

    policies = {
        "read_all": read_all,
        "grep": grep,
        "lean": lean,
        "intelligence": intelligence,
    }

    rows: list[tuple[float, int, int, float, str, float]] = []
    for name, build in policies.items():
        total_recall = 0.0
        complete = 0
        total_tokens = 0
        over = 0
        started = time.perf_counter()
        for query in queries:
            words, phrase = query_search(query)
            context, used = build(words, phrase)
            total_tokens += used
            if used > budget:
                over += 1
            recall = recall_of(context, query["needles"])
            total_recall += recall
            if recall >= 1.0:
                complete += 1
        elapsed = (time.perf_counter() - started) * 1000
        count = len(queries)
        rows.append((
            total_recall / count, total_tokens / count, over, elapsed / count, name,
            complete / count,
        ))
    return rows


def knee_budget(hits: dict[int, int], budgets: list[int]) -> int:
    """The smallest budget whose hit count equals the best hit count found.

    Same hit count rather than "within the interval", because a one-query
    difference is exactly what the interval says is not a result. The largest
    budget is the reference, so a sweep that never loses a hit returns its own
    smallest member.
    """
    best = hits[max(budgets)]
    return min(b for b in budgets if hits[b] == best)


def report_sweep(
    corpus: Corpus,
    queries: list[dict],
    args,
    phases: set[str] | None,
) -> int:
    """The smallest budget that holds recall, measured rather than guessed.

    The knee is the smallest budget with the same hit count as the largest one.
    Same hit count, not "inside the interval", because a one-query difference is
    exactly what the interval says is not a result.
    """
    budgets: list[int] = []
    for part in str(args.sweep).split(","):
        part = part.strip()
        if not part.isdigit() or int(part) <= 0:
            print(
                f"--sweep expects comma-separated positive integers, got {part!r}",
                file=sys.stderr,
            )
            return 2
        budgets.append(int(part))
    budgets = sorted(set(budgets))
    if not budgets:
        print("--sweep needs at least one budget", file=sys.stderr)
        return 2

    count = len(queries)
    print(f"sweep: {args.path}  files: {len(corpus.files)}  queries: {count}")
    print("a smaller budget wins only if it keeps the same complete count")
    print("\n| budget | recall | complete | tokens | over | lean complete |")
    print("| --- | --- | --- | --- | --- | --- |")

    hits: dict[int, int] = {}
    for budget in budgets:
        by_name = {row[4]: row for row in bench_rows(corpus, queries, budget, phases)}
        intel = by_name["intelligence"]
        # The knee is measured on complete tasks, not fractional recall: a context
        # that carries two of three facts cannot answer the question, so "same hit
        # count" has to mean the same number of fully answerable tasks.
        hits[budget] = round(intel[5] * count)
        over = f"{intel[2]}/{count}" if intel[2] else "-"
        print(
            f"| {budget} | {intel[0]:.3f} | {intel[5]:.3f} | {intel[1]:.0f} | {over} | "
            f"{by_name['lean'][5]:.3f} |"
        )

    largest = max(budgets)
    best = hits[largest]
    knee = knee_budget(hits, budgets)
    print(f"\nmax complete: {best} of {count} at {largest} tokens")
    if knee == largest:
        print(f"knee: {knee} -- no smaller budget in the sweep answered the same tasks")
    else:
        print(
            f"knee: {knee} tokens answer {best} tasks "
            f"({int(knee / largest * 100)}% of {largest})"
        )
    return 0


def cmd_bench(args) -> int:
    corpus = Corpus(load(Path(args.path)))
    files = corpus.files
    if not files:
        return empty_corpus(args.path)
    queries = queries_for(args, files)
    if not queries:
        print("no queries generated", file=sys.stderr)
        return 1
    phases = phases_of(getattr(args, "phases", None))

    if getattr(args, "sweep", None):
        conflicts = []
        for flag, attr in (
            ("--floor", "floor"),
            ("--complete-floor", "complete_floor"),
            ("--json", "json"),
            ("--diagnose", "diagnose"),
            ("--ablate", "ablate"),
        ):
            value = getattr(args, attr, None)
            if value is not None and value is not False:
                conflicts.append(flag)
        if conflicts:
            print(
                f"--sweep cannot be combined with {', '.join(conflicts)}: "
                "a sweep measures each budget in turn, so these apply to no single row",
                file=sys.stderr,
            )
            return 2
        return report_sweep(corpus, queries, args, phases)

    rows = bench_rows(corpus, queries, args.budget, phases)
    json_out = bool(getattr(args, "json", False))

    def say(*parts, **kwargs):
        # With --json stdout is one JSON document; the human report goes to stderr.
        if json_out:
            kwargs.setdefault("file", sys.stderr)
        print(*parts, **kwargs)

    # Only policies that respect the budget can win: a dump that blows it is not
    # comparable, and scoring it as if it fit is how a compression benchmark lies.
    within = [row for row in rows if row[2] == 0] or rows
    within.sort(key=lambda row: (-row[0], row[1], row[3]))
    rows.sort(key=lambda row: (-row[0], row[1], row[3]))

    scope = " (code-only)" if getattr(args, "code_only", False) else ""
    say(f"corpus: {args.path}  files: {len(files)}  queries: {len(queries)}  "
          f"budget: {args.budget}{scope}")
    say("objective: recall first, tokens second, speed third")
    say("tokens is what the policy ACTUALLY emitted; over = it blew the budget")
    say("recall is a proportion of the queries, so its 95% interval follows it:")
    say("a one-query difference sits inside that bracket and is not a result\n")
    say("| policy | recall | complete | tokens | over | ms |")
    say("| --- | --- | --- | --- | --- | --- |")

    misreported = 0
    for mean_recall, mean_tokens, over, mean_ms, name, complete in rows:
        flag = f"{over}/{len(queries)}" if over else "-"
        # `mean_recall` is a proportion; `wilson` wants a count of successes and
        # divides by the total itself. Passing the proportion made it divide by
        # 100 twice, so every row printed an interval centred near 0.009 — the
        # same (0.002-0.054) for recall 1.000 and 0.940 — which silently disabled
        # the guard against calling one query a result.
        low, high = wilson(round(mean_recall * len(queries)), len(queries))
        if not brackets((low, high), mean_recall):
            say(
                f"BUG: {name} recall {mean_recall:.3f} falls outside its own "
                f"interval {low:.3f}-{high:.3f}",
                file=sys.stderr,
            )
            misreported += 1
        say(
            f"| {name} | {mean_recall:.3f} ({low:.3f}-{high:.3f}) | "
            f"{complete:.3f} | {mean_tokens:.0f} | {flag} | {mean_ms:.1f} |"
        )

    # A table whose statistics do not describe their own values is not a result.
    # Refusing to summarise it is the only honest response, and it fails the job
    # rather than leaving the numbers on the page to be quoted later.
    if misreported:
        say(f"\n{misreported} row(s) reported an interval that excludes their recall",
              file=sys.stderr)
        return 1

    say(f"\nbest within budget (recall, then tokens, then ms): {within[0][4]}")

    by_name = {row[4]: row for row in rows}
    if "intelligence" in by_name and "lean" in by_name:
        ai = by_name["intelligence"]
        ln = by_name["lean"]
        say(
            f"intelligence vs lean: recall {ai[0] - ln[0]:+.3f}, "
            f"tokens {ai[1] - ln[1]:+.0f}"
        )
        if ai[0] <= ln[0] and ai[1] >= ln[1]:
            say("lean wins on both -- intelligence-first is paying for nothing here")

    if getattr(args, "ablate", False):
        # Which phases earn their tokens? Remove each one and re-measure. A phase
        # whose removal costs nothing is charging the budget for itself.
        base = next(row for row in rows if row[4] == "intelligence")
        active = phases if phases is not None else set(PHASES)
        say("\nablation (intelligence, one phase removed)")
        say("| removed | recall | tokens | d recall | d tokens |")
        say("| --- | --- | --- | --- | --- |")
        for phase in PHASES:
            if phase not in active:
                continue
            sub = set(active) - {phase}
            if not sub:
                continue
            sub_rows = bench_rows(corpus, queries, args.budget, sub)
            intel = next(row for row in sub_rows if row[4] == "intelligence")
            say(
                f"| {phase} | {intel[0]:.3f} | {intel[1]:.0f} | "
                f"{intel[0] - base[0]:+.3f} | {intel[1] - base[1]:+.0f} |"
            )

    if getattr(args, "diagnose", False):
        # Where do the misses come from? A needle whose file was never ranked is a
        # ranking problem; one whose file ranked but whose content never reached
        # the context is a budget or phase-order problem. Different fixes, so they
        # are counted apart instead of guessed at.
        missed = 0
        not_ranked = 0
        not_emitted = 0
        missing_file = 0
        positions: list[int] = []
        for query in queries:
            words, phrase = query_search(query)
            # The same engine and the same test `bench_rows` grades on, so this
            # classification cannot describe a different context than the table
            # printed above it.
            context = build_context(
                corpus, words, args.budget, phrase=phrase, phases=phases
            )[0]
            # The unit `next` lists, and the only test in the codebase for whether
            # a fact arrived. One function, so the number that classifies and the
            # number that names a fix cannot disagree again.
            for needle in missing_facts(context, [query]):
                missed += 1
                holders = [s.path for s in files if needle.lower() in s.low]
                if not holders:
                    missing_file += 1
                    continue
                ranked_list = [
                    source.path for _score, source in rank(files, words, phrase)
                ]
                ranked_paths = set(ranked_list)
                hit = [path for path in holders if path in ranked_paths]
                if not hit:
                    not_ranked += 1
                else:
                    not_emitted += 1
                    # Which rank did the file holding the answer sit at? A file
                    # inside the top ranks that still never surfaced is a phase
                    # bug, not a budget one, and the two need opposite fixes.
                    positions.append(min(ranked_list.index(path) for path in hit) + 1)
        detail = ""
        if positions:
            positions.sort()
            inside = sum(1 for p in positions if p <= 10)
            detail = (
                f" (rank of the missed file: median {positions[len(positions) // 2]}, "
                f"within top 10: {inside}/{len(positions)})"
            )
        say(
            f"\ndiagnose: {missed} missing facts -- never ranked: {not_ranked}, "
            f"ranked but not emitted: {not_emitted}, absent from corpus: {missing_file}{detail}"
        )

    if getattr(args, "json", False):
        print(json.dumps({
            "corpus": args.path,
            "files": len(files),
            "queries": len(queries),
            "budget": args.budget,
            "policies": {
                name: {
                    "recall": round(recall, 3),
                    "complete": round(complete, 3),
                    "tokens": round(tokens_, 0),
                    "over_budget": over,
                    "ms": round(ms, 1),
                }
                for recall, tokens_, over, ms, name, complete in rows
            },
        }, indent=2))

    # A measurement nobody reads is a claim. CI shows a green job's console output
    # to nobody who is deciding, and the failure log is the only channel that
    # reaches back. So a floor turns the bench into a regression test: above it,
    # nothing happened; below it, the numbers are forced back into view.
    floor = getattr(args, "floor", None)
    if floor is not None:
        recall_by_name = {name: recall for recall, _t, _o, _m, name, _c in rows}
        got = recall_by_name.get("intelligence", 0.0)
        if got < floor:
            print(
                f"\nFLOOR MISSED: intelligence recall {got:.3f} < {floor:.3f} "
                f"on {args.path} ({len(queries)} queries, budget {args.budget})",
                file=sys.stderr,
            )
            return 1
        say(f"\nfloor held: intelligence recall {got:.3f} >= {floor:.3f}")
    # 3.3.0 — completeness gets its own floor. Recall says how much evidence
    # arrived; complete says whether the question can be answered at all. A
    # floor on recall alone lets a context carrying two of three facts pass
    # forever as 0.67, which is exactly the partial-answer failure the
    # intelligence-first objective exists to prevent.
    complete_floor = getattr(args, "complete_floor", None)
    if complete_floor is not None:
        complete_by_name = {name: complete for _r, _t, _o, _m, name, complete in rows}
        got_c = complete_by_name.get("intelligence", 0.0)
        if got_c < complete_floor:
            print(
                f"\nCOMPLETE FLOOR MISSED: intelligence complete {got_c:.3f} < {complete_floor:.3f} "
                f"on {args.path} ({len(queries)} queries, budget {args.budget})",
                file=sys.stderr,
            )
            return 1
        say(f"\nfloor held: intelligence complete {got_c:.3f} >= {complete_floor:.3f}")
    return 0


def cmd_next(args) -> int:
    """What this version still misses, named precisely enough to fix.

    `ctx bench` says how many answers were missed and that they sit at median rank
    1. It does not say which query, which file, or whether the needle's line was
    inside an emitted range — and without those the next change is a guess again.

    Coverage is decided by the ranges `plan_context` actually chose, not by
    searching the rendered text for a line. The old check could only fire when a
    line had been emitted *and* still failed the recall test, which cannot happen
    while the needle is on that line, so the branch was unreachable and its real
    case — the line cut at 200 characters — was reported as a block-selection
    fault. That named the wrong phase to fix.
    """
    corpus = Corpus(load(Path(args.path)))
    if not corpus.files:
        return empty_corpus(args.path)
    queries = queries_for(args, corpus.files)
    if not queries:
        print("no queries generated", file=sys.stderr)
        return 1

    phases = phases_of(getattr(args, "phases", None))
    misses: list[dict] = []
    for query in queries:
        words, phrase = query_search(query)
        chunks = plan_context(
            corpus, words, args.budget, phrase=phrase, phases=phases
        )
        context = render_context(chunks)[0] if chunks else ""
        # One entry per missing FACT, with every file that holds it listed as a
        # location. The first version made one entry per file, so a fact present
        # in ten files (`streamGen`) read as ten misses, and the same CI run that
        # `bench --diagnose` counted as three read as twelve. Both now ask
        # `missing_facts`, so neither can drift from the other.
        for needle in missing_facts(context, [query]):
            holders = [source for source in corpus.files if needle.lower() in source.low]
            ranked_paths = [
                source.path for _score, source in rank(corpus.files, words, phrase)
            ]
            locations: list[dict] = []
            for holder in holders:
                hits = hit_lines(holder, [needle.lower()])
                if not hits:
                    continue
                line = hits[0]
                position = (
                    ranked_paths.index(holder.path) + 1
                    if holder.path in ranked_paths else 0
                )
                covering = [
                    chunk for chunk in chunks
                    if chunk.path == holder.path and chunk.kind != "map"
                    and chunk.start <= line < chunk.end
                ]
                if covering:
                    # Reachable only when the block covering this line still does
                    # not contain the needle in its rendered text. The previous
                    # version also had a "line emitted but needle absent" branch,
                    # which cannot fire while the needle is on that line — an
                    # unreachable classification is worse than none, so it is gone.
                    why = "the block covering this line omits the needle after clipping"
                elif position == 0:
                    why = "file never ranked"
                elif position <= 10:
                    why = "ranked in the top 10; the chosen blocks missed the line"
                else:
                    why = f"ranked {position}; never reached"
                locations.append({
                    "path": holder.path,
                    "line": line + 1,
                    "rank": position,
                    "why": why,
                })
            misses.append({"needle": needle, "locations": locations})

    if getattr(args, "json", False):
        print(json.dumps({
            "corpus": args.path,
            "queries": len(queries),
            "rare": args.rare,
            "budget": args.budget,
            "misses": misses,
        }, indent=2))
        return 0

    scope = " (code-only)" if getattr(args, "code_only", False) else ""
    print(f"next: {len(misses)} missing facts on {args.path} "
          f"({len(queries)} queries, rare<={args.rare}, budget {args.budget}){scope}")
    for number, miss in enumerate(misses, 1):
        print(f"{number}. {miss['needle']}")
        if not miss["locations"]:
            print("   absent from the corpus")
        for location in miss["locations"]:
            where = f"rank {location['rank']}" if location["rank"] else "never ranked"
            print(f"   {location['path']}:{location['line']} ({where}) -- {location['why']}")
    return 0


def cmd_selftest(_args) -> int:
    if not __debug__:
        print(
            "ctx: selftest uses Python assertions; do not run with -O/-OO",
            file=sys.stderr,
        )
        return 1
    checks = 0

    assert split_identifier("refreshToken") == ["refresh", "token"], "camelCase split"
    assert split_identifier("refresh_token") == ["refresh", "token"], "snake_case split"
    checks += 2

    assert declaration_name("const handler = async () => {}") == "handler", "const declaration"
    assert declaration_name("function go() {}") == "go", "function declaration"
    assert declaration_name("  const MAX = 10") == "MAX", "const constant"
    checks += 3

    assert stem("errors") == "error", "plural stem"
    assert stem("handled") == "handl", "past-tense stem"
    checks += 2

    assert is_ignored(Path("build/x.py"), ["build"]), "ignore a directory"
    assert not is_ignored(Path("src/x.py"), ["build"]), "keep an unrelated path"
    assert is_ignored(Path("build/x.py"), ["/build"]), "an anchored pattern matches at the root"
    assert not is_ignored(Path("src/build/x.py"), ["/build"]), "an anchored pattern stays shallow"
    checks += 4

    far = "x" * 400 + " needle " + "y" * 400
    assert "needle" in clip_line(far, ["needle"]), "a long line must keep the word asked about"
    assert "needle" not in far[:LINE_CAP], "the head clip is exactly what used to lose it"
    checks += 2

    sample = Source("f.py", "x\nrefresh token here\nrefresh\n")
    assert best_hit_lines(sample, ["refresh", "token"])[0] == 1, "the two-word line ranks first"
    checks += 1

    decls = declared_symbols(Source("g.py", "def refresh_token():\n    pass\ndef go():\n    pass\n"))
    assert decls[0] == "refresh_token", "longest declared name first"
    checks += 1

    words = words_of("where is the refresh token")
    assert "refresh" in words and "the" not in words, f"stopwords leaked: {words}"
    checks += 1

    # A multi-fact question is answered only when every fact is present; a partial
    # context is a wrong answer, not two-thirds of one.
    assert complete_of("alpha beta", ["alpha", "beta"]), "all facts present is complete"
    assert not complete_of("alpha", ["alpha", "beta"]), "a missing fact is not complete"
    assert not complete_of("anything", []), "no facts is not complete"
    checks += 3

    # A `.ctxrc` typo must not crash the command (#1, JONIMONI09).
    assert rc_budget({"budget": "lots"}) == 1000, "a non-integer budget falls back"
    assert rc_budget({"budget": "-5"}) == 1000, "a negative budget falls back"
    assert rc_budget({}) == 1000, "a missing budget uses the default"
    assert rc_budget({"budget": "2500"}) == 2500, "a valid budget is honoured"
    checks += 4

    # A sweep only changes the default when the smaller budget keeps the hits.
    assert knee_budget({500: 10, 2000: 40, 4000: 40}, [500, 2000, 4000]) == 2000, \
        "the knee is the smallest budget holding the best hit count"
    assert knee_budget({2000: 39, 4000: 40}, [2000, 4000]) == 4000, \
        "a smaller budget that loses a hit is not the knee"
    assert knee_budget({4000: 40}, [4000]) == 4000, "a single budget is its own knee"
    checks += 3

    # Both query-file shapes, because a hand-written question set is the only way
    # the bench measures question answering rather than symbol lookup. Written in
    # their own directory: the corpus fixture below asserts an exact file count.
    with tempfile.TemporaryDirectory() as qtmp:
        qroot = Path(qtmp)
        harness = qroot / "q1.json"
        harness.write_text(json.dumps([{"question": "where", "needles": ["refresh_token"]}]),
                           encoding="utf-8")
        tasks = qroot / "q2.json"
        tasks.write_text(json.dumps({"tasks": [{"question": "where", "answer": "sessions.db"}]}),
                         encoding="utf-8")
        assert queries_from_file(harness)[0]["needles"] == ["refresh_token"], \
            "the {question, needles} shape must load"
        assert queries_from_file(tasks)[0]["needles"] == ["sessions.db"], \
            "an {answer} task must become a needle"
        checks += 2

    # 3.3.1 — one derivation of the search words, for bench, diagnose, next and
    # the baseline. A multi-fact question searches every fact and has no phrase;
    # a single fact keeps its phrase for the lookup tier.
    words, phrase = query_search({"needles": ["refresh_token", "sessions.db"]})
    assert "refresh" in words and "sessions" in words, f"every fact must be searched: {words}"
    assert phrase == "", "a multi-fact question has no single phrase"
    words, phrase = query_search({"needles": ["refresh_token"]})
    assert phrase == "refresh_token", "a single fact keeps its phrase"
    checks += 3

    # A path typo and a repository with no code both load to zero files, and the
    # message that follows has to tell them apart. This asserts the load half: on
    # a project that has not started, nothing may raise.
    with tempfile.TemporaryDirectory() as bare_tmp:
        bare = Path(bare_tmp)
        assert load(bare) == [], "an empty directory is zero files, not an error"
        assert load(bare / "missing") == [], "a missing path is zero files, not an error"
        checks += 2

        # 3.1.0 — the declarative half of a codebase was invisible. A query for
        # the entry point of a JS rewrite could not see index.html; an Android
        # query could not see AndroidManifest.xml or build.gradle. The four
        # assertions below pin the inclusion and the exclusion of binary noise.
        with tempfile.TemporaryDirectory() as decl_tmp:
            declroot = Path(decl_tmp)
            # Distinct text per file: take() drops duplicate chunks, so identical
            # fixtures would only ever emit the first one and prove nothing about
            # the others being rankable.
            for name in ("index.html", "app.css", "AndroidManifest.xml", "build.gradle"):
                (declroot / name).write_text(
                    f"<marker>declarative fact in {name}</marker>\n", encoding="utf-8"
                )
            (declroot / "image.png").write_bytes(b"\x89PNG not source")
            names = {source.path for source in load(declroot)}
            assert {"index.html", "app.css", "AndroidManifest.xml", "build.gradle"} <= names, \
                f"declarative files must be loadable: {sorted(names)}"
            assert "image.png" not in names, "binary assets must stay invisible"
            body, _used, _n = build_context(
                Corpus(load(declroot)), ["declarative", "fact"], 1000
            )
            assert "index.html" in body, "the HTML entry point must be rankable"
        checks += 3

        # 3.2.0 — a declarative file that loads still had no map and no edges:
        # `outline()` recognised only code declarations, and `related()` split
        # `game.js` on `.` down to the stem `js`. Pinned here, each shape, so
        # the clean-room corpus is navigable and not merely visible.
        assert declarative_outline(Source("index.html", '<div id="game" class="hud main"></div>'))[0] == "1: <div#game.hud.main>", \
            "an HTML outline keeps the tag, its id and its classes"
        assert declarative_outline(Source("app.css", ".hud { opacity: 1; }"))[0].endswith(".hud"), \
            "a CSS outline keeps the selector"
        assert declarative_outline(Source("AndroidManifest.xml", '<manifest package="com.example"/>'))[0].endswith("<manifest>"), \
            "an XML outline keeps the element name"
        assert declarative_outline(Source("build.gradle", "dependencies {"))[0] == "1: dependencies", \
            "a Gradle outline keeps the block header"
        checks += 4

        game = Source("game.js", "function start() {}\n")
        entry = Source("index.html", '<script src="game.js"></script>\n')
        assert related(entry, stem_index([entry, game])) == ["game.js"], \
            "the HTML entry point must resolve the JS it loads, not the stem 'js'"
        checks += 1

        # 3.2.0 claimed a full path beats a shared stem, and nothing tested it
        # until 3.3.1. Two files share the stem `core`; the entry point names one.
        shared = [
            Source("a/core.js", "function aOne() {}\n"),
            Source("b/core.js", "function bOne() {}\n"),
        ]
        picky = Source("index.html", '<script src="b/core.js"></script>\n')
        assert related(picky, stem_index(shared + [picky])) == ["b/core.js"], \
            "src=\"b/core.js\" must not resolve to the a/core.js that shares its stem"
        checks += 1

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "alpha.py").write_text(
            "def refresh_token(user):\n"
            "    value = user.token\n"
            "    value = value.strip()\n"
            "    return value\n",
            encoding="utf-8",
        )
        (root / "beta.py").write_text(
            "import alpha\n\n\ndef unrelated_helper():\n    return 1\n",
            encoding="utf-8",
        )

        files = load(root)
        corpus = Corpus(files)
        assert len(files) == 2, f"expected 2 files, got {len(files)}"
        checks += 1

        # A venv inside the scan root is the tool's environment, not the corpus.
        venv = root / ".venv-ctx" / "lib" / "site-packages"
        venv.mkdir(parents=True)
        (venv / "installed.py").write_text("def leaked_name():\n    pass\n", encoding="utf-8")
        assert len(load(root)) == 2, "a .venv-ctx directory must not be scanned"
        checks += 1

        assert tokens("abcd" * 10) == 10, "token estimate must be chars/4"
        checks += 1

        # The interval has to move with the value, or it is decoration. 94 of 100
        # is reported around 0.88-0.97, and a perfect score is still not certain.
        lo, hi = wilson(94, 100)
        assert 0.87 < lo < 0.91 and 0.96 < hi < 0.99, f"wilson(94,100) gave {lo:.3f}-{hi:.3f}"
        lo, hi = wilson(100, 100)
        assert 0.94 < lo < 0.99 and hi > 0.99, f"wilson(100,100) gave {lo:.3f}-{hi:.3f}"
        lo, hi = wilson(0, 100)
        assert lo == 0.0 and hi < 0.05, f"wilson(0,100) gave {lo:.3f}-{hi:.3f}"
        # The invariant that 2.26.0 broke. If the interval does not contain the
        # value it describes, every table in this project is decoration.
        for successes in (0, 1, 13, 50, 87, 94, 99, 100):
            interval = wilson(successes, 100)
            assert brackets(interval, successes / 100), \
                f"wilson({successes},100) gave {interval} which excludes {successes / 100:.2f}"
        checks += 4

        ranked = rank(files, ["refresh", "token"])
        assert ranked and ranked[0][1].path == "alpha.py", "definition-bearing file must rank first"
        checks += 1

        # A lookup, not a topic: the file holding the identifier verbatim beats a
        # file that only repeats its parts. Forty mentions of `max` score ~40; the
        # single `maxMb` declaration scores ~15. Without the tier the noisy file
        # wins, which is how 2.24.0 left three needles at ranks 13, 37 and 130.
        noisy = Source("noise.py", "max = 1\n" * 40)
        holder = Source("answer.py", "def maxMb(limit):\n    return min(limit, maxMb)\n")
        lookup_ranked = rank([noisy, holder], words_of("maxMb"), "maxMb")
        assert lookup_ranked[0][1].path == "answer.py", \
            "an identifier lookup must outrank a file that only repeats its parts"
        checks += 1

        alpha = next(f for f in files if f.path == "alpha.py")
        start, end = enclosing_block(alpha.text, 0)
        assert start == 0, "block must start at the declaration"
        checks += 1

        # Issue #1: a short block ends at its own boundary instead of dragging
        # the next declaration in with the old hit+8 window.
        short_py = "def alpha():\n    return 1\n\n\ndef beta():\n    return 2\n"
        assert block_bounds(short_py.splitlines(), 1, "short.py") == (0, 2), \
            f"the Python AST block must end before beta: {block_bounds(short_py.splitlines(), 1, 'short.py')}"
        short_js = "function alpha() {\n  return 1;\n}\n\nfunction beta() {\n  return 2;\n}\n"
        assert block_bounds(short_js.splitlines(), 1, "short.js") == (0, 3), \
            f"the indentation block must end before beta: {block_bounds(short_js.splitlines(), 1, 'short.js')}"
        checks += 2

        # A hit deep inside a long function must still be inside the block.
        long_body = Source(
            "long.py",
            "def big():\n" + "\n".join(f"    x{i} = {i}" for i in range(200)) + "\n    needle_here()\n",
        )
        deep = long_body.lines.index("    needle_here()")
        lo, hi = enclosing_block(long_body.text, deep)
        assert lo <= deep < hi, f"hit at {deep} fell outside block {lo}-{hi}"
        assert hi - lo <= MAX_BODY_LINES, "block must respect the cap"
        checks += 2

        body, used, chunks = build_context(corpus, ["refresh", "token"], 4000)
        assert "refresh_token" in body, "the context must surface the needle"
        assert "value.strip()" in body, "the enclosing body must be complete, not a +-4 window"
        assert body.startswith("# context ("), "the context must say what it is"
        assert used <= 4000, f"budget exceeded: {used}"
        assert chunks >= 1, "expected at least one chunk"
        checks += 4

        _tight, tight_used, _ = build_context(corpus, ["refresh", "token"], 64)
        assert tight_used <= 64, f"budget exceeded on the tight run: {tight_used}"
        checks += 1

        _lean_body, lean_used, _ = build_context_lean(
            corpus, ["refresh", "token"], 4000
        )
        assert lean_used <= 4000, "lean budget exceeded"
        checks += 1

        assert recall_of(body, ["refresh_token"]) == 1.0, "recall must find a present needle"
        assert recall_of(body, ["absent_symbol"]) == 0.0, "recall must miss an absent needle"
        checks += 2

        index = stem_index(files)
        beta = next(f for f in files if f.path == "beta.py")
        assert "alpha.py" in related(beta, index), "beta imports alpha, resolved by stem"
        checks += 1

        # 2.23.0 — the call-site phase had never emitted a single chunk. It looked a
        # declared name up whole in an index keyed by its split parts, and the phase
        # before it had overwritten that index anyway. Both faults are pinned here.
        leader = Source(
            "leader.py",
            "def refresh_token():\n"
            "    refresh token refresh token refresh token\n"
            "    return 1\n",
        )
        followers = [
            Source(
                f"follower{i}.py",
                "def use_leader():\n    return leader.refresh_token()\n",
            )
            for i in range(5)
        ]
        call_body, _call_used, _call_n = build_context(
            Corpus([leader] + followers), ["refresh", "token"], 4000, phases={"call"}
        )
        assert "follower" in call_body, f"call sites must reach the context: {call_body!r}"
        checks += 1

        # A block that does not fit must narrow, not vanish: the old emitter threw
        # away the last few hundred tokens of every query rather than shrinking.
        huge = Source(
            "huge.py",
            "def giant():\n"
            + "\n".join(f"    step_{i} = {i}" for i in range(200))
            + "\n    needle_here()\n",
        )
        shrunk, shrunk_used, _ = build_context(Corpus([huge]), ["needle", "here"], 120)
        assert "needle_here()" in shrunk, f"a block that does not fit must narrow: {shrunk!r}"
        assert shrunk_used <= 120, f"narrowing must respect the budget: {shrunk_used}"
        checks += 2

        # The reported cost is the cost: labels and header are inside the count.
        assert used == tokens(body), f"reported {used} but emitted {tokens(body)}"
        checks += 1

        # Many small blocks is the shape that exposed the overshoot: charging each
        # block a floored token count lost a fraction per block and the separators
        # were never counted, so 2.23.0 reported 15 of 100 queries over budget.
        many = [
            Source(f"tiny{i}.py", f"def handler():\n    refresh token\n    return {i}\n")
            for i in range(40)
        ]
        tiny_text, tiny_used, tiny_n = build_context(
            Corpus(many), ["refresh", "token"], 200
        )
        assert tiny_used <= 200, f"budget overshot: {tiny_used} > 200"
        assert tiny_used == tokens(tiny_text), "reported cost must be the emitted cost"
        assert tiny_n > 5, f"expected several chunks through the budget, got {tiny_n}"
        checks += 3

        queries = auto_queries(files, 5)
        assert isinstance(queries, list), "auto_queries must return a list"
        checks += 1

        # 3.3.1 — one missing fact is one miss, however many files hold it. The
        # 3-vs-12 defect in one line: `streamGen` lived in ten files, so a count
        # taken over files said ten and a count taken over facts said one. Both
        # commands now call `missing_facts`, so the number that names a fix is
        # derived from the number that counted the failure.
        assert missing_facts("alpha gamma", [{"needles": ["alpha"]},
                                             {"needles": ["beta"]}]) == ["beta"], \
            "a present fact is not missing, an absent one is"
        assert len(missing_facts("gamma", [{"needles": ["alpha", "beta", "delta"]}])) == 3, \
            "three missing facts of one question count three, not one question"
        checks += 2

        # 3.4.0 — `--phases` was accepted and silently ignored under `--lean`.
        # The lean policy has two phases of its own, so each one can be removed.
        lean_map, _u, _n = build_context_lean(
            corpus, ["refresh", "token"], 4000, phases={"map"}
        )
        assert lean_map.startswith("# context ("), "lean --phases map must still build"
        assert "(excerpt)" not in lean_map, "lean --phases map must not emit excerpts"
        lean_ex, _u, _n = build_context_lean(
            corpus, ["refresh", "token"], 4000, phases={"excerpt"}
        )
        assert "(excerpt)" in lean_ex, "lean --phases excerpt must emit the window"
        assert lean_ex != lean_map, "the two lean phases must give different contexts"
        lean_none, lean_none_used, lean_none_n = build_context_lean(
            corpus, ["refresh", "token"], 4000, phases={"call"}
        )
        assert (lean_none, lean_none_used, lean_none_n) == ("", 0, 0), \
            "lean has no call phase, so asking only for it must return nothing"
        checks += 4

        # 3.4.0 — lockfiles are generated and never the answer. They were loaded
        # as source because `.json` (and `.lock` by name) matched TEXT_EXT.
        with tempfile.TemporaryDirectory() as lock_tmp:
            lock_root = Path(lock_tmp)
            (lock_root / "app.py").write_text("def handler():\n    return 1\n")
            (lock_root / "package-lock.json").write_text('{"lockfileVersion": 3}')
            (lock_root / "Cargo.lock").write_text('[[package]]\nname = "x"\n')
            (lock_root / "uv.lock").write_text('version = 1\n')
            (lock_root / "pnpm-lock.yaml").write_text("lockfileVersion: '6.0'\n")
            (lock_root / "go.sum").write_text("example.com/mod v1.0.0 h1:abc=\n")
            (lock_root / "data.json").write_text('{"keep": true}')
            lock_paths = sorted(source.path for source in load(lock_root))
            assert lock_paths == ["app.py", "data.json"], \
                f"lockfiles must be skipped, real json kept: {lock_paths}"
        checks += 1

        # 3.5.0 — issue #1 item 4: a benchmark of identifier lookups tests one
        # kind of reading. A description question names no part of the symbol.
        prose = [
            Source(
                "door.py",
                "# Close the heavy door when the room is empty and dark\n"
                "# so the heat stays inside overnight\n"
                "def shut_gate():\n    return 1\n",
            ),
            Source("elsewhere.py", "def unrelated_helper():\n    return 2\n"),
        ]
        described = describe_queries(prose, 5)
        assert len(described) == 1, f"one described symbol expected: {described}"
        assert described[0]["needles"] == ["shut_gate"], \
            "the answer to a description question is the declaration it describes"
        assert "door" in described[0]["question"].lower(), \
            "the question must be the comment's own words"
        assert "shut_gate" not in described[0]["question"], \
            "a description question must not name the symbol it asks for"
        checks += 4

        described_doc = describe_queries(
            [Source(
                "lamp.py",
                "def dim_light():\n"
                '    """Lower the brightness when the room is empty at night."""\n'
                "    return 1\n",
            )],
            3,
        )
        assert described_doc and described_doc[0]["needles"] == ["dim_light"], \
            "a docstring is a description of its own declaration"
        checks += 1

        class _MixArgs:
            queries = "4"
            seed = 0
            rare = 2
            code_only = False
            mix = "mixed"

        both = queries_for(_MixArgs(), prose)
        assert any(q["needles"] == ["shut_gate"] for q in both), \
            "mixed mode must ask the description question"
        assert len(both) == 4, f"mixed mode must respect the count: {both}"
        checks += 2

    # 3.5.1 — audit fixes, each pinned so it cannot regress silently.
    assert tokens("") == 0, "empty text costs zero tokens"
    checks += 1

    # Ranking: whole-identifier matching, 2-3 character lookups, 2-character and
    # non-ASCII query words, stemmed stopwords, phrase-only queries, co-occurrence.
    noise = Source("noise.py", "author = 1\n" * 40)
    holder = Source("answer.py", "def auth(x):\n    return auth\n")
    assert rank([noise, holder], words_of("auth"), "auth")[0][1].path == "answer.py", \
        "an identifier lookup must match a whole identifier, not a substring"
    noise = Source("noise.py", "rapidapi = 1\n" * 40)
    holder = Source("answer.py", "def api(limit):\n    return api\n")
    assert rank([noise, holder], words_of("api"), "api")[0][1].path == "answer.py", \
        "a 3-character identifier lookup must outrank partial-hit noise"
    assert words_of("db") == ["db"], "2-character identifiers must be query words"
    assert words_of("你好"), "non-ASCII query words must survive"
    assert "return" not in words_of("returns"), "a stem must not smuggle a stopword in"
    assert "is" not in words_of("where is the refresh token"), \
        "standalone 2-letter stopwords stay out of prose queries"
    assert rank([Source("v.py", "version = v1.2\n")], words_of("v1.2"), "v1.2")[0][1].path == "v.py", \
        "a phrase-only query must still rank its file"
    handled = Source("one.py", "handled\n")
    expected_score = 2 / (1.0 + len(handled.text) / 4000.0)
    assert abs(rank([handled], words_of("handled"), "handled")[0][0] - expected_score) < 1e-9, \
        "a word and its own stem must not count as two co-occurring words"
    checks += 8

    # Related: relative paths keep their directory, import lists resolve, URLs do not.
    shared = [
        Source("a/core.js", "function aOne() {}\n"),
        Source("b/core.js", "function bOne() {}\n"),
    ]
    for entry in (
        Source("index.html", '<script src="./b/core.js"></script>\n'),
        Source("index.html", '<script src="/b/core.js"></script>\n'),
        Source("b/index.html", '<script src="core.js"></script>\n'),
    ):
        assert related(entry, stem_index(shared + [entry])) == ["b/core.js"], \
            f"a relative reference must keep its directory: {entry.path}"
    js = [
        Source("main.js", 'import { helper } from "./util.js";\n'),
        Source("util.js", "export function helper() {}\n"),
    ]
    assert related(js[0], stem_index(js)) == ["util.js"], \
        "extension-bearing JS import must resolve"
    js2 = [
        Source("main.js", "import foo from './a';\n"),
        Source("a.js", "x = 1\n"),
        Source("foo.js", "y = 1\n"),
    ]
    assert related(js2[0], stem_index(js2)) == ["a.js"], \
        "an import binding is not an imported path"
    py = [
        Source("m.py", "import alpha, beta\n"),
        Source("alpha.py", "x = 1\n"),
        Source("beta.py", "y = 1\n"),
    ]
    assert set(related(py[0], stem_index(py))) == {"alpha.py", "beta.py"}, \
        "comma imports must all resolve"
    go = [
        Source("main.go", 'import (\n\t"example.com/app/util"\n)\n'),
        Source("util.go", "package util\n"),
    ]
    assert related(go[0], stem_index(go)) == ["util.go"], \
        "Go quoted block imports must resolve"
    for url in ("https://cdn.example.com/a.css", "//cdn.example.com/a.css", "#frag",
                "data:text/css,body{}", "mailto:a@b.c"):
        page = Source("index.html", f'<link href="{url}">\n')
        assert related(page, stem_index([page, Source("a.css", "body{}\n")])) == [], \
            f"external reference must not resolve locally: {url}"
    nested = [
        Source("alpha.js", "export function rootAlpha() {}\n"),
        Source("pkg/alpha.js", "export function pkgAlpha() {}\n"),
        Source("pkg/main.js", "import './alpha';\n"),
    ]
    assert related(nested[2], stem_index(nested)) == ["pkg/alpha.js"], \
        "an extensionless relative import must resolve in its own directory"
    missing = [
        Source("util.js", "export function rootUtil() {}\n"),
        Source("pkg/main.js", "import './missing/util.js';\n"),
    ]
    assert related(missing[1], stem_index(missing)) == [], \
        "a missing relative path must not fall back to an unrelated same-stem file"
    checks += 8

    # .gitignore: anchored globs, slash patterns, globstar, negation and classes.
    assert is_ignored(Path("secret.json"), ["/*.json"]), "anchored wildcard matches at the root"
    assert not is_ignored(Path("sub/keep.json"), ["/*.json"]), "anchored wildcard stays at the root"
    assert is_ignored(Path("tests/fixtures/a.json"), ["tests/fixtures/*.json"]), "slash glob matches"
    assert not is_ignored(Path("tests/fixtures/a.py"), ["tests/fixtures/*.json"]), \
        "slash glob keeps other files"
    assert is_ignored(Path("docs/build/a.py"), ["docs/build"]), \
        "a slash pattern ignores its root directory"
    assert not is_ignored(Path("src/docs/build/b.py"), ["docs/build"]), \
        "a slash pattern stays root-relative"
    assert is_ignored(Path("a/x/y/b.py"), ["a/**/b.py"]), "globstar matches nested paths"
    assert not is_ignored(Path("keep.py"), ["*.py", "!keep.py"]), "a negation re-includes a file"
    assert is_ignored(Path("drop.py"), ["*.py", "!keep.py"]), \
        "a negation does not keep other files"
    assert is_ignored(PureWindowsPath(r"build\x.py"), ["/build"]), \
        "Windows separators honour anchored ignores"
    assert is_ignored(Path("filea.py"), ["file[^0-9].py"]), \
        "a negated character class matches like git"
    checks += 11

    # A tree with nested .gitignore, a lockfile and a NUL-bearing source file.
    with tempfile.TemporaryDirectory() as ign_tmp:
        ign_root = Path(ign_tmp)
        (ign_root / ".gitignore").write_text(
            "/*.json\ntests/fixtures/*.json\ndocs/output\n", encoding="utf-8"
        )
        (ign_root / "app.py").write_text("def handler():\n    return 1\n", encoding="utf-8")
        (ign_root / "secret.json").write_text('{"keep": false}', encoding="utf-8")
        (ign_root / "sub").mkdir()
        (ign_root / "sub" / "keep.json").write_text('{"keep": true}', encoding="utf-8")
        (ign_root / "tests" / "fixtures").mkdir(parents=True)
        (ign_root / "tests" / "fixtures" / "a.json").write_text('{"skip": true}', encoding="utf-8")
        (ign_root / "tests" / "fixtures" / "a.py").write_text("x = 1\n", encoding="utf-8")
        (ign_root / "docs" / "output").mkdir(parents=True)
        (ign_root / "docs" / "output" / "a.py").write_text("x = 1\n", encoding="utf-8")
        (ign_root / "src" / "docs" / "output").mkdir(parents=True)
        (ign_root / "src" / "docs" / "output" / "b.py").write_text("x = 1\n", encoding="utf-8")
        (ign_root / "generated").mkdir()
        (ign_root / "generated" / ".gitignore").write_text("gen.py\n", encoding="utf-8")
        (ign_root / "generated" / "gen.py").write_text("x = 1\n", encoding="utf-8")
        (ign_root / "generated" / "hand.py").write_text("x = 1\n", encoding="utf-8")
        (ign_root / "pnpm-lock.yaml").write_text("lockfileVersion: '6.0'\n", encoding="utf-8")
        (ign_root / "blob.py").write_bytes(b"\x00\x01binary\x00")
        ign_names = sorted(source.path for source in load(ign_root))
        assert ign_names == [
            "app.py", "generated/hand.py", "src/docs/output/b.py",
            "sub/keep.json", "tests/fixtures/a.py",
        ], f"root and nested .gitignore, lockfiles and NUL bytes must filter: {ign_names}"
    checks += 1

    with tempfile.TemporaryDirectory() as file_tmp:
        file_path = Path(file_tmp) / "ctx.py"
        file_path.write_text("x = 1\n", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc_file = empty_corpus(file_path)
        assert rc_file == 1 and "is a file, not a directory" in err.getvalue(), \
            "an existing file passed as a corpus must be named as a file"
    checks += 1

    # Planning: block bounds, AST path, lean map share, map dedupe, phase parsing.
    fn_block = (
        ["function alpha() {"]
        + [f"  const step{i} = {i};" for i in range(60)]
        + ["  doWork();", "  return step0;", "}"]
    )
    assert block_bounds(fn_block, 61, "app.js") == (0, 64), \
        "a local const must not replace the function that encloses the hit"
    allman = ["function alpha()", "{"] + ["  statement();"] * 60 + ["  doWork();", "}"]
    assert block_bounds(allman, 62, "app.js") == (0, 64), \
        "an opening brace on its own line must not drop the enclosing function"
    nested_js = "function outer() {\n  function inner() {\n    return 1;\n  }\n  doWork();\n}\n"
    assert block_bounds(nested_js.splitlines(), 4, "app.js") == (0, 6), \
        "a closed inner function must not enclose a later hit"
    py_out = (
        "def helper():\n" + "".join(f"    x{i} = {i}\n" for i in range(70))
        + "    return 1\nCONSTANT = 42\n"
    )
    assert block_bounds(py_out.splitlines(), 72, "m.py") == (66, 73), \
        "a module-level Python hit gets the fallback window, not the whole file"
    commented = "def f():\n    x = 1\n# comment\n    return x\n"
    assert enclosing_block(commented, 1, "x.py") == (0, 4), \
        "enclosing_block must pass the path so Python AST bounds are used"
    lean_many = [
        Source(f"f{i}.py", f"def handler_{i}():\n    token_refresh = {i}\n    return token_refresh\n")
        for i in range(60)
    ]
    _, map_used, _ = build_context_lean(
        Corpus(lean_many), ["token", "refresh"], 1000, phases={"map"}
    )
    assert map_used <= 400, f"lean map share must stay within 40%: {map_used} > 400"
    same_outline = [
        Source("a.py", "def handler():\n    return 'refresh token in a'\n"),
        Source("b.py", "def handler():\n    return 'refresh token in b'\n"),
    ]
    assert [chunk.path for chunk in plan_context(
        Corpus(same_outline), ["refresh", "token"], 1000, phases={"map"}
    )] == ["a.py", "b.py"], \
        "two ranked files with the same outline must both appear in the map phase"
    assert phases_of(" ") is None and phases_of(",") is None, \
        "a whitespace phase list means all phases"
    checks += 8

    # Description and task questions search their own text; needles only score.
    desc_q = {"question": "Close the heavy iron door when the room is empty", "needles": ["shut_gate"]}
    desc_words, desc_phrase = query_search(desc_q)
    assert "door" in desc_words and "empty" in desc_words and "shut" not in desc_words, \
        f"description questions must search their prose: {desc_words}"
    assert desc_phrase == desc_q["question"], \
        "a single-fact description question keeps its prose phrase"
    assert query_search({"question": "refresh_token", "needles": ["refresh_token"]}) == \
        query_search({"needles": ["refresh_token"]}), \
        "identifier lookups must be unchanged by the question-text fix"
    decoy = Source("decoy.py", "Close the heavy iron door when the room is empty.\n")
    target = Source(
        "target.py",
        "# Close the heavy iron door when the room is empty\n"
        "# and quiet overnight\ndef shut_gate():\n    return 1\n",
    )
    assert any(
        source.path == "decoy.py"
        for _score, source in rank([target, decoy], desc_words, desc_phrase)
    ), "a description question must rank a file that holds the prose words"
    assert query_search({"question": "the of", "needles": ["refresh_token"]}) == \
        query_search({"needles": ["refresh_token"]}), \
        "a question with no searchable words falls back to its needles"
    checks += 5

    described_prose = [
        Source(
            "gate.py",
            "# Close the heavy gate when the room is empty and dark\n"
            "# so the heat stays inside overnight\ndef shut_gate():\n    return 1\n",
        ),
        Source("README.md", "The shut_gate helper closes the door.\n"),
    ]
    assert describe_queries(described_prose, 5, rare=1, code_only=True), \
        "code_only rarity must skip prose when choosing description questions"
    assert all(
        q["needles"] != ["def"]
        for q in auto_queries([Source("a.py", "def alpha():\n    return 1\n")], 5)
    ), "language keywords are not generated lookup questions"
    checks += 2

    # Case-mismatched needles are located, not called absent from the corpus.
    with tempfile.TemporaryDirectory() as mm_tmp, tempfile.TemporaryDirectory() as q_tmp:
        mm_root = Path(mm_tmp)
        big_text = (
            "def giant():\n" + "".join(f"    x{i} = {i}\n" for i in range(100))
            + "    policy = 'retrypolicy'\n"
        )
        (mm_root / "big.py").write_text(big_text, encoding="utf-8")
        qfile = Path(q_tmp) / "q.json"
        qfile.write_text(
            json.dumps([{"question": "what policy", "needles": ["RetryPolicy"]}]),
            encoding="utf-8",
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc_next = main([
                "next", str(mm_root), "--queries", str(qfile),
                "--phases", "map", "--json",
            ])
        payload = json.loads(out.getvalue())
        assert rc_next == 0 and payload["misses"] and payload["misses"][0]["locations"], \
            "a case-mismatched needle must be located, not reported absent"
        diag_out = io.StringIO()
        with contextlib.redirect_stdout(diag_out):
            rc_diag = main([
                "bench", str(mm_root), "--queries", str(qfile),
                "--phases", "map", "--diagnose",
            ])
        diag_text = diag_out.getvalue()
        assert rc_diag == 0 and "absent from corpus: 0" in diag_text \
            and "ranked but not emitted: 1" in diag_text, \
            "diagnose must classify a case-mismatched needle as ranked but not emitted"
    checks += 2

    # bench --json is one JSON document with complete; lean honours --phases.
    with tempfile.TemporaryDirectory() as bench_tmp:
        b_root = Path(bench_tmp)
        (b_root / "alpha.py").write_text(
            "def refresh_token():\n    return 'refresh token value'\n", encoding="utf-8"
        )
        (b_root / "beta.py").write_text("print(refresh_token)\n", encoding="utf-8")
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc_bench = main(["bench", str(b_root), "--queries", "2", "--json"])
        payload = json.loads(out.getvalue())
        assert rc_bench == 0 and "complete" in payload["policies"]["intelligence"], \
            "bench --json must emit one valid JSON document with complete"
    checks += 1

    phases_corpus = Corpus([
        Source("alpha.py", "def refresh_token():\n    return 'refresh token value'\n"),
        Source("beta.py", "print(refresh_token)\n"),
    ])
    phases_q = [{"question": "refresh token", "needles": ["refresh_token"]}]
    q_words, q_phrase = query_search(phases_q[0])
    map_rows = {row[4]: row for row in bench_rows(phases_corpus, phases_q, 1000, {"map"})}
    all_rows = {row[4]: row for row in bench_rows(phases_corpus, phases_q, 1000, None)}
    expected_lean = build_context_lean(
        phases_corpus, q_words, 1000, q_phrase, phases={"map"}
    )[1]
    assert map_rows["lean"][1] == expected_lean and map_rows["lean"][1] != all_rows["lean"][1], \
        "bench lean policy must honour --phases"
    checks += 1

    with tempfile.TemporaryDirectory() as sweep_tmp:
        s_root = Path(sweep_tmp)
        (s_root / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
        base_args = dict(
            path=str(s_root), queries="1", budget=1000, seed=0, sweep="100,200",
            ablate=False, rare=2, diagnose=False, json=False, code_only=False,
            mix="ident", floor=None, complete_floor=None, phases=None,
        )
        for flag, override in (
            ("--floor", {"floor": 0.5}),
            ("--complete-floor", {"complete_floor": 0.5}),
            ("--json", {"json": True}),
            ("--diagnose", {"diagnose": True}),
            ("--ablate", {"ablate": True}),
        ):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc_conflict = cmd_bench(argparse.Namespace(**{**base_args, **override}))
            assert rc_conflict == 2 and "--sweep cannot be combined with" in err.getvalue() \
                and flag in err.getvalue(), f"--sweep must reject {flag} instead of ignoring it"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc_zero_sweep = cmd_bench(argparse.Namespace(**{**base_args, "sweep": "0"}))
        assert rc_zero_sweep == 2 and "positive integers" in err.getvalue(), \
            "--sweep 0 must be rejected as a non-positive budget"
    checks += 2

    # A non-positive --budget is a usage error, not a silent empty context.
    for budget_arg in ("0", "-5"):
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                main(["query", ".", "x", "--budget", budget_arg])
        except SystemExit as exc:
            budget_rc = exc.code
        else:
            budget_rc = None
        assert budget_rc == 2 and "positive" in err.getvalue(), \
            f"--budget {budget_arg} must be a usage error"
    assert positive_int("2500") == 2500, "a positive budget parses"
    checks += 2

    # --queries files: clean errors and scalar needles kept whole.
    with tempfile.TemporaryDirectory() as qf_tmp:
        qf_root = Path(qf_tmp)
        bad = qf_root / "bad.json"
        bad.write_text("not json", encoding="utf-8")
        for target_file in (qf_root / "missing.json", bad):
            try:
                queries_from_file(target_file)
            except SystemExit as exc:
                assert "cannot" in str(exc), f"query file error must be clear: {exc}"
            else:
                raise AssertionError(f"{target_file} must raise a clean error")
        one = qf_root / "one.json"
        one.write_text(
            json.dumps([{"question": "q", "needles": "refresh_token"}]), encoding="utf-8"
        )
        assert queries_from_file(one)[0]["needles"] == ["refresh_token"], \
            "a string needle must stay one needle, not split into characters"
        (qf_root / "a.py").write_text("def known():\n    return 1\n", encoding="utf-8")
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                main(["query", str(qf_root), "known", "--rank-only", "--phases", "bogus"])
        except SystemExit as exc:
            phase_rc = exc.code
        else:
            phase_rc = None
        assert phase_rc not in (0, None), "--rank-only must reject an unknown phase"
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc_json = main(["query", str(qf_root), "zzzznotfound", "--json"])
        payload = json.loads(out.getvalue())
        assert rc_json == 0 and payload["chunks"] == 0 and payload["tokens"] == 0 \
            and payload["context"] == "", \
            "an empty query --json result must still be a JSON document"
    checks += 3

    # python -O strips assertions; the selftest must refuse rather than pass.
    result = subprocess.run(
        [sys.executable, "-O", str(Path(__file__).resolve()), "selftest"],
        capture_output=True, text=True,
    )
    assert result.returncode == 1 and "do not run with -O" in result.stderr, \
        "selftest must refuse to run under python -O instead of silently passing"
    checks += 1

    print(f"PASS: {checks} checks")
    return 0


def positive_int(value: str) -> int:
    """argparse type for a budget: integer, and greater than zero."""
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid int value: {value!r}")
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def main(argv: list[str] | None = None) -> int:
    # Console scripts call main() with no arguments; `python3 ctx.py` passes none
    # either. Only an explicit list is treated as the argument vector.
    if argv is None:
        argv = sys.argv[1:]
    parser = argparse.ArgumentParser(prog="ctx", description="Context Protocol CLI")
    parser.add_argument("--version", action="version", version=f"ctx {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_map = sub.add_parser("map", help="file map with line counts")
    p_map.add_argument("path")
    p_map.set_defaults(func=cmd_map)

    p_query = sub.add_parser("query", help="build intelligence-first context")
    p_query.add_argument("path")
    p_query.add_argument("question")
    p_query.add_argument("--lean", action="store_true", help="token-first baseline (phases map and excerpt)")
    p_query.add_argument("--no-expand", dest="expand", action="store_false")
    p_query.add_argument("--explain", action="store_true", help="print the ranking")
    p_query.add_argument("--json", action="store_true")
    p_query.set_defaults(func=cmd_query)

    p_ask = sub.add_parser("ask", help="query, with the path defaulting to .")
    p_ask.add_argument("question")
    p_ask.add_argument("path", nargs="?", default=".")
    p_ask.add_argument("--lean", action="store_true", help="token-first baseline (phases map and excerpt)")
    p_ask.add_argument("--no-expand", dest="expand", action="store_false")
    p_ask.add_argument("--explain", action="store_true", help="print the ranking")
    p_ask.add_argument("--json", action="store_true")
    p_ask.set_defaults(func=cmd_query)

    # Both query forms share the budget flag; default None so .ctxrc can win.
    for parser_ in (p_query, p_ask):
        parser_.add_argument(
            "--budget", type=positive_int, default=None, help="default: .ctxrc, else 1000"
        )
        parser_.add_argument(
            "--rank-only", dest="rank_only", action="store_true",
            help="print the ranked files and scores, no content",
        )
        parser_.add_argument(
            "--phases", default=None,
            help="comma-separated phases to run: " + ",".join(PHASES)
                 + " (default all); naming one is how its contribution is measured",
        )

    p_bench = sub.add_parser("bench", help="recall, then tokens, then time")
    p_bench.add_argument("path")
    p_bench.add_argument(
        "--queries", default="25",
        help="a count to generate, or a JSON file of questions with known answers",
    )
    p_bench.add_argument("--budget", type=positive_int, default=1000)
    p_bench.add_argument("--seed", type=int, default=0)
    p_bench.add_argument(
        "--sweep", default=None,
        help="comma-separated budgets; prints recall per budget and the knee",
    )
    p_bench.add_argument(
        "--ablate", action="store_true",
        help="remove each phase in turn and report what it cost in recall and tokens",
    )
    p_bench.add_argument(
        "--rare", type=int, default=2,
        help="needles appear in at most this many files; 1 is the hard case",
    )
    p_bench.add_argument(
        "--diagnose", action="store_true",
        help="classify the misses: never ranked vs ranked but not emitted",
    )
    p_bench.add_argument("--json", action="store_true", help="machine-readable results")
    p_bench.add_argument(
        "--code-only", action="store_true",
        help="choose needles from code files only, skipping prose (README, .txt)",
    )
    p_bench.add_argument(
        "--mix", choices=("ident", "mixed"), default="ident",
        help="ident: generated identifier lookups; mixed: half lookups, half "
             "questions built from the comment above a declaration",
    )
    p_bench.add_argument(
        "--floor", type=float, default=None,
        help="exit 1 when intelligence recall falls below this; makes the bench a "
             "regression test CI can enforce, and a failure the only report that "
             "reaches the agent",
    )
    p_bench.add_argument(
        "--complete-floor", type=float, default=None,
        help="exit 1 when intelligence complete (every fact present) falls below "
             "this; recall can pass while a question is still unanswerable",
    )
    p_bench.add_argument(
        "--phases", default=None,
        help="comma-separated phases to run: " + ",".join(PHASES) + " (default all)",
    )
    p_bench.set_defaults(func=cmd_bench)

    p_next = sub.add_parser(
        "next",
        help="what the current version still misses, for the next version to fix",
    )
    p_next.add_argument("path")
    p_next.add_argument(
        "--queries", default="25",
        help="a count to generate, or a JSON file of questions with known answers",
    )
    p_next.add_argument("--budget", type=positive_int, default=1000)
    p_next.add_argument("--seed", type=int, default=0)
    p_next.add_argument(
        "--rare", type=int, default=1,
        help="needles appear in at most this many files; 1 is the hard case",
    )
    p_next.add_argument(
        "--code-only", action="store_true",
        help="choose needles from code files only, skipping prose (README, .txt)",
    )
    p_next.add_argument(
        "--mix", choices=("ident", "mixed"), default="ident",
        help="ident: generated identifier lookups; mixed: half lookups, half "
             "questions built from the comment above a declaration",
    )
    p_next.add_argument(
        "--phases", default=None,
        help="comma-separated phases to run: " + ",".join(PHASES) + " (default all)",
    )
    p_next.add_argument("--json", action="store_true", help="machine-readable misses")
    p_next.set_defaults(func=cmd_next)

    p_self = sub.add_parser("selftest", help="run fixtures")
    p_self.set_defaults(func=cmd_selftest)

    p_path = sub.add_parser("path", help="files mentioning two symbols")
    p_path.add_argument("a")
    p_path.add_argument("b")
    p_path.add_argument("path", nargs="?", default=".")
    p_path.set_defaults(func=cmd_path)

    p_plan = sub.add_parser("plan", help="the ladder as a checklist")
    p_plan.set_defaults(func=cmd_plan)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except BrokenPipeError:
        # Console scripts call main() directly, so the __main__ guard never runs.
        # A closed pipe is a normal pipeline ending, not a failure.
        return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except BrokenPipeError:
        # `ctx map . | head` closes stdout early. That is a normal shell pipeline,
        # not an error, so exit 0 without a traceback.
        sys.stderr.close()
        raise SystemExit(0)
