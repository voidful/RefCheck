# RefCheck

**Citation Hallucination Detector** - Validate your bibliography against multiple academic data sources.

## Features

✅ **Stop Hallucinations** - Instantly flag citations that don't exist or have mismatched metadata

🔍 **Multi-Source Verification** - Validates against:
- arXiv
- CrossRef
- DBLP
- Semantic Scholar
- OpenAlex
- Google Scholar

## Quick Start

```bash
# Install dependencies
pip install -r requirements.txt

# Check a bib file
python main.py --bib references.bib

# Specify output file
python main.py --bib references.bib --output report.md
```

## Usage

```bash
# Simple usage
python main.py --bib references.bib

# With optional output path
python main.py --bib references.bib --output my_report.md
```

## Output

BibGuard generates a markdown report showing:
- ✅ **Verified** entries with matching metadata
- ⚠️ **Issues** with mismatched titles, authors, or years
- ❌ **Not Found** entries that couldn't be verified

## Requirements

- Python 3.9+
- See `requirements.txt`

## License

MIT
