"""Code index: walks a repository, splits files into symbol-aware chunks, and serves BM25 search.

Chunking strategy
- Python: real syntax tree (``ast``): every function / method / class becomes a chunk with exact lines.
- JS/TS, Go, Rust, Java, C-like: regex detection of definition lines; a chunk runs to the next definition.
- Everything else (or files with no definitions): 60-line windows with 15 lines of overlap.

Why BM25 and not embeddings here: code search queries are full of identifiers ("aof truncate",
"retry backoff jitter"), which exact-term ranking handles well, and it needs no model download, no GPU
and no API key, so the server starts in milliseconds inside any editor.
"""
from __future__ import annotations

import ast
import fnmatch
import math
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next", "target",
             ".pytest_cache", ".mypy_cache", ".idea", ".vscode", "bin", "vendor", ".tox"}
# never index or serve these, even inside the root: they routinely hold credentials
SECRET_PATTERNS = [".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_ed25519*", "*.p12", "*.pfx",
                   ".npmrc", ".pypirc", "credentials*", "*secret*", ".netrc"]
TEXT_EXT = {".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".c", ".h", ".cc", ".cpp", ".hpp",
            ".cs", ".rb", ".php", ".swift", ".scala", ".sh", ".sql", ".md", ".txt", ".toml", ".yaml", ".yml",
            ".json", ".html", ".css", ".scss", ".vue", ".svelte", ".ini", ".cfg", ".mod", ".proto", ".dockerfile"}
MAX_FILE_BYTES = 512 * 1024
WINDOW, OVERLAP = 60, 15

DEF_PATTERNS = {
    ".go": re.compile(r"^func\s+(?:\([^)]*\)\s*)?(\w+)|^type\s+(\w+)\s+(?:struct|interface)"),
    ".rs": re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?(?:fn|struct|enum|trait|impl)\s+(\w+)"),
    ".java": re.compile(r"^\s*(?:public|private|protected|static|final|\s)*(?:class|interface|enum|record)\s+(\w+)"
                        r"|^\s*(?:public|private|protected)\s+[\w<>\[\], ]+\s+(\w+)\s*\("),
}
_JS = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\*?\s+(\w+)|class\s+(\w+))"
                 r"|^\s*(?:export\s+)?(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?(?:\([^)]*\)|\w+)\s*=>")
for ext in (".js", ".jsx", ".ts", ".tsx", ".vue", ".svelte"):
    DEF_PATTERNS[ext] = _JS
_CLIKE = re.compile(r"^[\w\s\*<>:,]+?\b(\w+)\s*\([^;]*\)\s*\{?\s*$")
for ext in (".c", ".h", ".cc", ".cpp", ".hpp", ".cs"):
    DEF_PATTERNS[ext] = _CLIKE

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+")
_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
STOP = frozenset("the a an of to in for on and or is are be with as by it this that from at if not "
                 "self return def func var let const import package true false none null".split())


def tokenize(text: str) -> list[str]:
    """Identifier-aware: `NamedTemporaryFile` -> namedtemporaryfile, named, temporary, file."""
    out = []
    for w in _WORD.findall(text):
        parts = [p.lower() for chunk in w.split("_") for p in _CAMEL.findall(chunk)]
        low = w.lower()
        if low not in STOP:
            out.append(low)
        if len(parts) > 1:
            out.extend(p for p in parts if len(p) > 1 and p not in STOP)
    return out


def is_secret(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1].lower()
    return any(fnmatch.fnmatch(name, p) for p in SECRET_PATTERNS)


CODE_EXT = {".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".c", ".h", ".cc", ".cpp", ".hpp",
            ".cs", ".rb", ".php", ".swift", ".scala", ".sh", ".sql", ".vue", ".svelte", ".proto"}
_TEST = re.compile(r"(^|/)(tests?|__tests__|spec)/|(_test|\.test|\.spec)\.\w+$|(^|/)test_[^/]+$")
_COMMENT = ("//", "/*", "*", "#", "--", "@")


@dataclass
class Chunk:
    path: str
    start: int          # 1-based, inclusive
    end: int
    symbol: str         # "" for plain windows
    kind: str           # function | class | method | window | definition
    text: str

    @property
    def is_code(self) -> bool:
        return os.path.splitext(self.path)[1].lower() in CODE_EXT

    @property
    def is_test(self) -> bool:
        return bool(_TEST.search(self.path))


def _python_chunks(path: str, src: str) -> list[Chunk]:
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    lines = src.splitlines()
    out: list[Chunk] = []

    def visit(node, parent: str = ""):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                start = min([d.lineno for d in child.decorator_list] + [child.lineno])
                end = child.end_lineno or child.lineno
                name = f"{parent}.{child.name}" if parent else child.name
                kind = "class" if isinstance(child, ast.ClassDef) else ("method" if parent else "function")
                body = "\n".join(lines[start - 1:end])
                if isinstance(child, ast.ClassDef) and end - start > WINDOW:
                    # big class: index its header + docstring; its methods become their own chunks
                    first = child.body[0].lineno if child.body else end
                    body = "\n".join(lines[start - 1:max(first + 5, start)])
                out.append(Chunk(path, start, end, name, kind, body))
                visit(child, name)
    visit(tree)
    return out


def _regex_chunks(path: str, src: str, pattern: re.Pattern) -> list[Chunk]:
    lines = src.splitlines()
    starts = []
    for i, line in enumerate(lines, 1):
        m = pattern.match(line)
        if m:
            name = next((g for g in m.groups() if g), "")
            if name and name not in {"if", "for", "while", "switch", "return", "catch"}:
                # The doc comment ABOVE a definition describes it, so it belongs to this chunk, not the
                # previous one. (Without this, Go's `// Load replays...` was indexed under the function
                # before Load, and searches for what Load does found the wrong code.)
                top = i
                while top > 1 and lines[top - 2].strip().startswith(_COMMENT):
                    top -= 1
                starts.append((top, i, name))
    out = []
    for j, (top, ln, name) in enumerate(starts):
        end = (starts[j + 1][0] - 1) if j + 1 < len(starts) else len(lines)
        end = min(end, ln + 150)   # keep chunks bounded
        out.append(Chunk(path, top, end, name, "definition", "\n".join(lines[top - 1:end])))
    return out


def _windows(path: str, src: str) -> list[Chunk]:
    lines = src.splitlines()
    out, i = [], 0
    while i < max(len(lines), 1):
        end = min(i + WINDOW, len(lines))
        out.append(Chunk(path, i + 1, max(end, 1), "", "window", "\n".join(lines[i:end])))
        if end >= len(lines):
            break
        i += WINDOW - OVERLAP
    return out


def chunk_file(path: str, src: str) -> list[Chunk]:
    ext = os.path.splitext(path)[1].lower()
    chunks = _python_chunks(path, src) if ext == ".py" else (
        _regex_chunks(path, src, DEF_PATTERNS[ext]) if ext in DEF_PATTERNS else [])
    covered = {ln for c in chunks for ln in range(c.start, c.end + 1)}
    n_lines = src.count("\n") + 1
    # module-level code that belongs to no definition (imports, constants, scripts) still gets indexed
    if not chunks or len(covered) < 0.6 * n_lines:
        chunks += [w for w in _windows(path, src) if not set(range(w.start, w.end + 1)) <= covered]
    return chunks


class CodeIndex:
    def __init__(self, root: str | Path, k1: float = 1.2, b: float = 0.75, path_boost: int = 2, symbol_boost: int = 3,
                 test_weight: float = 0.75):
        self.root = Path(root).resolve()
        self.k1, self.b, self.path_boost, self.symbol_boost = k1, b, path_boost, symbol_boost
        self.test_weight = test_weight
        self.mtimes: dict[str, float] = {}
        self.chunks: list[Chunk] = []
        self.refresh()

    # ------------------------------------------------------------------ files
    def iter_files(self):
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
            for f in sorted(filenames):
                p = Path(dirpath) / f
                rel = p.relative_to(self.root).as_posix()
                if is_secret(rel) or p.is_symlink():
                    continue
                ext = p.suffix.lower() or ("." + p.name.lower())
                if ext not in TEXT_EXT and p.name not in {"Makefile", "Dockerfile", "README"}:
                    continue
                try:
                    if p.stat().st_size > MAX_FILE_BYTES:
                        continue
                except OSError:
                    continue
                yield rel, p

    def refresh(self) -> bool:
        """Re-index only if any file was added, removed or modified. Returns True if it rebuilt."""
        current = {rel: p.stat().st_mtime for rel, p in self.iter_files()}
        if current == self.mtimes:
            return False
        self.mtimes = current
        chunks = []
        for rel in sorted(current):
            try:
                src = (self.root / rel).read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            chunks.extend(chunk_file(rel, src))
        self.chunks = chunks
        self._build()
        return True

    def _build(self) -> None:
        self.postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self.lengths = []
        self.symbols: dict[str, list[int]] = defaultdict(list)
        for i, c in enumerate(self.chunks):
            # BM25F-lite: path and symbol name count extra, because they summarise the whole chunk
            toks = tokenize(c.text) + tokenize(c.path.replace("/", " ")) * self.path_boost \
                + tokenize(c.symbol) * self.symbol_boost
            tf = Counter(toks)
            self.lengths.append(sum(tf.values()))
            for t, n in tf.items():
                self.postings[t].append((i, n))
            if c.symbol:
                self.symbols[c.symbol.rsplit(".", 1)[-1].lower()].append(i)
        n = len(self.chunks)
        self.avgdl = sum(self.lengths) / max(n, 1)
        self.idf = {t: math.log(1 + (n - len(p) + 0.5) / (len(p) + 0.5)) for t, p in self.postings.items()}

    # ------------------------------------------------------------------ queries
    def search(self, query: str, k: int = 8, path_glob: str | None = None, include_docs: bool = False,
               test_weight: float | None = None) -> list[tuple[Chunk, float]]:
        """include_docs=False: only source files. READMEs and design docs describe the same concepts in prose and
        would otherwise outrank the code an agent actually needs to read.
        test_weight: tests stay searchable but rank below the implementation they exercise."""
        tw = self.test_weight if test_weight is None else test_weight
        scores: dict[int, float] = defaultdict(float)
        for t in set(tokenize(query)):
            for i, tf in self.postings.get(t, ()):
                norm = self.k1 * (1 - self.b + self.b * self.lengths[i] / self.avgdl)
                scores[i] += self.idf[t] * tf * (self.k1 + 1) / (tf + norm)
        for i in scores:
            if self.chunks[i].is_test:
                scores[i] *= tw
        ranked = sorted(scores.items(), key=lambda kv: -kv[1])
        out = []
        for i, s in ranked:
            c = self.chunks[i]
            if path_glob and not fnmatch.fnmatch(c.path, path_glob):
                continue
            if not include_docs and not c.is_code:
                continue
            out.append((c, s))
            if len(out) == k:
                break
        return out

    def find_symbol(self, name: str) -> list[Chunk]:
        name = name.strip().lower()
        exact = [self.chunks[i] for i in self.symbols.get(name.rsplit(".", 1)[-1], [])]
        if exact:
            return exact
        return [self.chunks[i] for key, ids in self.symbols.items() if name in key for i in ids][:20]
