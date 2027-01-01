#!/usr/bin/env python3
"""Rename C++ identifiers using Clang's source locations."""

import json
import random
import re
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field

VARIABLE_KINDS = {"VarDecl", "ParmVarDecl", "FieldDecl", "BindingDecl"}
FUNCTION_KINDS = {"FunctionDecl", "CXXMethodDecl"}
SPECIAL_FUNCTION_KINDS = {
    "CXXConstructorDecl",
    "CXXDestructorDecl",
    "CXXConversionDecl",
}
ALIAS_KINDS = {"TypeAliasDecl", "TypedefDecl"}
CAST_KINDS = {
    "CXXFunctionalCastExpr",
    "CXXStaticCastExpr",
    "CXXReinterpretCastExpr",
    "CXXConstCastExpr",
    "CXXDynamicCastExpr",
    "CStyleCastExpr",
}
TOKENS = re.compile(
    rb"""//(?:\\\r?\n|[^\r\n])*|/\*[\s\S]*?\*/"""
    rb'|(?:u8|u|U|L)?R"([^\s()\\]{0,16})\([\s\S]*?\)\1"'
    rb"""|(?:u8|u|U|L)?(?:"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*')"""
    rb"""|(?:[0-9]|\.[0-9])(?:[eEpP][+-]|[a-zA-Z_0-9.]|'[a-zA-Z_0-9])*"""
    rb"""|(?P<identifier>[a-zA-Z_\x80-\xff][a-zA-Z_0-9\x80-\xff]*)"""
)
DIRECTIVE = re.compile(rb"^[ \t]*(?:#|%:)(?:\\[ \t]*\r?\n|[^\r\n])*", re.MULTILINE)
LINE_DIRECTIVE = re.compile(
    rb"(?:#|%:)(?:[ \t]|/\*[\s\S]*?\*/|\\\r?\n)*(?:line\b|[0-9])"
)
TOP_LEVEL_NODE = re.compile(rb"^    \{[ \t]*\r?\n", re.MULTILINE)
END_TOP_LEVEL_NODE = re.compile(rb"^    \},?[ \t]*\r?$", re.MULTILINE)
DECL_LOCATION = re.compile(
    rb'^      "loc": (\{\}|\{\n[\s\S]*?^      \}),', re.MULTILINE
)


@dataclass
class Symbol:
    name: bytes
    declaration: int
    is_function: bool
    positions: set[int] = field(default_factory=set)
    blocked: bool = False
    has_definition: bool = False


def in_main_file(location, filename):
    return (
        "offset" in location
        and "includedFrom" not in location
        and location.get("file", filename) == filename
    )


def main_declarations(dump, filename):
    """Read Clang's top-level JSON entries without decoding the header ASTs."""
    end = 0
    while start := TOP_LEVEL_NODE.search(dump, end):
        close = END_TOP_LEVEL_NODE.search(dump, start.end())
        if close is None:
            raise ValueError("Clang returned an incomplete AST")
        end = close.end()
        match = DECL_LOCATION.search(dump, start.end(), end)
        if match:
            location = json.loads(match[1])
            if in_main_file(location.get("expansionLoc", location), filename):
                yield json.loads(dump[start.start() : end].rstrip().removesuffix(b","))


def walk_ast(roots):
    for root in roots:
        stack = [root]
        while stack:
            node = stack.pop()
            # Synthesized special members can refer to fields at the class
            # name's location even though there is no source token to edit.
            if node.get("isImplicit") and node.get("kind") in SPECIAL_FUNCTION_KINDS:
                continue
            yield node
            stack.extend(reversed(node.get("inner", ())))


def alias_reference(node):
    """Return the bound type and the source span that spells it, when available."""
    kind = node.get("kind")
    span = node.get("range", {})
    begin = span.get("begin", {})
    end = span.get("end", {})
    loc = node.get("loc", {})
    if kind in VARIABLE_KINDS or kind == "TypedefDecl":
        return node.get("type", {}), begin, {**loc, "tokLen": 0}
    if kind == "TypeAliasDecl":
        return node.get("type", {}), loc, end
    if kind == "UnaryExprOrTypeTraitExpr":
        return node.get("argType", {}), begin, end
    if kind in CAST_KINDS:
        operands = node.get("inner", ())
        if operands:
            end = operands[0].get("range", {}).get("begin", {})
        return node.get("type", {}), begin, end
    return {}, {}, {}


@dataclass
class AliasProbe:
    source: bytes
    marker: bytes
    boundaries: list[int]
    shifts: list[int]

    @property
    def text(self):
        return self.source.decode()

    def references(self, diagnostics, token_lines, filename):
        """Translate semantic diagnostics back to unexpanded source tokens."""
        location = re.escape(filename.encode()) + rb":(\d+):(\d+)"
        plain_token = re.compile(rb"^identifier '.+'[^\n]*Loc=<" + location + rb">$")
        plain_locations = {
            match.groups()
            for line in token_lines
            if (match := plain_token.match(line.rstrip(b"\r\n")))
        }
        diagnostic = re.compile(
            rb"^(.*):(\d+):(\d+): warning: .* is deprecated: "
            + re.escape(self.marker)
            + rb"(\d+) \[-Wdeprecated-declarations\]$",
            re.MULTILINE,
        )
        starts = [
            0,
            *(match.end() for match in re.finditer(rb"\r\n|\r|\n", self.source)),
        ]
        references = []
        blocked = set()
        for file, line, column, marker_id in diagnostic.findall(diagnostics):
            declaration = int(marker_id)
            if file != filename.encode() or (line, column) not in plain_locations:
                blocked.add(declaration)
                continue
            offset = starts[int(line) - 1] + int(column) - 1
            shift = bisect_right(self.boundaries, offset)
            references.append((declaration, offset - self.shifts[shift]))
        return references, blocked


def prepare_alias_probe(source, roots, filename):
    """Ask Clang to diagnose references to aliases in a temporary source copy."""
    if LINE_DIRECTIVE.search(source):
        # Token dumps report presumed locations after #line.
        return None
    marker = b"varsnake-alias-probe-"
    while marker in source:
        marker += b"-"
    declarations = {}
    for node in walk_ast(roots):
        if node.get("kind") not in ALIAS_KINDS or not node.get("name"):
            continue
        if any(
            child.get("kind") == "DeprecatedAttr" for child in node.get("inner", ())
        ):
            continue
        loc = node.get("loc", {})
        if in_main_file(loc, filename):
            offset = loc["offset"]
            end = offset + loc["tokLen"]
            if source[offset:end] == node["name"].encode():
                declarations[end] = offset
    if not declarations:
        return None

    parts = []
    boundaries = []
    shifts = [0]
    cursor = 0
    for end, offset in sorted(declarations.items()):
        attribute = b' [[deprecated("' + marker + str(offset).encode() + b'")]]'
        parts.extend((source[cursor:end], attribute))
        shifts.append(shifts[-1] + len(attribute))
        boundaries.append(end + shifts[-1])
        cursor = end
    parts.append(source[cursor:])
    return AliasProbe(b"".join(parts), marker, boundaries, shifts)


def rename(
    source,
    roots,
    filename,
    order="sequential",
    seed=None,
    *,
    functions=False,
    aliases=False,
    alias_evidence=((), ()),
):
    tokens = {
        match.start(): match["identifier"]
        for match in TOKENS.finditer(source)
        if match["identifier"]
    }
    directive_positions = {
        token.start()
        for line in DIRECTIVE.finditer(source)
        for token in TOKENS.finditer(source, line.start(), line.end())
        if token["identifier"]
    }
    nodes = list(walk_ast(roots))
    by_id = {}
    by_declaration = {}
    owners = defaultdict(set)
    blocked_names = set()
    kinds = VARIABLE_KINDS.copy()
    if functions:
        kinds.update(FUNCTION_KINDS)
    if aliases:
        kinds.update(ALIAS_KINDS)

    def position(location, name):
        offset = location.get("offset")
        if (
            in_main_file(location, filename)
            and offset not in directive_positions
            and tokens.get(offset) == name
            and location.get("tokLen") == len(name)
        ):
            return offset
        return None

    for node in nodes:
        kind = node.get("kind")
        if kind not in kinds or not node.get("name") or node.get("isImplicit"):
            continue
        if kind == "FunctionDecl" and node["name"] == "main":
            continue
        previous = node.get("previousDecl")
        if (
            kind == "CXXMethodDecl"
            and node.get("storageClass") != "static"
            and previous not in by_id
        ):
            continue
        name = node["name"].encode()
        location = node.get("loc", {})
        offset = position(location, name)
        if offset is None:
            if previous in by_id or in_main_file(
                location.get("expansionLoc", {}), filename
            ):
                blocked_names.add(name)
            continue

        # Instantiations can repeat a declaration at the same source position.
        symbol = by_id.get(previous, by_declaration.get(offset))
        if symbol is None:
            symbol = Symbol(
                name, offset, kind in FUNCTION_KINDS, blocked=bool(previous)
            )
        by_id[node["id"]] = symbol
        by_declaration[offset] = symbol
        symbol.positions.add(offset)
        if kind in FUNCTION_KINDS:
            symbol.has_definition |= any(
                child.get("kind") in {"CompoundStmt", "CXXTryStmt"}
                for child in node.get("inner", ())
            )
        else:
            symbol.has_definition |= (
                node.get("storageClass") != "extern" or "init" in node
            )
        owners[offset].add(symbol.declaration)

    for node in nodes:
        kind = node.get("kind")
        if kind == "DeclRefExpr":
            target = node.get("referencedDecl", {}).get("id")
        elif kind == "MemberExpr":
            target = node.get("referencedMemberDecl")
        elif kind == "UsingShadowDecl":
            # Importing a declaration also uses its name; keep the using line intact.
            symbol = by_id.get(node.get("target", {}).get("id"))
            if symbol is not None:
                symbol.blocked = True
            continue
        else:
            continue
        symbol = by_id.get(target)
        if symbol is None:
            continue
        offset = position(node.get("range", {}).get("end", {}), symbol.name)
        if offset is None:
            symbol.blocked = True
        else:
            symbol.positions.add(offset)
            owners[offset].add(symbol.declaration)

    if aliases:
        for node in nodes:
            type_info, begin, end = alias_reference(node)
            symbol = by_id.get(type_info.get("typeAliasDeclId"))
            if symbol is None:
                continue
            if not (in_main_file(begin, filename) and in_main_file(end, filename)):
                continue
            matches = [
                token.start()
                for token in TOKENS.finditer(
                    source, begin["offset"], end["offset"] + end["tokLen"]
                )
                if token["identifier"] == symbol.name
                and token.start() not in directive_positions
            ]
            if len(matches) == 1 and tokens.get(matches[0]) == symbol.name:
                offset = matches[0]
                symbol.positions.add(offset)
                owners[offset].add(symbol.declaration)

        references, blocked_aliases = alias_evidence
        for declaration in blocked_aliases:
            symbol = by_declaration.get(declaration)
            if symbol is not None:
                symbol.blocked = True
        for declaration, offset in references:
            symbol = by_declaration.get(declaration)
            if symbol is None:
                continue
            if tokens.get(offset) != symbol.name or offset in directive_positions:
                symbol.blocked = True
                continue
            symbol.positions.add(offset)
            owners[offset].add(symbol.declaration)

    # An unaccounted spelling may be a dependent reference, an inactive branch
    # or a use for which Clang's JSON has no location (e.g. a designated initializer).
    blocked_names.update(
        name for offset, name in tokens.items() if offset not in owners
    )
    symbols = sorted(
        (
            symbol
            for offset, symbol in by_declaration.items()
            if offset == symbol.declaration
        ),
        key=lambda symbol: symbol.declaration,
    )
    eligible_declarations = {
        symbol.declaration
        for symbol in symbols
        if not symbol.blocked
        and symbol.has_definition
        and symbol.name not in blocked_names
        and all(len(owners[offset]) == 1 for offset in symbol.positions)
    }
    # Give overloads the same spelling. Keeping same-named functions together
    # also preserves lookup across namespaces (e.g. argument-dependent lookup).
    blocked_functions = {
        symbol.name
        for symbol in symbols
        if symbol.is_function and symbol.declaration not in eligible_declarations
    }
    groups = defaultdict(list)
    for symbol in symbols:
        if symbol.declaration in eligible_declarations:
            if not symbol.is_function:
                groups[symbol.declaration].append(symbol)
            elif symbol.name not in blocked_functions:
                groups[symbol.name].append(symbol)

    reserved = {len(name) for name in tokens.values() if not name.strip(b"_")}
    lengths = []
    length = 1
    while len(lengths) < len(groups):
        if length not in reserved:
            lengths.append(length)
        length += 1
    if order == "random":
        random.Random(seed).shuffle(lengths)

    edits = sorted(
        (offset, len(symbol.name), length)
        for group, length in zip(groups.values(), lengths)
        for symbol in group
        for offset in symbol.positions
    )
    result = bytearray()
    end = 0
    for offset, size, length in edits:
        result.extend(source[end:offset])
        result.extend(b"_" * length)
        end = offset + size
    result.extend(source[end:])
    renamed = sum(len(group) for group in groups.values())
    return bytes(result), renamed, len(symbols) - renamed


def native_alias_evidence(probe, clang, filename):
    import subprocess
    import tempfile
    from pathlib import Path

    # Keep the original path and include search while supplying the probe copy.
    with tempfile.TemporaryDirectory() as directory:
        copy = Path(directory) / "input.cpp"
        copy.write_bytes(probe.source)
        overlay = Path(directory) / "overlay.json"
        overlay.write_text(
            json.dumps(
                {
                    "version": 0,
                    "use-external-names": False,
                    "roots": [
                        {
                            "type": "file",
                            "name": filename,
                            "external-contents": str(copy),
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        command = [*clang, "-ivfsoverlay", str(overlay)]
        diagnostics = subprocess.run(
            [
                *command,
                "-Wno-everything",
                "-Wdeprecated-declarations",
                "-Wsystem-headers",
                "-fno-color-diagnostics",
                "-fno-caret-diagnostics",
                "-Xclang",
                "-fno-diagnostics-use-presumed-location",
                "--",
                filename,
            ],
            capture_output=True,
            check=False,
        )
        if diagnostics.returncode or probe.marker not in diagnostics.stderr:
            return (), ()

        with subprocess.Popen(
            [*command, "-Xclang", "-dump-tokens", "--", filename],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        ) as process:
            evidence = probe.references(diagnostics.stderr, process.stderr, filename)
            return evidence if process.wait() == 0 else ((), ())


def main():
    import argparse
    import mmap
    import subprocess
    import sys
    import tempfile
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="UTF-8 C++ source file")
    parser.add_argument("-o", "--output", help="output path, or - for standard output")
    parser.add_argument(
        "--order", choices=("sequential", "random"), default="sequential"
    )
    parser.add_argument("--seed", help="repeatable seed for random order")
    parser.add_argument(
        "--functions", action="store_true", help="also rename user-defined functions"
    )
    parser.add_argument(
        "--aliases",
        action="store_true",
        help="also rename using and typedef type aliases",
    )
    parser.add_argument("--std", default="c++20", help="C++ standard (default: c++20)")
    parser.add_argument("--clang", default="clang++", help="Clang C++ executable")
    args = parser.parse_args()

    try:
        input_path = args.input.resolve()
        output_path = args.input.with_stem(args.input.stem + "_varsnake")
        if args.output and args.output != "-":
            output_path = Path(args.output)
        if args.output != "-" and (
            output_path.resolve() == input_path
            or (output_path.exists() and output_path.samefile(input_path))
        ):
            parser.error("output must be different from the input file")

        source = input_path.read_bytes()
        source.decode("utf-8")
        filename = str(input_path)
        clang = [args.clang, f"-std={args.std}", "-x", "c++", "-fsyntax-only"]
        with tempfile.TemporaryFile() as ast_file:
            status = subprocess.run(
                [*clang, "-Xclang", "-ast-dump=json", "--", filename],
                stdout=ast_file,
                check=False,
            )
            if status.returncode:
                return 1
            with mmap.mmap(ast_file.fileno(), 0, access=mmap.ACCESS_READ) as dump:
                roots = list(main_declarations(dump, filename))
        evidence = ((), ())
        if args.aliases and (probe := prepare_alias_probe(source, roots, filename)):
            evidence = native_alias_evidence(probe, clang, filename)
        result, renamed, skipped = rename(
            source,
            roots,
            filename,
            args.order,
            args.seed,
            functions=args.functions,
            aliases=args.aliases,
            alias_evidence=evidence,
        )
        if args.output == "-":
            sys.stdout.buffer.write(result)
        else:
            output_path.write_bytes(result)
        print(f"Renamed {renamed} identifier(s); skipped {skipped}.", file=sys.stderr)
    except (OSError, ValueError) as error:
        parser.exit(1, f"varsnake: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
