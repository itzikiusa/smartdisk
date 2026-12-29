"""Small source inventory for these two engines. No compiler or build is run."""
from hashlib import sha256
from pathlib import Path
import re
from statistics import median


ROOT = Path(__file__).resolve().parents[1]


def code_lines(source):
    return [line for raw in source.splitlines() if (line := raw.partition("//")[0].strip())]


def shared_sources():
    counts = {"Swift": 0, "C": 0}
    for source in (ROOT / "Sources").rglob("*"):
        if source.suffix in (".swift", ".c", ".h"):
            language = "Swift" if source.suffix == ".swift" else "C"
            counts[language] += len(code_lines(source.read_text()))
    return counts


def decisions(body):
    # Count source-level choices explicitly. Rust error propagation can branch
    # even when formatted as a single expression. A closure's || is a delimiter.
    logical = re.sub(r"\bmove\s*\|\|", "", body)
    counts = dict(
        conditions=len(re.findall(r"\bif\b", body)),
        loops=len(re.findall(r"\b(?:while|for)\b", body)),
        match_choices=body.count("=>") - len(re.findall(r"\bmatch\b", body)),
        short_circuit=logical.count("||") + logical.count("&&"),
        propagation=body.count("?"),
        let_else=len(re.findall(r"\blet\s+(?:Some|Ok)\([^\n]*?\)\s*=\s*[^\n]*?\belse\b", body)),
    )
    return dict(**counts, decisions=sum(counts.values()))


def functions(source):
    # Both current sources use line comments, ordinary strings and named fn
    # declarations. Omit foreign declarations, which have no function bodies.
    text = re.sub(r'"(?:\\.|[^"\\])*"|//[^\n]*', lambda m: '""' if m[0].startswith('"') else "", source)
    text = re.sub(r"\bneeds\s*\{\s*Blocks\s*\}", "", text)
    headers = list(re.finditer(r"\bfn\s+(\w+)", text))
    result = {}
    for i, match in enumerate(headers):
        end = headers[i + 1].start() if i + 1 < len(headers) else len(text)
        fragment = text[match.start():end]
        start = fragment.find("{")
        if start < 0 or re.search(r'(?:;|=\s*"")\s*$', fragment[:start], re.M):
            continue
        depth = 0
        for index in range(start, len(fragment)):
            depth += (fragment[index] == "{") - (fragment[index] == "}")
            if depth == 0:
                break
        if depth or match[1] in result:
            raise ValueError("Check the source inventory parser after syntax changes")
        result[match[1]] = dict(lines=len(code_lines(fragment[:index + 1])),
                                **decisions(fragment[start:index + 1]))
    return result, len(headers) - len(result)


def source_stats(name):
    path = ROOT / ("Rust/src/lib.rs" if name == "rust" else "Blood/blocks.blood")
    contents = path.read_text()
    source, _, tests = contents.partition('\ntest "')
    if name == "rust":
        source, count = re.subn(r"(?m)^#\[cfg\(test\)\]\n(?:mod tests;|use tests::\{[^;{}]+\};)\n", "", source)
        if count != 2:
            raise ValueError("Check Rust test-only declarations")
        tests = (path.parent / "tests.rs").read_text()
    elif not tests:
        raise ValueError("Check the Blood test boundary")
    lines = code_lines(source)
    items, imports = functions(source)
    if imports != 9 or len(re.findall(r"\bpub\s+(?:unsafe\s+extern\s+\"C\"\s+)?fn ", source)) != 4:
        raise ValueError("Recheck the native interface inventory")
    peak = max(items, key=lambda fn: items[fn]["decisions"])
    longest = max(items, key=lambda fn: items[fn]["lines"])
    totals = {k: sum(row[k] for row in items.values()) for k in items[peak] if k != "lines"}
    return dict(code_lines=len(lines), trimmed_characters=sum(map(len, lines)),
                test_lines=len(code_lines(tests)), longest_line=max(map(len, lines)),
                functions=len(items), imports=imports, exports=4, breakdown=items, decisions=totals,
                median_decisions=median(f["decisions"] for f in items.values()),
                most_decisions=peak, longest_function=longest, source_sha256=sha256(path.read_bytes()).hexdigest())
