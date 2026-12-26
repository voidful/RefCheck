"""Read a bibliography once and export a review without ever opening the source for writing."""
from collections import Counter
from dataclasses import asdict, dataclass, field
import html
import json
import re

import bibtexparser
from bibtexparser.bparser import BibTexParser
from bibtexparser.bwriter import BibTexWriter

from .parser import BibParser


@dataclass
class Review:
    key: str
    title: str
    status: str = "unverified"
    source: str = ""
    issues: list[str] = field(default_factory=list)
    changes: list[str] = field(default_factory=list)
    unavailable: list[str] = field(default_factory=list)


def load_entries(data):
    # The v1 parser returns some malformed entries as comments instead of raising.
    # Keep a second, unexpanded parse so a corrected copy retains TeX and macros.
    content = data.decode("utf-8-sig")
    raw = bibtexparser.loads(content, parser=BibTexParser(
        interpolate_strings=False, ignore_nonstandard_types=False, common_strings=False))
    if any(re.search(r"(?m)^\s*@[A-Za-z]+[\s{(]", value) for value in raw.comments):
        raise ValueError("Unparsed BibTeX entry. Check the braces and field delimiters.")
    entries = BibParser().parse_content(content)
    keys = [e.key for e in entries]
    if not keys:
        raise ValueError("No bibliography entries found.")
    if keys != [e["ID"] for e in raw.entries]:
        raise ValueError("Not all entries could be read.")
    duplicates = [k for k, count in Counter(keys).items() if count > 1]
    if duplicates:
        raise ValueError("Duplicate citation key(s): " + ", ".join(duplicates))
    return raw, entries


def corrected_copy(original, raw, before, after):
    """Only apply explicitly proposed metadata edits. Preserve unknown fields and order."""
    keys = [e.key for e in before]
    if keys != [e.key for e in after] or keys != [e["ID"] for e in raw.entries]:
        raise ValueError("Citation keys or order changed. Refusing to export.")
    changed = False
    for fields, old, new in zip(raw.entries, before, after):
        for attr in ("entry_type", "title", "author", "year", "doi", "booktitle", "journal"):
            value = getattr(new, attr)
            if value == getattr(old, attr):
                continue
            changed = True
            name = "ENTRYTYPE" if attr == "entry_type" else attr
            if value:
                fields[name] = value
            elif name == "journal" and new.entry_type == "inproceedings":
                fields.pop(name, None)
            else:
                raise ValueError(f"Refusing to clear {name} in {old.key}.")
    if not changed:
        return original
    writer = BibTexWriter()
    writer.order_entries_by = None
    result = writer.write(raw).encode("utf-8")
    parsed, checked = load_entries(result)
    if [e.key for e in checked] != keys:
        raise ValueError("The new bibliography failed the citation-key check.")
    for old, new in zip(raw.entries, parsed.entries):
        if old.keys() != new.keys():
            raise ValueError(f"Field loss detected in {old['ID']}.")
    return result


def check_paths(source, destinations):
    seen = {source.resolve()}
    for path in destinations:
        if path.resolve() in seen:
            raise ValueError("The bibliography and all output paths must be different.")
        if path.exists() or path.is_symlink():
            raise ValueError(f"Output already exists: {path}. Choose a new path.")
        if not path.parent.is_dir():
            raise ValueError(f"Missing output directory: {path.parent}")
        seen.add(path.resolve())


def write_new(outputs):
    """Exclusive creation also protects files created during a slow lookup."""
    created = []
    try:
        for path, data in outputs:
            with path.open("xb") as handle:
                created.append((path, path.stat()))
                handle.write(data)
    except BaseException:
        for path, stat in created:
            if path.exists() and not path.is_symlink() and path.stat().st_ino == stat.st_ino:
                path.unlink()
        raise


def render_report(reviews, offline, as_json=False):
    mode = "offline" if offline else "local + online"
    counts = dict(Counter(item.status for item in reviews))
    if as_json:
        return json.dumps({"mode": mode, "total": len(reviews), "counts": counts,
                           "entries": [asdict(r) for r in reviews]}, indent=2, ensure_ascii=False) + "\n"

    def cell(value):
        return html.escape(" ".join(value.split()), quote=False).replace("|", "&#124;").replace("`", "&#96;")

    rows = [
        f"# RefCheck · {len(reviews)} entries · {mode}", "",
        "Input unchanged. Missing results do not establish that a citation is fabricated.",
        "Check proposed edits against the publication before adopting them.", "",
        "| Key | Status | Source | Title | Findings and proposed edits |",
        "| --- | --- | --- | --- | --- |"
    ]
    for review in reviews:
        notes = review.issues + review.changes
        if review.unavailable:
            notes += ["Unavailable: " + ", ".join(review.unavailable)]
        values = [review.key, review.status, review.source, review.title, " / ".join(notes)]
        rows.append("| " + " | ".join(map(cell, values)) + " |")
    return "\n".join(rows) + "\n"
