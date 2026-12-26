#!/usr/bin/env python3
"""RefCheck — review citations without rewriting the supplied bibliography."""
import argparse
from pathlib import Path
from dataclasses import dataclass, field
from typing import List
from concurrent.futures import ThreadPoolExecutor
import copy

from src.review import Review, check_paths, corrected_copy, load_entries, render_report, write_new
from src.fetcher import (
    ArxivFetcher, CrossRefFetcher, DBLPFetcher, FetchResult, track_failures,
    SemanticScholarFetcher, OpenAlexFetcher, ScholarFetcher
)
from src.comparator import MetadataComparator, resolve_year, CURRENT_YEAR
from src.sanitizer import BibSanitizer
from src.local_db import LocalConferenceDB
from src.ui import BibUI
from src.utils import TextNormalizer


@dataclass
class WorkflowStep:
    name: str
    enabled: bool = True
    display_name: str = ""
    priority: int = 0

@dataclass
class WorkflowConfig:
    steps: List[WorkflowStep] = field(default_factory=list)
    def get_enabled_steps(self) -> List[WorkflowStep]:
        return sorted([s for s in self.steps if s.enabled], key=lambda x: x.priority)

def get_default_workflow() -> WorkflowConfig:
    return WorkflowConfig(steps=[
        WorkflowStep("arxiv_id", True, "arXiv by ID", 0),
        WorkflowStep("crossref_doi", True, "CrossRef by DOI", 1),
        WorkflowStep("semantic_scholar", True, "Semantic Scholar", 2),
        WorkflowStep("dblp", True, "DBLP", 3),
        WorkflowStep("openalex", True, "OpenAlex", 4),
        WorkflowStep("arxiv_title", True, "arXiv by Title", 5),
        WorkflowStep("crossref_title", True, "CrossRef by Title", 6),
        WorkflowStep("google_scholar", False, "Google Scholar", 7),
    ])

def main():
    parser = argparse.ArgumentParser(description="Check BibTeX entries without changing the input.")
    parser.add_argument("--bib", "-b", required=True, type=Path, help="Source .bib file (read only)")
    parser.add_argument("--output", "-o", type=Path, help="New report path (Markdown, or JSON for .json)")
    parser.add_argument("--offline", action="store_true", help="Only check formatting and the bundled DBLP index")
    parser.add_argument("--write-bib", type=Path, help="Write proposed changes to a separate, new .bib file")
    parser.add_argument("--interactive", action="store_true", help="Choose uncertain online matches for --write-bib")
    args = parser.parse_args()
    if args.output and args.output.suffix.lower() == ".bib":
        parser.error("--output writes reports. Use --write-bib for a corrected .bib copy.")
    if args.interactive and (not args.write_bib or args.offline):
        parser.error("--interactive requires --write-bib and online mode")
    try:
        run_fix_and_verify(args.bib, get_default_workflow(), offline=args.offline,
                           output=args.output, write_bib=args.write_bib, interactive=args.interactive)
    except (KeyboardInterrupt, EOFError):
        parser.exit(130, "Cancelled. Input unchanged.\n")
    except (OSError, ValueError) as exc:
        parser.exit(2, f"RefCheck: {exc}\n")


def create_fetchers():
    return {
        "arxiv": ArxivFetcher(), "crossref": CrossRefFetcher(),
        "semantic": SemanticScholarFetcher(), "openalex": OpenAlexFetcher(),
        "dblp": DBLPFetcher(), "scholar": ScholarFetcher(),
    }


def choose_candidate(entry, candidates):
    BibUI().show_manual_review(entry, candidates[0], candidates, apply_fix)
    while True:
        choice = input("Select a candidate number, [s]kip, or [q]uit without writing: ").strip().lower()
        if choice in ("", "s"):
            return None
        if choice == "q":
            raise KeyboardInterrupt
        if choice.isdigit() and 1 <= int(choice) <= len(candidates):
            return candidates[int(choice) - 1]


def same_doi(left, right):
    def normalize(value):
        return str(value).strip().lower().removeprefix("https://doi.org/")
    return not left or not right or normalize(left) == normalize(right)


def check_one(entry, workflow, local, fetchers, comparator, interactive):
    review = Review(entry.key, entry.title)
    for field in ("title", "author", "year"):
        if not getattr(entry, field).strip():
            review.issues.append(f"Missing {field}")
    # Sanitizer rules can remove user fields. Show suggestions without applying them.
    fixes = BibSanitizer().sanitize_all([copy.deepcopy(entry)]).get(entry.key, [])
    review.issues.extend("Formatting suggestion: " + f.description for f in fixes)
    if not entry.title and not entry.doi and not entry.arxiv_id:
        review.status = "review"
        return review

    official = local.lookup(entry.title) if entry.title and local.is_loaded else None
    if official:
        review.source = "DBLP local " + official.source_file
        data = FetchResult(title=official.title, authors=TextNormalizer.parse_author_list(" ".join(official.author.split())),
                           year=official.year, doi=official.doi)
        comparison = comparator.compare(entry, data, "local_db")
        review.issues.extend(comparison.issues)
        if not same_doi(entry.doi, official.doi):
            review.issues.append("DOI differs from local record")
            review.status = "review"
        elif not entry.author or not comparison.author_match or comparison.author_initial_conflict:
            review.status = "review"
        else:
            review.changes = apply_local_fix(entry, official)
            review.status = "proposed" if review.changes else "local match"
        return review

    if not local.is_loaded:
        review.unavailable.append("DBLP local")
    if fetchers is None:
        review.source = "DBLP local"
        review.status = "unavailable" if review.unavailable else "not in local index"
        return review

    query = copy.deepcopy(entry)
    with track_failures() as failures:
        best, candidates = validate_entry(query, workflow, fetchers, comparator)
    review.unavailable.extend(sorted(failures))
    doi_conflict = bool(entry.doi and not query.doi)
    if doi_conflict:
        review.issues.append("DOI resolves to a different title. Original DOI retained.")
    if not candidates:
        review.status = "review" if doi_conflict else ("unavailable" if failures else "no match")
        return review

    review.source = best.source
    review.issues.extend(best.issues)
    if not same_doi(entry.doi, getattr(best.fetched_data, "doi", "")):
        doi_conflict = True
        review.issues.append("DOI differs from candidate")
    eligible = [c for c in candidates if c.confidence > 0.85 and c.is_match
                and not c.author_initial_conflict and same_doi(entry.doi, c.fetched_data.doi)]
    if best in eligible and not doi_conflict and entry.author and entry.title:
        review.changes = apply_fix(entry, best.fetched_data, all_candidates=eligible)
        review.status = "proposed" if review.changes else "match"
    else:
        review.status = "review"
    if interactive:
        review.candidates = candidates
    return review


def run_fix_and_verify(bib_path, workflow, *, offline=False, output=None, write_bib=None, interactive=False):
    """Prepare all results in memory. The source is never a save destination."""
    source = Path(bib_path)
    check_paths(source, [p for p in (output, write_bib) if p is not None])
    original = source.read_bytes()
    raw, entries = load_entries(original)
    proposed = copy.deepcopy(entries)
    local = LocalConferenceDB()
    local.load()
    fetchers = None if offline else create_fetchers()
    comparator = MetadataComparator()

    def inspect(entry):
        return check_one(entry, workflow, local, fetchers, comparator, interactive)

    # map keeps input order regardless of the order in which services respond.
    with ThreadPoolExecutor(max_workers=min(8, len(entries))) as pool:
        reviews = list(pool.map(inspect, proposed))

    by_key = {review.key: review for review in reviews}
    for keys in BibSanitizer.find_duplicates(entries).values():
        for key in keys:
            by_key[key].issues.append("Repeated title: " + ", ".join(keys))
    if interactive:
        for entry, review in zip(proposed, reviews):
            if review.status == "review" and getattr(review, "candidates", None):
                chosen = choose_candidate(entry, review.candidates)
                if chosen:
                    review.changes = apply_fix(entry, chosen.fetched_data)
                    review.source = chosen.source
                    review.status = "selected"

    outputs = []
    if write_bib:
        outputs.append((write_bib, corrected_copy(original, raw, entries, proposed)))
    report = render_report(reviews, offline)
    if output:
        text = render_report(reviews, offline, as_json=True) if output.suffix.lower() == ".json" else report
        outputs.append((output, text.encode("utf-8")))
    write_new(outputs)
    print(report)
    for path, _ in outputs:
        print(f"Created {path}")
    return reviews


def apply_local_fix(entry, official) -> list:
    """
    Propose metadata from a matching conference record.
    Only updates year, booktitle, and entry type — not authors or title,
    since DBLP data for those may have different formatting conventions.
    """
    changes = []
    
    # Use the year of the matched proceedings record.
    if official.year and official.year != entry.year:
        year_int = int(official.year) if official.year.isdigit() else 0
        if 1950 <= year_int <= CURRENT_YEAR:
            changes.append(f"Year: {entry.year} -> {official.year} [local_db]")
            entry.year = official.year
    
    # Entry type upgrade: misc/article → inproceedings if booktitle exists
    if official.booktitle and entry.entry_type.lower() in ('misc', 'article'):
        old_type = entry.entry_type
        entry.entry_type = 'inproceedings'
        if 'ENTRYTYPE' in entry.raw_entry:
            entry.raw_entry['ENTRYTYPE'] = 'inproceedings'
        # Clear journal if it was arXiv
        if entry.journal and 'arxiv' in entry.journal.lower():
            entry.journal = ""
            if 'journal' in entry.raw_entry:
                del entry.raw_entry['journal']
        changes.append(f"Type: @{old_type} → @inproceedings [local_db]")
    
    # Booktitle: adopt from DB if missing or different
    if official.booktitle and not entry.booktitle:
        entry.booktitle = official.booktitle
        entry.raw_entry['booktitle'] = official.booktitle
        changes.append(f"Booktitle: [Added] {official.booktitle[:50]}... [local_db]")
    
    # DOI: adopt if missing
    if official.doi and not entry.doi:
        entry.doi = official.doi
        entry.raw_entry['doi'] = official.doi
        changes.append(f"DOI: [Added] {official.doi} [local_db]")
    
    return changes


def apply_fix(entry, data, all_candidates=None) -> list:
    """Update entry metadata from fetched data. Returns list of changes strings."""
    changes = []
    
    # Helper to clean string
    def clean(s): return str(s).strip() if s else ""
    
    # Title
    new_title = clean(data.title)
    if new_title and new_title.lower() != entry.title.lower():
        changes.append(f"Title: {entry.title} -> {new_title}")
        entry.title = new_title
        
    # Year: Use resolve_year() if we have multiple candidates
    if all_candidates:
        best_year, year_src = resolve_year(all_candidates, bib_year=entry.year)
        if best_year and best_year != entry.year:
            if int(best_year) > CURRENT_YEAR:
                changes.append(f"⚠ Skip suspicious future year {best_year} from {year_src}")
            else:
                changes.append(f"Year: {entry.year} -> {best_year} [{year_src}]")
                entry.year = best_year
    else:
        # Single candidate fallback
        new_year = clean(getattr(data, 'year', ''))
        if new_year and new_year != entry.year:
            if new_year.isdigit() and int(new_year) > CURRENT_YEAR:
                changes.append(f"⚠ Skip suspicious future year {new_year}")
            else:
                changes.append(f"Year: {entry.year} -> {new_year}")
                entry.year = new_year
        
    # Author: Smart Merge Strategy
    # Check for author initial conflict first
    has_initial_conflict = False
    if all_candidates:
        for cand in all_candidates:
            if hasattr(cand, 'author_initial_conflict') and cand.author_initial_conflict:
                has_initial_conflict = True
                break
    
    if has_initial_conflict:
        # Don't overwrite authors when initials conflict
        changes.append(f"⚠ Author initial conflict detected — preserving bib authors")
    else:
        # Normal author merge logic
        current_authors_raw = TextNormalizer.parse_author_list(entry.author)
        current_authors_norm = [TextNormalizer.normalize_author_name(a) for a in current_authors_raw]
        
        new_authors_list = getattr(data, 'authors', [])
        if isinstance(new_authors_list, str):
            new_authors_list = TextNormalizer.parse_author_list(new_authors_list)
        
        # Strip DBLP disambiguation IDs from new authors
        new_authors_list = [TextNormalizer.strip_dblp_disambiguation_id(str(a)) for a in new_authors_list]
        
        # Also check if the EXISTING bib authors have DBLP disambiguation IDs baked in
        for raw_auth in current_authors_raw:
            if TextNormalizer.has_dblp_disambiguation_id(raw_auth.strip()):
                changes.append(f"⚠ DBLP disambiguation ID detected in author: '{raw_auth.strip()}'")
            
        final_authors = []
        
        for new_auth in new_authors_list:
            new_auth_str = str(new_auth).strip()
            new_auth_norm = TextNormalizer.normalize_author_name(new_auth_str)
            
            # Try to find a match in the existing list
            match_found = False
            for i, old_norm in enumerate(current_authors_norm):
                if old_norm == new_auth_norm:
                    # Found a match! Use the OLD format
                    final_authors.append(current_authors_raw[i].strip())
                    match_found = True
                    break
            
            if not match_found:
                # New author, use the new string
                final_authors.append(new_auth_str)
                
        # Reconstruct the string
        new_author_str = " and ".join(final_authors)
        
        # Check if the result is effectively different from the original full string
        def simple_norm(s): return s.lower().replace(" ", "").strip()
        
        if new_author_str and simple_norm(new_author_str) != simple_norm(entry.author):
             old_auth = (entry.author[:50] + '...') if len(entry.author) > 50 else entry.author
             new_auth_disp = (new_author_str[:50] + '...') if len(new_author_str) > 50 else new_author_str
             changes.append(f"Author: {old_auth} -> {new_auth_disp}")
             entry.author = new_author_str
         
    # Optional fields (doi, journal, etc.)
    if hasattr(data, 'doi') and data.doi and not entry.doi:
        changes.append(f"DOI: [Added] {data.doi}")
        entry.doi = data.doi

    return changes


def validate_entry(entry, workflow, fetchers, comparator):
    """Validate a single entry against configured data sources. Returns (best_result, all_results)."""
    from src.utils import TextNormalizer
    
    results = []
    
    for step in workflow.get_enabled_steps():
        result = None
        data = None
        
        if step.name == "arxiv_id" and entry.has_arxiv:
            data = fetchers['arxiv'].fetch_by_id(entry.arxiv_id)
            if data: result = comparator.compare(entry, data, "arxiv")
        
        elif step.name == "crossref_doi" and entry.doi:
            data = fetchers['crossref'].search_by_doi(entry.doi)
            if data:
                # DOI cross-validation: check if the DOI actually resolves to this paper
                from src.sanitizer import BibSanitizer
                doi_fixes = BibSanitizer().check_doi_title_match(entry, data)
                if doi_fixes:
                    # DOI points to a different work — skip this result
                    # The fixes have already cleared the bad DOI from the entry
                    result = None
                else:
                    result = comparator.compare(entry, data, "crossref")
        
        elif step.name == "semantic_scholar" and entry.title:
            data = fetchers['semantic'].fetch_by_doi(entry.doi) if entry.doi else None
            if not data:
                data = fetchers['semantic'].search_by_title(entry.title)
            if data: result = comparator.compare(entry, data, "semantic_scholar")
        
        elif step.name == "dblp" and entry.title:
            data = fetchers['dblp'].search_by_title(entry.title)
            if data: result = comparator.compare(entry, data, "dblp")
        
        elif step.name == "openalex" and entry.title:
            data = fetchers['openalex'].fetch_by_doi(entry.doi) if entry.doi else None
            if not data:
                data = fetchers['openalex'].search_by_title(entry.title)
            if data: result = comparator.compare(entry, data, "openalex")
        
        elif step.name == "arxiv_title" and entry.title:
            metas = fetchers['arxiv'].search_by_title(entry.title)
            if metas:
                norm1 = TextNormalizer.normalize_for_comparison(entry.title)
                best, best_sim = None, 0
                for m in metas:
                    sim = TextNormalizer.similarity_ratio(
                        norm1, TextNormalizer.normalize_for_comparison(m.title)
                    )
                    if sim > best_sim:
                        best, best_sim = m, sim
                if best and best_sim > 0.5:
                    result = comparator.compare(entry, best, "arxiv")
        
        elif step.name == "crossref_title" and entry.title:
            data = fetchers['crossref'].search_by_title(entry.title)
            if data: result = comparator.compare(entry, data, "crossref")
        
        elif step.name == "google_scholar" and entry.title:
            data = fetchers['scholar'].search_by_title(entry.title)
            if data: result = comparator.compare(entry, data, "scholar")
        
        if result:
            results.append(result)
    
    if results:
        best = max(results, key=lambda r: r.confidence)
        return best, results
    
    # No results
    return comparator.create_unable_result(entry, "Not found in any data source"), []





if __name__ == "__main__":
    main()
