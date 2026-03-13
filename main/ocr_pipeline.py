"""
OCR pipeline for image-based result PDFs.

Flow:
  PDF -> per-page images (PyMuPDF) -> text lines (EasyOCR)
  -> structured text -> result parser -> DB update (result + rank fields)
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
from django.db import transaction

from .models import Event, Result
from .parsers import result as result_parser
from .parsers.clean_result_update_pipeline import (
    _drop_single_token_ocr_duplicates,
    _is_likely_consumed_duplicate,
    _looks_like_club_text,
    _looks_like_fragment_name,
    _normalize_result_swimmer_name,
    build_startlist_index,
    build_startlist_rows_by_list,
    find_matching_row_index,
    normalize_match_text,
)

# ──────────────────────────────────────────────────────────────
# Lazy EasyOCR reader (initialisation loads the neural network)
# ──────────────────────────────────────────────────────────────
_ocr_reader = None


def _get_reader():
    global _ocr_reader
    if _ocr_reader is None:
        import easyocr
        import torch
        gpu = torch.cuda.is_available()
        _ocr_reader = easyocr.Reader(["tr", "en"], gpu=gpu)
    return _ocr_reader


# ──────────────────────────────────────────────────────────────
# Post-process raw parser records using pipeline filters
# ──────────────────────────────────────────────────────────────

def _build_result_records(parsed: dict[str, Any]) -> list[dict[str, Any]]:
    """Apply pipeline-level name normalisation, club filtering and deduplication
    to the raw output of ``parsers.result.parse()``.
    """
    raw = [*parsed.get("records", []), *parsed.get("special_records", [])]
    processed: list[dict[str, Any]] = []
    for rec in raw:
        swimmer_name = _normalize_result_swimmer_name(
            str(rec.get("swimmer_name") or "").strip()
        )
        result_value = str(rec.get("time") or "").strip()
        if not swimmer_name or not result_value:
            continue
        club_value = str(rec.get("club") or "").strip()
        if _looks_like_club_text(swimmer_name) or _looks_like_fragment_name(swimmer_name, club_value):
            continue
        try:
            rank_int = int(str(rec.get("rank") or "0").strip())
        except ValueError:
            rank_int = 0
        if rank_int > 120:  # points can leak into rank in noisy OCR
            rank_int = 0
        processed.append({
            "swimmer_name": swimmer_name,
            "club": club_value,
            "result": result_value,
            "rank": rank_int,
            "_list_no": "1",
            "_name_norm": normalize_match_text(swimmer_name),
            "_club_norm": normalize_match_text(club_value),
        })
    return _drop_single_token_ocr_duplicates(processed)


def _ocr_page_image(img_array: np.ndarray) -> list[str]:
    """Run EasyOCR on a single-page numpy image, return lines top-to-bottom."""
    reader = _get_reader()
    detections = reader.readtext(img_array, paragraph=False)
    # Sort by top-left corner: primary = y, secondary = x
    detections.sort(key=lambda d: (d[0][0][1], d[0][0][0]))
    return [text.strip() for (_, text, _) in detections if text.strip()]


# ──────────────────────────────────────────────────────────────
# PDF → text
# ──────────────────────────────────────────────────────────────

def extract_text_from_pdf(pdf_path: str | Path) -> str:
    """Convert every page of an image-based PDF to text via EasyOCR.

    Returns a single string with ``--- Page N ---`` page markers, matching
    the page-marker format expected by ``parsers.result.parse()``.
    """
    import fitz  # PyMuPDF

    doc = fitz.open(str(pdf_path))
    parts: list[str] = []

    for page_no, page in enumerate(doc, start=1):
        # Render at 3× resolution – matches RESULT_OCR_SCALE in the pipeline
        pix = page.get_pixmap(matrix=fitz.Matrix(3.0, 3.0))
        img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
            pix.height, pix.width, pix.n
        )
        # Drop alpha channel if present
        if pix.n == 4:
            img = img[:, :, :3]

        lines = _ocr_page_image(img)
        parts.append(f"--- Page {page_no} ---")
        parts.extend(lines)

    return "\n".join(parts)


# ──────────────────────────────────────────────────────────────
# DB update
# ──────────────────────────────────────────────────────────────

def _find_event(parsed: dict[str, Any], event_id: int | None) -> Event | None:
    """Resolve the Event model instance from parser output or explicit id."""
    if event_id is not None:
        return Event.objects.filter(id=event_id).first()

    meta = parsed.get("metadata") or {}
    title = (meta.get("title") or "").strip()
    date = (meta.get("date") or "").strip()
    location = (meta.get("location") or "").strip()

    if title and date and location:
        event = Event.objects.filter(title=title, date=date, location=location).first()
        if event:
            return event

    # Fallback: if exactly one event exists with that date, use it
    if date:
        qs = Event.objects.filter(date=date)
        if qs.count() == 1:
            return qs.first()

    return None


# ──────────────────────────────────────────────────────────────
# Public entry point
# ──────────────────────────────────────────────────────────────

def process_result_pdf(
    pdf_path: str | Path,
    event_id: int | None = None,
) -> dict[str, Any]:
    """Full pipeline: OCR → parse → match → update Result rows.

    Returns a summary dict with keys:
      pages_processed, records_parsed, records_updated,
      records_not_found, event_found, errors
    """
    summary: dict[str, Any] = {
        "pages_processed": 0,
        "records_parsed": 0,
        "records_updated": 0,
        "records_not_found": 0,
        "unmatched_results": [],
        "event_found": False,
        "event_title": "",
        "errors": [],
    }

    # Step 1 – OCR
    try:
        ocr_text = extract_text_from_pdf(pdf_path)
    except Exception as exc:
        summary["errors"].append(f"OCR hatasi: {exc}")
        return summary

    # Step 2 – Parse
    try:
        parsed = result_parser.parse(ocr_text)
    except Exception as exc:
        summary["errors"].append(f"Parser hatasi: {exc}")
        return summary

    page_marker_count = sum(
        1 for line in ocr_text.splitlines() if line.startswith("--- Page ")
    )
    summary["pages_processed"] = page_marker_count

    # Step 2b – post-process with pipeline filters
    result_records = _build_result_records(parsed)
    summary["records_parsed"] = len(result_records)

    if not result_records:
        summary["errors"].append(
            "Parser bu PDF'de hicbir sonuc satiri bulamadi. "
            "OCR kalitesi dusuk veya yanlis PDF yuklenmis olabilir."
        )
        return summary

    # Step 3 – Resolve Event
    event_obj = _find_event(parsed, event_id)
    if event_obj is None:
        meta = parsed.get("metadata") or {}
        summary["errors"].append(
            f"PDF veritabanindaki bir Etkinlikle eslestirilemiyor. "
            f"(baslik={meta.get('title')!r}, tarih={meta.get('date')!r}, "
            f"konum={meta.get('location')!r}). "
            f"Yukaridan etkinligi el ile secin."
        )
        return summary

    summary["event_found"] = True
    summary["event_title"] = str(event_obj)

    # Step 4 – Build in-memory startlist rows from DB Result objects
    # The pipeline matching functions expect dicts with _name_norm, _club_norm,
    # and _list_no. We scope everything to a single synthetic list "1".
    db_results = list(
        Result.objects.filter(event=event_obj).values("id", "swimmer_name", "club")
    )
    startlist_rows: list[dict[str, Any]] = [
        {
            "_db_id": row["id"],
            "swimmer_name": row["swimmer_name"],
            "club": row["club"] or "",
            "_list_no": "1",
            "_name_norm": normalize_match_text(row["swimmer_name"]),
            "_club_norm": normalize_match_text(row["club"] or ""),
        }
        for row in db_results
    ]

    list_index = build_startlist_index(startlist_rows)
    list_row_indexes = build_startlist_rows_by_list(startlist_rows).get("1", [])
    used_rows: set[int] = set()
    to_update: list[tuple[int, str, int]] = []  # (db_id, result, rank)
    not_found = 0
    unmatched_results: list[dict[str, Any]] = []

    # Step 5 – Match parsed records to DB rows with pipeline fuzzy matching
    for record in result_records:
        row_idx = find_matching_row_index(
            record,
            list_index.get("1", {}),
            used_rows,
            list_row_indexes=list_row_indexes,
            startlist_rows=startlist_rows,
        )
        if row_idx is None:
            if _is_likely_consumed_duplicate(record, list_row_indexes, startlist_rows, used_rows):
                continue
            not_found += 1
            unmatched_results.append(
                {
                    "swimmer_name": str(record.get("swimmer_name") or "").strip(),
                    "club": str(record.get("club") or "").strip(),
                    "result": str(record.get("result") or "").strip(),
                    "rank": int(record.get("rank") or 0),
                }
            )
            continue
        used_rows.add(row_idx)
        to_update.append((
            startlist_rows[row_idx]["_db_id"],
            record["result"],
            record["rank"],
        ))

    # Step 6 – Persist updates
    with transaction.atomic():
        for db_id, result_value, rank_value in to_update:
            fields: dict[str, Any] = {}
            if result_value:
                fields["result"] = result_value
            if rank_value:
                fields["rank"] = rank_value
            if fields:
                Result.objects.filter(id=db_id).update(**fields)

    summary["records_updated"] = len(to_update)
    summary["records_not_found"] = not_found
    summary["unmatched_results"] = unmatched_results
    return summary
