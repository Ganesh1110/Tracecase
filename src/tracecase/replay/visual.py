"""Visual regression testing and pixel diff comparison using Pillow."""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, cast

from PIL import Image
from pydantic import BaseModel, Field


class IgnoreRegion(BaseModel):
    """Rectangular region masked out during SmartUI visual diff comparisons."""

    x: int = Field(ge=0)
    y: int = Field(ge=0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    label: str = ""

    def contains(self, px: int, py: int) -> bool:
        return self.x <= px < self.x + self.width and self.y <= py < self.y + self.height


class DOMDiffItem(BaseModel):
    """Single DOM-aware difference detected between baseline and candidate snapshots."""

    selector: str
    kind: Literal["added", "removed", "text_changed", "layout_shift", "style_changed"]
    baseline_value: Any = None
    candidate_value: Any = None


class DOMDiffResult(BaseModel):
    """Result of comparing two DOM element snapshots alongside pixel diffing."""

    added_count: int = 0
    removed_count: int = 0
    changed_count: int = 0
    items: list[DOMDiffItem] = Field(default_factory=list)


class VisualDiffResult(BaseModel):
    """Result of comparing two screenshots."""

    baseline_path: str
    candidate_path: str
    diff_path: str | None = None
    total_pixels: int = Field(ge=0)
    masked_pixels: int = Field(default=0, ge=0)
    compared_pixels: int = Field(default=0, ge=0)
    diff_pixels: int = Field(ge=0)
    diff_percentage: float = Field(ge=0.0, le=100.0)
    passed: bool
    ignore_regions: list[IgnoreRegion] = Field(default_factory=list)
    dom_diff: DOMDiffResult | None = None


def compare_dom_snapshots(
    baseline_dom: dict[str, dict[str, Any]],
    candidate_dom: dict[str, dict[str, Any]],
    *,
    layout_tolerance_px: float = 2.0,
) -> DOMDiffResult:
    """Compare two selector-keyed DOM snapshots for text, style, and layout shifts."""
    items: list[DOMDiffItem] = []
    added = removed = changed = 0

    all_selectors = sorted(set(baseline_dom.keys()) | set(candidate_dom.keys()))
    for sel in all_selectors:
        b = baseline_dom.get(sel)
        c = candidate_dom.get(sel)
        if b is None and c is not None:
            added += 1
            items.append(DOMDiffItem(selector=sel, kind="added", candidate_value=c))
            continue
        if b is not None and c is None:
            removed += 1
            items.append(DOMDiffItem(selector=sel, kind="removed", baseline_value=b))
            continue
        assert b is not None and c is not None
        if b.get("text") != c.get("text"):
            changed += 1
            items.append(
                DOMDiffItem(
                    selector=sel,
                    kind="text_changed",
                    baseline_value=b.get("text"),
                    candidate_value=c.get("text"),
                )
            )
        b_box = b.get("bbox")
        c_box = c.get("bbox")
        if isinstance(b_box, dict) and isinstance(c_box, dict):
            shifted = any(
                abs(float(b_box.get(k, 0.0)) - float(c_box.get(k, 0.0))) > layout_tolerance_px
                for k in ("x", "y", "width", "height")
            )
            if shifted:
                changed += 1
                items.append(
                    DOMDiffItem(
                        selector=sel,
                        kind="layout_shift",
                        baseline_value=b_box,
                        candidate_value=c_box,
                    )
                )
        if b.get("styles") != c.get("styles") and (b.get("styles") is not None or c.get("styles") is not None):
            changed += 1
            items.append(
                DOMDiffItem(
                    selector=sel,
                    kind="style_changed",
                    baseline_value=b.get("styles"),
                    candidate_value=c.get("styles"),
                )
            )

    return DOMDiffResult(
        added_count=added,
        removed_count=removed,
        changed_count=changed,
        items=items,
    )


def compare_images(
    baseline: Path | str,
    candidate: Path | str,
    diff_output: Path | str | None = None,
    threshold_percent: float = 0.1,
    color_tolerance: int = 16,
    ignore_regions: list[IgnoreRegion] | None = None,
    baseline_dom: dict[str, dict[str, Any]] | None = None,
    candidate_dom: dict[str, dict[str, Any]] | None = None,
) -> VisualDiffResult:
    """Compare two images pixel-by-pixel with optional SmartUI region masking and DOM-aware diffs."""
    base_file = Path(baseline)
    cand_file = Path(candidate)

    if not base_file.exists():
        raise FileNotFoundError(f"Baseline image not found: {base_file}")
    if not cand_file.exists():
        raise FileNotFoundError(f"Candidate image not found: {cand_file}")

    regions = ignore_regions or []

    with Image.open(base_file) as base_raw, Image.open(cand_file) as cand_raw:
        base_img = base_raw.convert("RGBA")
        cand_img = cand_raw.convert("RGBA")

    max_w = max(base_img.width, cand_img.width)
    max_h = max(base_img.height, cand_img.height)
    total_pixels = max_w * max_h

    if base_img.size != (max_w, max_h):
        padded_base = Image.new("RGBA", (max_w, max_h), (0, 0, 0, 0))
        padded_base.paste(base_img, (0, 0))
        base_img = padded_base

    if cand_img.size != (max_w, max_h):
        padded_cand = Image.new("RGBA", (max_w, max_h), (0, 0, 0, 0))
        padded_cand.paste(cand_img, (0, 0))
        cand_img = padded_cand

    base_pix = cast(Any, base_img.load())
    cand_pix = cast(Any, cand_img.load())

    diff_pixels = 0
    masked_pixels = 0
    diff_mask: list[tuple[int, int]] = []
    masked_coords: list[tuple[int, int]] = []

    for y in range(max_h):
        for x in range(max_w):
            if regions and any(reg.contains(x, y) for reg in regions):
                masked_pixels += 1
                if diff_output:
                    masked_coords.append((x, y))
                continue

            r1, g1, b1, a1 = base_pix[x, y]
            r2, g2, b2, a2 = cand_pix[x, y]

            if (
                abs(r1 - r2) > color_tolerance
                or abs(g1 - g2) > color_tolerance
                or abs(b1 - b2) > color_tolerance
                or abs(a1 - a2) > color_tolerance
            ):
                diff_pixels += 1
                if diff_output:
                    diff_mask.append((x, y))

    compared_pixels = max(0, total_pixels - masked_pixels)
    diff_percentage = (
        round((diff_pixels / compared_pixels) * 100.0, 4) if compared_pixels > 0 else 0.0
    )
    passed = diff_percentage <= threshold_percent

    saved_diff_path: str | None = None
    if diff_output and (diff_pixels > 0 or masked_pixels > 0):
        out_path = Path(diff_output)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        diff_img = cand_img.copy()
        diff_pix = cast(Any, diff_img.load())

        for y in range(max_h):
            for x in range(max_w):
                r, g, b, a = diff_pix[x, y]
                diff_pix[x, y] = (int(r * 0.4), int(g * 0.4), int(b * 0.4), a)

        for x, y in masked_coords:
            diff_pix[x, y] = (56, 189, 248, 220)  # Cyan tint for ignored/masked regions

        for x, y in diff_mask:
            diff_pix[x, y] = (255, 0, 128, 255)  # Magenta for real visual diffs

        diff_img.save(out_path, format="PNG")
        saved_diff_path = str(out_path)

    dom_diff = (
        compare_dom_snapshots(baseline_dom, candidate_dom)
        if baseline_dom is not None and candidate_dom is not None
        else None
    )

    return VisualDiffResult(
        baseline_path=str(base_file),
        candidate_path=str(cand_file),
        diff_path=saved_diff_path,
        total_pixels=total_pixels,
        masked_pixels=masked_pixels,
        compared_pixels=compared_pixels,
        diff_pixels=diff_pixels,
        diff_percentage=diff_percentage,
        passed=passed,
        ignore_regions=regions,
        dom_diff=dom_diff,
    )


BaselineStatus = Literal["pending", "approved", "rejected"]


class VisualBaselineRecord(BaseModel):
    """Persisted SmartUI visual baseline and approval record."""

    baseline_id: str = Field(default_factory=lambda: f"vbase_{uuid.uuid4().hex[:10]}")
    name: str
    testcase_id: str = "default"
    baseline_path: str
    candidate_path: str | None = None
    diff_path: str | None = None
    status: BaselineStatus = "pending"
    threshold_percent: float = 0.1
    diff_percentage: float = 0.0
    ignore_regions: list[IgnoreRegion] = Field(default_factory=list)
    reviewer_note: str = ""
    created_at: str = Field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now().isoformat())


class VisualBaselineStore:
    """Local JSON store for SmartUI visual baselines and approval workflows."""

    def __init__(self, base_dir: Path | str | None = None) -> None:
        self.base_dir = Path(base_dir) if base_dir else Path.home() / ".tracecase" / "visual_baselines"

    def _path(self, baseline_id: str) -> Path:
        safe = "".join(c for c in baseline_id if c.isalnum() or c in ("_", "-"))
        return self.base_dir / f"{safe}.json"

    def save(self, record: VisualBaselineRecord) -> VisualBaselineRecord:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        record.updated_at = datetime.now().isoformat()
        self._path(record.baseline_id).write_text(
            json.dumps(record.model_dump(mode="json"), indent=2),
            encoding="utf-8",
        )
        return record

    def get(self, baseline_id: str) -> VisualBaselineRecord | None:
        p = self._path(baseline_id)
        if not p.exists():
            return None
        return VisualBaselineRecord.model_validate_json(p.read_text(encoding="utf-8"))

    def list_baselines(self, testcase_id: str | None = None) -> list[VisualBaselineRecord]:
        if not self.base_dir.exists():
            return []
        items: list[VisualBaselineRecord] = []
        for p in sorted(self.base_dir.glob("*.json"), reverse=True):
            try:
                rec = VisualBaselineRecord.model_validate_json(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if testcase_id is None or rec.testcase_id == testcase_id:
                items.append(rec)
        return items

    def approve(self, baseline_id: str, note: str = "") -> VisualBaselineRecord:
        rec = self.get(baseline_id)
        if rec is None:
            raise FileNotFoundError(f"Visual baseline '{baseline_id}' not found.")
        rec.status = "approved"
        if rec.candidate_path:
            rec.baseline_path = rec.candidate_path
        rec.reviewer_note = note
        return self.save(rec)

    def reject(self, baseline_id: str, note: str = "") -> VisualBaselineRecord:
        rec = self.get(baseline_id)
        if rec is None:
            raise FileNotFoundError(f"Visual baseline '{baseline_id}' not found.")
        rec.status = "rejected"
        rec.reviewer_note = note
        return self.save(rec)
