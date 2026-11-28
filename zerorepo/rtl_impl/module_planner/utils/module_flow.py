"""Interface parsing shared by resource audits and frozen-boundary tooling."""
import re
from functools import lru_cache
from zerorepo.rtl_impl.rtl_kg.structure import parse_modules
from zerorepo.rtl_impl.port_contracts import MarkdownPort
from zerorepo.rtl_impl.planning_version import PLANNING_VERSION as VERSION

@lru_cache(maxsize=512)
def _parsed_boundary(cleaned):
    return parse_modules(cleaned)


def ports(frame):
    # Conditional directives are not port names. This is a structural union of
    # declarations; trusted elaboration still applies the frozen macro config.
    cleaned = re.sub(r"(?m)^\s*`(?:ifdef|ifndef|elsif|else|endif|include|define|undef)\b[^\n]*", "", frame)
    modules = _parsed_boundary(cleaned)
    if len(modules) != 1 or set(modules[0].get("diagnostics", [])) - {"preprocessor_requires_elaboration", "ast_incomplete"}:
        raise ValueError("Module boundary must contain one parseable module declaration")
    # The graph parser does not hydrate grouped non-ANSI declarations such as
    # input clk, rst; recover every name from the body, not just its first one.
    attributes = dict(modules[0]["ports"])
    if any(attrs["dir"] not in {"input", "output", "inout"} for attrs in attributes.values()):
        for direction, kind, signed, width, names in re.findall(
                r"\b(input|output|inout)\s+(?:(wire|reg|logic)\s+)?(?:(signed)\s+)?(\[[^;]+?\])?\s*([^;()]+);", frame):
            for declaration in names.split(","):
                name = declaration.strip()
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", name) and name in attributes:
                    attributes[name] = {"dir": direction, "width_expr": width or "1", "signed": bool(signed), "kind": kind}
    result = [MarkdownPort(n, attributes[n]["dir"], attributes[n].get("width_expr") or "1") for n, _ in modules[0]["ports"]]
    if any(p.direction not in {"input", "output", "inout"} for p in result):
        raise ValueError("Module ports need explicit direction declarations")
    return result


def canonical_frame(frame):
    """Normalize both declaration styles; retain parameter declarations verbatim."""
    parsed = {p.name: p for p in ports(frame)}
    # The existing code graph parser handles non-ANSI declarations. Keep them
    # for the public input; codegen receives an ANSI frame for its AST checker.
    # ANSI frames already preserve conditional ports, output reg and parameters.
    # Never flatten preprocessor conditionals into unconditional extra ports.
    match = re.search(r"\bmodule\s+\w+\s*", frame)
    start = frame.index("(", match.end())
    def closing(opening):
        depth = 0
        for index in range(opening, len(frame)):
            depth += (frame[index] == "(") - (frame[index] == ")")
            if depth == 0:
                return index
        raise ValueError("Unbalanced module header")
    if frame[match.end():start].strip().startswith("#"):
        start = frame.index("(", closing(start) + 1)
    end = closing(start)
    header = frame[start + 1:end]
    if re.search(r"\b(?:input|output|inout)\b", header):
        return frame
    declarations = {}
    for name, p in parsed.items():
        width = p.width
        reg = bool(re.search(r"\boutput\s+reg\b[^;]*\b" + re.escape(name) + r"\b", frame))
        signed = bool(re.search(r"\b(?:input|output|inout)\s+(?:(?:wire|reg)\s+)?signed\b[^;]*\b" + re.escape(name) + r"\b", frame))
        declarations[name] = " ".join(x for x in [p.direction, "reg" if reg else "", "signed" if signed else "",
                                                  width if width != "1" else "", name] if x)
    # Replace only port identifiers, leaving ifdef/else/endif lines intact.
    header = "\n".join(line if line.strip().startswith("`") else re.sub(
        r"\b[A-Za-z_][A-Za-z0-9_$]*\b", lambda m: declarations.get(m[0], m[0]), line) for line in header.splitlines())
    parameters = "\n".join(re.findall(r"\b(?:parameter|localparam)\b[^;]+;", frame[end + 1:]))
    return frame[:start + 1] + header + "\n);\n" + parameters + "\nendmodule\n"


