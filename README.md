# RefCheck

Review a BibTeX file against a bundled DBLP index and optional online sources.
**The input is read-only.** Each citation gets a result, including anything
unmatched, ambiguous or affected by a service outage. Review proposed edits
against the publication before using them in a paper.

[Examples](examples) · [Dependencies](requirements.txt) · [Tests](tests) · [Source](src)

## Check two entries without a network connection

Start in the repository root with Python 3.9+.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python main.py --offline --bib examples/two-references.bib
```

The installation downloads packages. After installation, `--offline` reads only
local files, including `data/index_shards/`. It does not create API clients.

| Example key | Expected result | Why |
| --- | --- | --- |
| `chen2018qa` | `proposed` | The example deliberately says 2019. The [AAAI paper](https://cdn.aaai.org/ojs/11911/11911-13-15439-1-2-20201228.pdf#page=1) and [DOI record](https://doi.org/10.1609/aaai.v32i1.11911) identify the 2018 proceedings. |
| `demoDraft` | `not in local index` | This is a fictional draft. It remains in the bibliography for manual review. |

A missing result alone cannot tell you whether a reference is fabricated.
The local index covers selected proceedings and may lag new publications.
The checks do not assess whether a source supports a claim in your text.

## Save the findings or a separate copy

The first command writes only a report. The second also writes a new bibliography.

```sh
python main.py --offline -b examples/two-references.bib -o review.md
python main.py --offline -b examples/two-references.bib -o review.json --write-bib proposed.bib
```

The new file should contain both keys in their original order. Use `diff -u
examples/two-references.bib proposed.bib` to inspect changes. A reserialized
copy may differ in whitespace, field order and comment formatting. Unknown
fields and TeX markup in unchanged fields are retained. If no changes are
proposed, the copy is byte-identical to the source.

Choose unused output paths on every run. RefCheck refuses to overwrite files,
use the same path twice, or export a copy with missing or reordered citation
keys. Correct duplicate keys, malformed input or invalid UTF-8 first.
Exit status 0 means the check ran. Unresolved citations can still appear in
the report. Input and output errors exit with status 2.

## Check your own file

```sh
# Keep unpublished references on your computer
python main.py -b references.bib --offline -o local-review.md

# Permit online metadata lookup for entries missing from the local index
python main.py -b references.bib -o online-review.json

# Pick uncertain candidates manually and save a separate file
python main.py -b references.bib --interactive --write-bib selected.bib
```

Without `--offline`, lookup may send titles, DOIs and arXiv identifiers to
external databases. Use offline mode for confidential manuscripts.

| Flag | Effect |
| --- | --- |
| `--bib`, `-b` | Required source bibliography, opened for reading only |
| `--offline` | Restrict checks to the file and local DBLP data |
| `--output`, `-o` | New Markdown report, or JSON when the path ends in `.json` |
| `--write-bib` | New BibTeX copy with proposed metadata edits. Omit to check only |
| `--interactive` | Ask before adopting a low-confidence online candidate. Requires `--write-bib`. Type `s` to keep an entry or `q` to cancel before writing |

## Read the report

- `local match` or `match` means the metadata passed the comparison checks.
- `proposed` lists changes for a matching local record or a high-confidence
  online candidate. `selected` means a candidate was chosen interactively.
- `review` flags a conflict or insufficient evidence for automatic changes.
- `not in local index` and `no match` describe the databases queried.
- `unavailable` means at least one lookup failed and there was no usable
  result. Partial failures are also listed alongside successful candidates.

Formatting suggestions are advisory. They do not strip fields from the
bibliography. The JSON report has `mode`, `total`, `counts` and `entries`.
Each entry contains `key`, `title`, `status`, `source`, `issues`, `changes` and
`unavailable`. Check both the suggested edits and any missing sources.

## Data sources and tests

The bundled index uses normalized titles. RefCheck compares author and DOI
information before proposing local changes. Online sources include arXiv,
Crossref, DBLP, Semantic Scholar and OpenAlex. Google Scholar is disabled by
default. Online proposals require a title and author match, confidence above
0.85 and no detected author-initial or DOI conflict.

The parser uses the bibtexparser 1.x interface. Run the offline regression
suite from the repository root with `python -m unittest discover -s tests -v`.

## Contributing

Contributions are welcome. Please use public or fictional entries in examples.

## License

MIT License.
