#!/usr/bin/env python3
"""
BibGuard - Citation Hallucination Detector

Validates bibliography entries against multiple academic data sources:
arXiv, CrossRef, DBLP, Semantic Scholar, OpenAlex, and Google Scholar

Usage:
    python main.py --bib references.bib
    python main.py --bib references.bib --output report.md
"""
import argparse
import sys
from pathlib import Path
from datetime import datetime
from dataclasses import dataclass, field
from typing import List, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading

from src.parser import BibParser
from src.fetcher import (
    ArxivFetcher, CrossRefFetcher, DBLPFetcher,
    SemanticScholarFetcher, OpenAlexFetcher, ScholarFetcher
)
from src.comparator import MetadataComparator, EntryReport
from src.utils import ProgressDisplay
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
    parser = argparse.ArgumentParser(
        description="BibGuard: Citation Fixer & Validator",
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    
    parser.add_argument("--bib", "-b", required=True, help="Path to .bib file")
    parser.add_argument("--output", "-o", help="Output report path (optional)")
    
    args = parser.parse_args()
    
    bib_path = Path(args.bib)
    if not bib_path.exists():
        print(f"Error: Bib file not found: {args.bib}")
        sys.exit(1)
    
    workflow = get_default_workflow()
    
    try:
        run_fix_and_verify(bib_path, workflow)
    except KeyboardInterrupt:
        print("\nCancelled")
        sys.exit(130)


def run_fix_and_verify(bib_path: Path, workflow):
    """Run validation, auto-fix issues, and verify."""
    progress = ProgressDisplay()
    bib_parser = BibParser()
    
    print(f"📚 BibGuard - Auto-Fix & Verify")
    print(f"   Target: {bib_path}\n")
    
    # --- Pass 1: Validate & Fix ---
    entries = bib_parser.parse_file(str(bib_path))
    if not entries:
        print("No entries found")
        return

    print(f"Found {len(entries)} entries. Running validation and auto-fix...\n")
    
    # Initialize components
    fetchers = {
        'arxiv': ArxivFetcher(),
        'crossref': CrossRefFetcher(),
        'scholar': ScholarFetcher(),
        'semantic': SemanticScholarFetcher(),
        'openalex': OpenAlexFetcher(),
        'dblp': DBLPFetcher(),
    }
    comparator = MetadataComparator()
    
    fixed_count = 0
    removed_count = 0
    updated_entries = []
    
    with progress.progress_context(len(entries), "Validating & Fixing") as prog:
        with ThreadPoolExecutor(max_workers=min(10, len(entries))) as executor:
            futures = {executor.submit(validate_entry, e, workflow, fetchers, comparator): e for e in entries}
            
            for future in as_completed(futures):
                entry = futures[future]
                try:
                    result = future.result()
                    
                    # Auto-fix logic
                    should_keep = True
                    
                    if result.confidence > 0.85 and result.fetched_data:
                         # High confidence -> Fix
                         if apply_fix(entry, result.fetched_data):
                             fixed_count += 1
                             prog.mark_warning() # Fixed
                         else:
                             prog.mark_success()
                    elif result.is_match:
                        # Good match (even if confidence not super high, though usually it aligns) -> Keep
                        prog.mark_success()
                    else:
                        # Low confidence AND Not a match -> REMOVE
                        # This covers:
                        # 1. Hallucinations (not found)
                        # 2. Wrong papers (low match matching something else)
                        should_keep = False
                        removed_count += 1
                        prog.mark_error()
                    
                    if should_keep:
                        updated_entries.append(entry)
                    prog.update(entry.key, "Processed", 1)
                except Exception:
                    prog.mark_error()
                    prog.update(entry.key, "Failed", 1)
                    updated_entries.append(entry)

    # Overwrite file if changes made
    if fixed_count > 0 or removed_count > 0:
        print(f"\n✏️  Updates:")
        if fixed_count > 0: print(f"   - Fixed {fixed_count} entries (metadata updated)")
        if removed_count > 0: print(f"   - Removed {removed_count} invalid/hallucinated entries")
        
        bib_parser.save_entries(str(bib_path), updated_entries)
        print("✓ File saved.")
    else:
        print("\n✓ No changes needed.")

    # --- Pass 2: Double Check ---
    print("\n🔄 Double checking (Re-validation)...")
    
    entries = bib_parser.parse_file(str(bib_path))
    reports = []
    
    with progress.progress_context(len(entries), "Verifying") as prog:
         with ThreadPoolExecutor(max_workers=min(10, len(entries))) as executor:
            futures = {executor.submit(validate_entry, e, workflow, fetchers, comparator): e for e in entries}
            
            for future in as_completed(futures):
                entry = futures[future]
                try:
                    result = future.result()
                    reports.append(EntryReport(entry=entry, comparison=result))
                    
                    if result.is_match:
                        prog.mark_success()
                    else:
                        prog.mark_error()
                    prog.update(entry.key, "Verified", 1)
                except Exception:
                    prog.mark_error()
                    prog.update(entry.key, "Failed", 1)
                
    # Summary
    total = len(entries)
    verified = sum(1 for r in reports if r.comparison and r.comparison.is_match)
    issues = sum(1 for r in reports if r.comparison and r.comparison.has_issues)
    not_found = sum(1 for r in reports if r.comparison and not r.comparison.is_match and not r.comparison.has_issues)
    
    print("\n" + "=" * 50)
    print("📊 Final Status")
    print("=" * 50)
    print(f"  Total:     {total}")
    print(f"  ✓ Verified: {verified}")
    print(f"  ⚠ Issues:   {issues}")
    print(f"  ✗ Not found:{not_found}")
    print("")


def apply_fix(entry, data) -> bool:
    """Update entry metadata from fetched data. Returns True if changes were made."""
    changed = False
    
    # Helper to clean string
    def clean(s): return str(s).strip() if s else ""
    
    # Title
    new_title = clean(data.title)
    if new_title and new_title.lower() != entry.title.lower():
        entry.title = new_title
        changed = True
        
    # Year
    new_year = clean(getattr(data, 'year', ''))
    if new_year and new_year != entry.year:
        entry.year = new_year
        changed = True
        
    # Author
    new_authors = getattr(data, 'authors', [])
    if isinstance(new_authors, list):
        new_author_str = " and ".join(str(a) for a in new_authors)
    else:
        new_author_str = clean(new_authors)
        
    # Simplify comparison by ignoring spaces/case
    def norm(s): return s.lower().replace(" ", "").replace(",", "")
    if new_author_str and norm(new_author_str) != norm(entry.author):
         entry.author = new_author_str
         changed = True
         
    # Optional fields (doi, journal, etc.) - only add if missing or clearly better?
    # For now, stick to core fields fixes to be safe, plus DOI/URL if available
    
    if hasattr(data, 'doi') and data.doi and not entry.doi:
        entry.doi = data.doi
        changed = True

    return changed


def validate_entry(entry, workflow, fetchers, comparator):
    """Validate a single entry against configured data sources."""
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
            if data: result = comparator.compare(entry, data, "crossref")
        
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
            if result.is_match:
                return result
    
    if results:
        return max(results, key=lambda r: r.confidence)
    
    return comparator.create_unable_result(entry, "Not found in any data source")


if __name__ == "__main__":
    main()
