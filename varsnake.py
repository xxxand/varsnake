#!/usr/bin/env python3
"""Rename C++ identifiers using Clang's source locations."""

import json
import random
import re
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import chain

VARIABLE_KINDS = {"VarDecl", "ParmVarDecl", "FieldDecl", "BindingDecl"}
FUNCTION_KINDS = {"FunctionDecl", "CXXMethodDecl"}
SPECIAL_FUNCTION_KINDS = {
    "CXXConstructorDecl",
    "CXXDestructorDecl",
    "CXXConversionDecl",
}
ALIAS_KINDS = {"TypeAliasDecl", "TypedefDecl"}
RECORD_KINDS = {
    "CXXRecordDecl",
    "ClassTemplateSpecializationDecl",
    "ClassTemplatePartialSpecializationDecl",
}
RECORD_NAME_KINDS = RECORD_KINDS | {"ClassTemplateDecl"} | SPECIAL_FUNCTION_KINDS
CAST_KINDS = {
    "CXXFunctionalCastExpr",
    "CXXStaticCastExpr",
    "CXXReinterpretCastExpr",
    "CXXConstCastExpr",
    "CXXDynamicCastExpr",
    "CStyleCastExpr",
}
IDENTIFIER = rb"[a-zA-Z_\x80-\xff][a-zA-Z_0-9\x80-\xff]*"
TOKENS = re.compile(
    rb"""//(?:\\\r?\n|[^\r\n])*|/\*[\s\S]*?\*/"""
    rb'|(?:u8|u|U|L)?R"([^\s()\\]{0,16})\([\s\S]*?\)\1"'
    rb"""|(?:u8|u|U|L)?(?:"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*')"""
    rb"""|(?:[0-9]|\.[0-9])(?:[eEpP][+-]|[a-zA-Z_0-9.]|'[a-zA-Z_0-9])*"""
    rb"|(?P<identifier>" + IDENTIFIER + rb")"
)
DIRECTIVE = re.compile(rb"^[ \t]*(?:#|%:)(?:\\[ \t]*\r?\n|[^\r\n])*", re.MULTILINE)
LINE_DIRECTIVE = re.compile(
    rb"(?:#|%:)(?:[ \t]|/\*[\s\S]*?\*/|\\\r?\n)*(?:line\b|[0-9])"
)
TRIVIA = rb"(?:\s|\\\r?\n|//(?:\\\r?\n|[^\r\n])*|/\*[\s\S]*?\*/)*"
SKIP_TRIVIA = re.compile(TRIVIA)
HEADER_DIRECTIVE = re.compile(
    rb"[ \t]*(?:#|%:)"
    + TRIVIA
    + rb"(?:include(?:_next)?|import)\b"
    + TRIVIA
    + rb"(?P<header><[^>\r\n]+>)"
)
SIZEOF_PACK = re.compile(
    TRIVIA.join(
        (rb"sizeof", rb"\.\.\.", rb"\(", rb"(?P<name>" + IDENTIFIER + rb")", rb"\)")
    )
)
TOP_LEVEL_NODE = re.compile(rb"^    \{[ \t]*\r?\n", re.MULTILINE)
END_TOP_LEVEL_NODE = re.compile(rb"^    \},?[ \t]*\r?$", re.MULTILINE)
DECL_LOCATION = re.compile(
    rb'^      "loc": (\{\}|\{\n[\s\S]*?^      \}),', re.MULTILINE
)
CLANG_TOKEN = re.compile(rb"^(\w+) '([^'\r\n]*)'[^\r\n]*?\bLoc=<(.*)>$")
UNDERSCORE_MACRO = re.compile(rb"^#define (_+)(?=[ \t(\r\n]|$)")
ATTRIBUTE_OPENERS = {
    b"__attribute",
    b"__attribute__",
    b"__declspec",
    b"asm",
    b"__asm",
    b"__asm__",
}
MODULE_OPENERS = {b"import", b"module"}
CONTEXTUAL_NAMES = MODULE_OPENERS | {
    b"final",
    b"override",
    b"replaceable_if_eligible",
    b"trivially_relocatable_if_eligible",
}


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


def walk_ast(roots, lambda_scopes=None):
    for root in roots:
        stack = [(root, ())]
        while stack:
            node, scopes = stack.pop()
            # Synthesized special members can refer to fields at the class
            # name's location even though there is no source token to edit.
            if node.get("isImplicit") and node.get("kind") in SPECIAL_FUNCTION_KINDS:
                continue
            children = node.get("inner", ())
            if node.get("explicitlyDefaulted") == "default":
                # An implicit or explicitly defaulted operator can have a
                # synthesized body. Its member accesses have no source tokens.
                children = [
                    child for child in children if child.get("kind") != "CompoundStmt"
                ]
            elif node.get("kind") == "BindingDecl":
                # Aggregate decomposition synthesizes a member access at the
                # binding's spelling, which is a separate identifier.
                children = [child for child in children if child["kind"] != "MemberExpr"]
            if lambda_scopes is not None:
                if node.get("kind") == "LambdaExpr":
                    # The closure's call operator also contains the body.
                    # Capture initializers use the enclosing scope.
                    children = children[:-1]
                if node.get("id") in lambda_scopes:
                    scopes = (lambda_scopes[node["id"]], *scopes)
            yield node, scopes
            stack.extend((child, scopes) for child in reversed(children))


def expansion_offset(location, filename):
    location = location.get("expansionLoc", location)
    if in_main_file(location, filename):
        return location["offset"]
    return None


def lambda_captures(nodes, source, tokens, filename):
    """Recover init-capture declarations and implicit capture bookkeeping."""
    scopes = {}
    declarations = {}
    packs = defaultdict(set)
    synthetic_refs = set()
    for node in nodes:
        if node.get("kind") != "LambdaExpr":
            continue
        closure, *initializers, _ = node["inner"]
        if closure["id"] in scopes:
            continue
        captures = {}
        opaque = False
        fields = (
            child for child in closure.get("inner", ()) if child["kind"] == "FieldDecl"
        )
        for capture, initializer in zip(fields, initializers):
            location = capture["loc"]
            begin = initializer.get("range", {}).get("begin", {})
            offset = expansion_offset(location, filename)
            start = expansion_offset(begin, filename)
            is_pack = capture.get("type", {}).get("qualType", "").endswith("...")
            if offset is None or start is None:
                opaque = True
                if is_pack:
                    packs[None].add(None)
                continue
            if start < offset:
                # Clang anchors the generated read at the capture default
                # instead of at the actual reference in the body.
                for child, _ in walk_ast([initializer]):
                    end = child.get("range", {}).get("end", {})
                    if child.get("kind") == "DeclRefExpr" and (
                        expansion_offset(end, filename) == start
                    ):
                        synthetic_refs.add(child["id"])
                continue

            name = tokens.get(offset)
            if name is None and source[offset : offset + 1] == b"*":
                continue  # [*this]
            if (
                "expansionLoc" in location
                or name is None
                or location.get("tokLen") != len(name)
            ):
                opaque = True
                if is_pack:
                    packs[None].add(None)
                continue
            next_token = SKIP_TRIVIA.match(source, offset + len(name)).end()
            if source[next_token : next_token + 1] in (b"=", b"(", b"{"):
                captures[name] = offset
                declarations[offset] = name
                if is_pack:
                    packs[name].add(offset)
            elif start > offset:
                # An initializer without a spelled delimiter can come from a macro.
                opaque = True
                if is_pack:
                    packs[name].add(None)
        scopes[closure["id"]] = captures, opaque
    return scopes, declarations, packs, synthetic_refs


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
    for node, _ in walk_ast(roots):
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


@dataclass
class RecordNames:
    source: bytes
    filename: str
    declarations: dict[bytes, int]
    blocked: set[bytes]

    def references(self, token_lines):
        """Check the unexpanded spelling of every candidate in the translation unit."""
        filename = re.escape(self.filename.encode())
        plain = re.compile(filename + rb":(\d+):(\d+)")
        starts = [0, *(m.end() for m in re.finditer(rb"\r\n|\r|\n", self.source))]
        positions = defaultdict(set)
        blocked = self.blocked.copy()
        reserved = set()
        previous = b""
        depth = 0
        opening = closing = b""
        in_module = False
        for line in token_lines:
            if macro := UNDERSCORE_MACRO.match(line):
                reserved.add(len(macro[1]))
                continue
            if line.startswith(b"#"):
                continue
            line = line.rstrip(b"\r\n")
            token = CLANG_TOKEN.match(line)
            kind, name, location = token.groups() if token else (line, line, b"")
            # Attribute and asm operands can contain identifiers that aren't
            # C++ declarations, including unknown attributes omitted by the AST.
            if depth:
                depth += (kind == opening) - (kind == closing)
            elif previous == kind == b"l_square":
                opening, closing, depth = b"l_square", b"r_square", 2
            elif previous in ATTRIBUTE_OPENERS and kind == b"l_paren":
                opening, closing, depth = b"l_paren", b"r_paren", 1
            previous = name if name in ATTRIBUTE_OPENERS else kind
            if name in MODULE_OPENERS or kind in MODULE_OPENERS:
                in_module = True
            elif kind == b"semi":
                in_module = False
            if kind != b"identifier":
                continue
            if not name.strip(b"_"):
                reserved.add(len(name))
            if name not in self.declarations:
                continue
            where = plain.fullmatch(location)
            if depth or in_module or where is None:
                blocked.add(name)
            else:
                row, column = map(int, where.groups())
                if 0 < row <= len(starts):
                    positions[name].add(starts[row - 1] + column - 1)
        return positions, blocked, reserved


def prepare_record_names(source, roots, filename):
    declarations = {}
    defined = set()
    blocked = CONTEXTUAL_NAMES.copy()
    for node, _ in walk_ast(roots):
        if not node.get("name"):
            continue
        name = node["name"].encode()
        kind = node["kind"]
        if kind in RECORD_KINDS and not node.get("isImplicit"):
            if node.get("tagUsed") == "union":
                blocked.add(name)
                continue
            loc = node.get("loc", {})
            if in_main_file(loc, filename):
                offset = loc["offset"]
                if (
                    loc["tokLen"] == len(name)
                    and source[offset : offset + len(name)] == name
                ):
                    declarations[name] = min(declarations.get(name, offset), offset)
                    if node.get("completeDefinition"):
                        defined.add(name)
        elif kind not in RECORD_NAME_KINDS and (
            kind.endswith("Decl") or kind in {"LabelStmt", "MemberExpr"}
        ):
            blocked.add(name)
    return RecordNames(
        source, filename, {name: declarations[name] for name in defined}, blocked
    )


def field_initializers(roots, filename):
    for node, _ in walk_ast(roots):
        if node.get("kind") != "CXXConstructorDecl":
            continue
        for child in node.get("inner", ()):
            target = child.get("anyInit", {})
            if target.get("kind") != "FieldDecl":
                continue
            expression = child["inner"][0]
            span = expression.get("range", {})
            begin, end = span.get("begin", {}), span.get("end", {})
            if expression.get("kind") == "CXXDefaultInitExpr" or (
                in_main_file(begin, filename)
                and begin["offset"] == node.get("loc", {}).get("offset")
            ):
                continue  # Implicit initialization has no member name to edit.
            yield target["id"], target["name"].encode(), begin, end


def initializer_references(source, filename, initializers, token_lines):
    """Recover member names omitted from CXXCtorInitializer's JSON range."""
    if not initializers:
        return
    locations = re.compile(
        re.escape(filename.encode()) + rb":(\d+):(\d+)(?P<macro> <Spelling=.*>)?"
    )
    starts = [0, *(m.end() for m in re.finditer(rb"\r\n|\r|\n", source))]
    tokens = []
    indices = {}
    for line in token_lines:
        token = CLANG_TOKEN.match(line.rstrip(b"\r\n"))
        if token is None or (where := locations.fullmatch(token[3])) is None:
            continue
        kind, name, _ = token.groups()
        offset = None
        row, column = map(int, where.groups()[:2])
        if not where["macro"] and 0 < row <= len(starts):
            offset = starts[row - 1] + column - 1
            indices[offset] = len(tokens)
        tokens.append((kind, name, offset))

    closers = {b"l_paren": b"r_paren", b"l_brace": b"r_brace"}
    for target, name, begin, end in initializers:
        location = {}
        first = indices.get(begin["offset"]) if in_main_file(begin, filename) else None
        last = indices.get(end["offset"]) if in_main_file(end, filename) else None
        if first is not None and last is not None:
            # The expression may start at the member name, its opening
            # delimiter, or the first argument, depending on its AST kind.
            for index in range(max(1, first - 2), first + 1):
                kind, spelling, offset = tokens[index]
                if (
                    kind != b"identifier"
                    or spelling != name
                    or offset is None
                    or tokens[index - 1][0] not in (b"colon", b"comma")
                    or index + 1 >= len(tokens)
                ):
                    continue
                closer = closers.get(tokens[index + 1][0])
                if closer and any(
                    index + 1 < close < len(tokens) - 1
                    and tokens[close][0] == closer
                    and tokens[close + 1][0] in (b"comma", b"l_brace")
                    for close in (last, last + 1)
                ):
                    location = {"offset": offset, "tokLen": len(name)}
                    break
        yield target, location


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
    initializer_evidence=(),
    records=None,
    record_evidence=None,
):
    tokens = {
        match.start(): match["identifier"]
        for match in TOKENS.finditer(source)
        if match["identifier"]
    }
    directive_positions = set()
    for line in DIRECTIVE.finditer(source):
        header = HEADER_DIRECTIVE.match(source, line.start(), line.end())
        for token in TOKENS.finditer(source, line.start(), line.end()):
            if not token["identifier"]:
                continue
            offset = token.start()
            if header and header.start("header") < offset < header.end("header"):
                tokens.pop(offset, None)
            else:
                directive_positions.add(offset)
    nodes = [node for node, _ in walk_ast(roots)]
    scopes, captures, packs, synthetic_refs = lambda_captures(
        nodes, source, tokens, filename
    )
    by_id = {}
    by_declaration = {}
    owners = defaultdict(set)
    unrelated_members = set()
    blocked_names = set()
    dependent_members = {
        node["member"].encode()
        for node in nodes
        if node.get("kind") == "CXXDependentScopeMemberExpr" and node.get("member")
    }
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
        if node.get("isParameterPack") and node.get("name"):
            name = node["name"].encode()
            # Clang gives the invented type pack for `auto... args` a
            # different name ("args:auto") from the parameter pack itself.
            packs[name].add(position(node.get("loc", {}), name))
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

    for offset, name in captures.items():
        if offset not in by_declaration and offset not in directive_positions:
            by_declaration[offset] = Symbol(
                name, offset, False, positions={offset}, has_definition=True
            )
            owners[offset].add(offset)

    if captures:
        # Clang refers to init-captures as VarDecls without emitting the
        # declarations. Bind those IDs using the enclosing closure scopes.
        declared = {
            node["id"] for node in nodes if node.get("kind", "").endswith("Decl")
        }
        for node, enclosing in walk_ast(roots, scopes):
            if not enclosing or node.get("kind") != "DeclRefExpr":
                continue
            reference = node.get("referencedDecl", {})
            target = reference.get("id")
            if (
                reference.get("kind") != "VarDecl"
                or target in declared
                or node.get("foundReferencedDecl")
                or node["id"] in synthetic_refs
            ):
                continue
            span = node.get("range", {})
            begin = expansion_offset(span.get("begin", {}), filename)
            end = expansion_offset(span.get("end", {}), filename)
            if begin != end:
                continue  # An init-capture cannot be qualified.
            name = reference["name"].encode()
            for names, opaque in enclosing:
                if name in names:
                    symbol = by_declaration.get(names[name])
                    if (
                        symbol is not None
                        and by_id.setdefault(target, symbol) is not symbol
                    ):
                        blocked_names.add(name)
                    break
                if opaque:
                    # An uneditable capture may shadow one in an outer lambda.
                    if any(name in outer for outer, _ in enclosing):
                        blocked_names.add(name)
                    break

    for node in nodes:
        kind = node.get("kind")
        if kind == "DeclRefExpr":
            if node["id"] in synthetic_refs:
                continue
            target = node.get("referencedDecl", {}).get("id")
        elif kind == "MemberExpr":
            target = node.get("referencedMemberDecl")
        elif kind == "SizeOfPackExpr":
            # Clang provides the pack's spelling but no declaration ID.
            name = node["name"].encode()
            candidates = packs.get(name, ())
            span = node["range"]
            begin, end = span["begin"], span["end"]
            if (
                len(candidates) == 1
                and None not in packs
                and in_main_file(begin, filename)
                and in_main_file(end, filename)
                and (symbol := by_declaration.get(next(iter(candidates)))) is not None
                and (
                    match := SIZEOF_PACK.fullmatch(
                        source, begin["offset"], end["offset"] + end["tokLen"]
                    )
                )
                and match["name"] == name
                and match.start("name") not in directive_positions
            ):
                offset = match.start("name")
                symbol.positions.add(offset)
                owners[offset].add(symbol.declaration)
            else:
                blocked_names.add(name)
            continue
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
            if kind == "MemberExpr" and target and node.get("name"):
                name = node["name"].encode()
                end = node.get("range", {}).get("end", {})
                offset = position(end, name)
                if offset is not None:
                    unrelated_members.add(offset)
            continue
        offset = position(node.get("range", {}).get("end", {}), symbol.name)
        if offset is None:
            symbol.blocked = True
        else:
            symbol.positions.add(offset)
            owners[offset].add(symbol.declaration)

    for target, location in initializer_evidence:
        symbol = by_id.get(target)
        if symbol is None:
            continue
        offset = position(location, symbol.name)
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

    record_reserved = set()
    if records is not None:
        proven, blocked_records, record_reserved = record_evidence or ({}, set(), set())
        spellings = defaultdict(set)
        for offset, name in tokens.items():
            if name in records.declarations:
                spellings[name].add(offset)
        blocked_records = blocked_records | records.blocked | set(captures.values())
        # A spelling group keeps dependent type references and specializations
        # in sync, provided no token is shared with a different kind of symbol.
        for name, declaration in records.declarations.items():
            if declaration in by_declaration:
                continue
            positions = spellings[name]
            blocked = (
                name in blocked_records
                or positions != proven.get(name)
                or not positions.isdisjoint(directive_positions)
                or any(offset in owners for offset in positions)
            )
            by_declaration[declaration] = Symbol(
                name, declaration, False, positions, blocked, has_definition=True
            )
            if not blocked:
                for offset in positions:
                    owners[offset].add(declaration)

    # An unaccounted spelling may be a dependent reference, an inactive branch
    # or a use for which Clang's JSON has no location (e.g. a designated initializer).
    blocked_names.update(
        name
        for offset, name in tokens.items()
        if offset not in owners
        and (offset not in unrelated_members or name in dependent_members)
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
        and symbol.positions.isdisjoint(unrelated_members)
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

    reserved = {
        len(name) for name in tokens.values() if not name.strip(b"_")
    } | record_reserved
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


def native_record_evidence(records, clang, filename):
    import subprocess

    with (
        subprocess.Popen(
            [*clang, "-Xclang", "-dump-tokens", "--", filename],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        ) as tokens,
        subprocess.Popen(
            [*clang, "-E", "-dD", "--", filename],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as preprocessor,
    ):
        # Reserve macros from headers even when an unused definition doesn't
        # appear in the original token stream.
        macros = filter(UNDERSCORE_MACRO.match, preprocessor.stdout)
        evidence = records.references(chain(tokens.stderr, macros))
        if tokens.wait() == preprocessor.wait() == 0:
            return evidence
    return None


def native_initializer_evidence(source, roots, clang, filename):
    import subprocess

    initializers = list(field_initializers(roots, filename))
    if initializers and not LINE_DIRECTIVE.search(source):
        with subprocess.Popen(
            [*clang, "-Xclang", "-dump-tokens", "--", filename],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        ) as process:
            evidence = list(
                initializer_references(source, filename, initializers, process.stderr)
            )
            if process.wait() == 0:
                return evidence
    return [(target, {}) for target, *_ in initializers]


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
    parser.add_argument(
        "--types", action="store_true", help="also rename struct and class types"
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
        records = record_evidence = None
        if args.types:
            records = prepare_record_names(source, roots, filename)
            if records.declarations and not LINE_DIRECTIVE.search(source):
                record_evidence = native_record_evidence(records, clang, filename)
        result, renamed, skipped = rename(
            source,
            roots,
            filename,
            args.order,
            args.seed,
            functions=args.functions,
            aliases=args.aliases,
            alias_evidence=evidence,
            initializer_evidence=native_initializer_evidence(
                source, roots, clang, filename
            ),
            records=records,
            record_evidence=record_evidence,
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
