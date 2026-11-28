#!/usr/bin/env python3
"""Pairwise judge prompt construction, verdict parsing, and Elo fitting CLI for GDPval."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.chat_client import judge_chat  # noqa: E402
from work.gdpval_elo.fit import fit_pool  # noqa: E402

PROTOCOL = "gdpval-aa-v2.1-pairwise"
VERDICT_RE = re.compile(r"BOXED\[\s*(A|B|TIE)\s*\]", re.IGNORECASE)

SYSTEM = "You are an expert evaluator of professional work. You compare two anonymous submissions for the same task."

JUDGE_PROMPT = (
    "Given a task description and reference files, select which of two submission file(s) better "
    "completed the task. Explain your reasoning then answer BOXED[A], BOXED[B], or BOXED[TIE].\n"
)

EVIDENCE_NOTE = (
    "How the files are shown: each file is given as its extracted text and, for documents, "
    "spreadsheets, presentations, PDFs and images, as rendered page images (one image "
    "per spreadsheet sheet). Each file list says how a file was read and what was omitted; the same "
    "limits apply to both submissions. A submission shown as \"(no files submitted)\" submitted "
    "nothing.\n"
)

EVIDENCE_NOTE_TEXT = (
    "How the files are shown: each file is given as its extracted text only; rendered pages, "
    "images, charts, video frames, layout and visual formatting are not shown. Image, audio and "
    "video files are listed with their properties only. Each file list says how a file was read "
    "and what was omitted; the same limits apply to both submissions. A submission shown as "
    "\"(no files submitted)\" submitted nothing.\n"
)

FINAL_VERDICT_REMINDER = (
    "End your response with exactly one verdict token on its own final line: "
    "BOXED[A], BOXED[B], or BOXED[TIE]. A response without one is invalid.\n"
)

DEFAULT_ANCHORS = {
    "qwen3.6-35b-a3b": 898.86,
    "qwen3.8-27b-medium": 1390.87,
}


def parse_boxed_verdict(text: str | None) -> str | None:
    """Return ``'A'``, ``'B'``, or ``'TIE'`` when all ``BOXED[...]`` tokens in ``text`` agree; else ``None``."""
    hits = {m.upper() for m in VERDICT_RE.findall(text or "")}
    return hits.pop() if len(hits) == 1 else None


def pair_orientation(all_task_ids: list[str], sys_x: str, sys_y: str) -> dict[str, tuple[str, str]]:
    """Deterministically assign ``(A, B)`` per task so ``sys_x`` is A on exactly half of ``all_task_ids``."""
    first, second = sorted((sys_x, sys_y))
    ranked = sorted(
        all_task_ids,
        key=lambda tid: hashlib.sha256(f"{first}\0{second}\0{tid}".encode("utf-8")).hexdigest(),
    )
    half = len(ranked) // 2
    a_first = set(ranked[:half])
    return {tid: ((first, second) if tid in a_first else (second, first)) for tid in all_task_ids}


def extract_text_preview(path: Path, max_chars: int = 40000) -> str:
    """Lightweight text extraction for deliverable/reference files when pre-rendered evidence is absent."""
    suffix = path.suffix.lower()
    try:
        if suffix in {".txt", ".md", ".csv", ".tsv", ".json", ".py", ".html", ".xml", ".yaml", ".yml", ".tex"}:
            txt = path.read_text(encoding="utf-8", errors="replace")
        elif suffix == ".pdf":
            import fitz  # PyMuPDF

            with fitz.open(path) as doc:
                txt = "\n\n".join(f"--- Page {i + 1} ---\n{page.get_text()}" for i, page in enumerate(doc[:50]))
        elif suffix == ".docx":
            import docx

            d = docx.Document(str(path))
            parts = [p.text for p in d.paragraphs if p.text.strip()]
            for tbl in d.tables:
                for row in tbl.rows:
                    parts.append("\t".join(c.text.strip() for c in row.cells))
            txt = "\n".join(parts)
        elif suffix == ".pptx":
            from pptx import Presentation

            prs = Presentation(str(path))
            slides = []
            for idx, slide in enumerate(prs.slides, 1):
                texts = [sh.text.strip() for sh in slide.shapes if getattr(sh, "has_text_frame", False) and sh.text.strip()]
                slides.append(f"--- Slide {idx} ---\n" + "\n".join(texts))
            txt = "\n\n".join(slides)
        elif suffix in {".xlsx", ".xlsm"}:
            import openpyxl

            wb = openpyxl.load_workbook(str(path), data_only=False, read_only=True)
            sheets = []
            for name in wb.sheetnames[:20]:
                ws = wb[name]
                rows_out = []
                for row in ws.iter_rows(max_row=200, max_col=40, values_only=True):
                    if any(v is not None for v in row):
                        rows_out.append("\t".join("" if v is None else str(v) for v in row))
                sheets.append(f"--- Sheet: {name} ---\n" + "\n".join(rows_out))
            txt = "\n\n".join(sheets)
        else:
            txt = f"[{suffix or 'binary'} file, {path.stat().st_size} bytes]"
    except Exception as exc:  # noqa: BLE001
        txt = f"[could not extract text from {path.name}: {type(exc).__name__}: {exc}]"
    if len(txt) > max_chars:
        head = int(max_chars * 0.85)
        tail = max_chars - head
        txt = f"{txt[:head]}\n[... {len(txt) - max_chars} chars omitted ...]\n{txt[-tail:]}"
    return txt


def build_section_blocks(title: str, files: list[Path], vision: bool = True, max_images: int = 40) -> list[dict[str, Any]]:
    if not files:
        return [{"type": "text", "text": f"## {title}\n(no files submitted)\n"}]
    blocks: list[dict[str, Any]] = [{"type": "text", "text": f"## {title}\n"}]
    img_used = 0
    for f in sorted(files, key=lambda p: p.name):
        preview = extract_text_preview(f)
        blocks.append({"type": "text", "text": f"### File: {f.name} ({f.stat().st_size} bytes)\n{preview}\n"})
        if vision and img_used < max_images and f.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
            if f.stat().st_size <= 15 * 1024 * 1024:
                mime = "image/png" if f.suffix.lower() == ".png" else "image/jpeg"
                b64 = base64.b64encode(f.read_bytes()).decode("ascii")
                blocks.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
                img_used += 1
    return blocks


def build_pairwise_messages(
    task_prompt: str,
    ref_files: list[Path],
    sub_a_files: list[Path],
    sub_b_files: list[Path],
    vision: bool = True,
) -> list[dict[str, Any]]:
    note = EVIDENCE_NOTE if vision else EVIDENCE_NOTE_TEXT
    content: list[dict[str, Any]] = [
        {"type": "text", "text": JUDGE_PROMPT + "\n" + note + f"\n## Task Description\n{task_prompt}\n"},
        *build_section_blocks("Reference Files", ref_files, vision=vision),
        *build_section_blocks("Submission A", sub_a_files, vision=vision),
        *build_section_blocks("Submission B", sub_b_files, vision=vision),
        {"type": "text", "text": "\n" + FINAL_VERDICT_REMINDER},
    ]
    if not vision:
        merged = "\n".join(part["text"] for part in content if part["type"] == "text")
        return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": merged}]
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": content}]


def cmd_fit(args: argparse.Namespace) -> int:
    records = [json.loads(ln) for ln in Path(args.verdicts).read_text(encoding="utf-8").splitlines() if ln.strip()]
    pool_cfg = yaml.safe_load(Path(args.pool).read_text(encoding="utf-8")) if args.pool else {}
    official = {str(k): float(v) for k, v in (pool_cfg.get("anchors") or DEFAULT_ANCHORS).items()}
    official_sd = {str(k): float(v) for k, v in (pool_cfg.get("anchor_sds") or {}).items()}
    entities = sorted({r["a"] for r in records} | {r["b"] for r in records})
    result = fit_pool(
        records=records,
        entities=entities,
        official=official,
        official_sd=official_sd,
        bootstrap=args.bootstrap,
        seed=args.seed,
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_judge_pair(args: argparse.Namespace) -> int:
    prompt_text = Path(args.prompt_file).read_text(encoding="utf-8")
    refs = sorted(p for p in Path(args.ref_dir).rglob("*") if p.is_file()) if args.ref_dir and Path(args.ref_dir).is_dir() else []
    sub_a = sorted(p for p in Path(args.sub_a).rglob("*") if p.is_file()) if Path(args.sub_a).is_dir() else []
    sub_b = sorted(p for p in Path(args.sub_b).rglob("*") if p.is_file()) if Path(args.sub_b).is_dir() else []
    if not sub_a and not sub_b:
        print(json.dumps({"verdict": "TIE", "score_a": 0.5, "auto_empty": True}))
        return 0
    if not sub_a:
        print(json.dumps({"verdict": "B", "score_a": 0.0, "auto_empty": True}))
        return 0
    if not sub_b:
        print(json.dumps({"verdict": "A", "score_a": 1.0, "auto_empty": True}))
        return 0
    msgs = build_pairwise_messages(prompt_text, refs, sub_a, sub_b, vision=not args.text_only)
    api_key = os.environ.get(args.judge_api_key_env) or os.environ.get("OPENAI_API_KEY") or ""
    reply = judge_chat(
        {
            "api_base": args.judge_api_base,
            "api_key": api_key,
            "model": args.judge_model,
            "temperature": 0.0,
            "max_tokens": 8192,
            "timeout_s": 600,
            "attempts": 3,
        },
        msgs,
    )
    verdict = parse_boxed_verdict(reply["text"])
    if verdict is None:
        raise RuntimeError(f"judge returned no unambiguous BOXED[A|B|TIE] token: {reply['text'][-300:]!r}")
    score_a = 1.0 if verdict == "A" else (0.0 if verdict == "B" else 0.5)
    print(json.dumps({"verdict": verdict, "score_a": score_a, "model": reply["model"]}, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="GDPval-AA v2.1 pairwise judge & Bradley-Terry Elo calibration CLI.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_fit = sub.add_parser("fit", help="Fit Bradley-Terry two-anchor Elo ratings from pairwise verdicts JSONL")
    p_fit.add_argument("--verdicts", required=True, help="JSONL file with {task, a, b, score_a} records")
    p_fit.add_argument("--pool", default=None, help="Optional YAML defining anchors and anchor_sds")
    p_fit.add_argument("--bootstrap", type=int, default=1000)
    p_fit.add_argument("--seed", type=int, default=20261120)
    p_fit.add_argument("--out", default=None, help="Optional output JSON path")
    p_fit.set_defaults(func=cmd_fit)

    p_judge = sub.add_parser("judge-pair", help="Judge one anonymous (A, B) deliverable pair")
    p_judge.add_argument("--prompt-file", required=True)
    p_judge.add_argument("--ref-dir", default=None)
    p_judge.add_argument("--sub-a", required=True)
    p_judge.add_argument("--sub-b", required=True)
    p_judge.add_argument("--judge-api-base", default=os.environ.get("JUDGE_API_BASE") or os.environ.get("OPENAI_BASE_URL"))
    p_judge.add_argument("--judge-api-key-env", default="JUDGE_API_KEY")
    p_judge.add_argument("--judge-model", default="gpt-6.1-sol")
    p_judge.add_argument("--text-only", action="store_true")
    p_judge.set_defaults(func=cmd_judge_pair)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
