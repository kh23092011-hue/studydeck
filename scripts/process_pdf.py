#!/usr/bin/env python3
"""Tải PDF công khai từ Google Drive, tách văn bản bằng PyMuPDF và sinh câu hỏi MCQ + Đúng/Sai."""

from __future__ import annotations

import datetime as dt
import html
import json
import os
import random
import re
import sys
import tempfile
import unicodedata
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import fitz  # PyMuPDF
import requests

MAX_SIZE_BYTES = 25 * 1024 * 1024  # 25 MB
MAX_PAGES = 80
DRIVE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{10,120}$")
JOB_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{8,64}$")
ALLOWED_CONFIRM_KEYS = {"id", "export", "confirm", "uuid", "at", "authuser"}

STOP_WORDS: Set[str] = {
    "la", "cua", "va", "voi", "cho", "cac", "nhung", "mot", "duoc", "trong",
    "khi", "tu", "den", "theo", "nay", "kia", "that", "thi", "ma", "nhu",
    "hoac", "hay", "con", "da", "se", "dang", "co", "khong", "tren", "duoi",
    "ve", "bang", "vi", "nen", "do", "tai", "giua", "moi", "nhieu", "it",
}

NEG_PAIRS: List[Tuple[str, str]] = [
    (" không phải là ", " là "),
    (" là ", " không phải là "),
    (" không thể ", " có thể "),
    (" có thể ", " không thể "),
    (" không giúp ", " giúp "),
    (" giúp ", " không giúp "),
    (" không cần ", " cần "),
    (" cần ", " không cần "),
    (" không thuộc ", " thuộc "),
    (" thuộc ", " không thuộc "),
    (" nhỏ hơn ", " lớn hơn "),
    (" lớn hơn ", " nhỏ hơn "),
    (" giảm ", " tăng "),
    (" tăng ", " giảm "),
    (" ít hơn ", " nhiều hơn "),
    (" nhiều hơn ", " ít hơn "),
]


class DriveConfirmFormParser(HTMLParser):
    """Phân tích form xác nhận tải file lớn của Google Drive."""

    def __init__(self) -> None:
        super().__init__()
        self.in_form = False
        self.action = ""
        self.fields: Dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        d = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "form" and d.get("id") == "download-form":
            self.in_form = True
            self.action = html.unescape(d.get("action", ""))
        elif self.in_form and t == "input":
            name = d.get("name", "")
            if name in ALLOWED_CONFIRM_KEYS:
                self.fields[name] = html.unescape(d.get("value", ""))

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "form" and self.in_form:
            self.in_form = False


def extract_confirm_url(html_text: str, file_id: str) -> Optional[str]:
    parser = DriveConfirmFormParser()
    parser.feed(html_text)
    if parser.action:
        u = urlparse(parser.action)
        if u.scheme == "https" and u.hostname == "drive.usercontent.google.com":
            qs = parse_qs(u.query, keep_blank_values=True)
            for k, v in parser.fields.items():
                qs[k] = [v]
            return urlunparse((u.scheme, u.netloc, u.path, "", urlencode(qs, doseq=True), ""))
    m = re.search(r"confirm=([0-9A-Za-z_-]+)", html_text)
    if m:
        return f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm={m.group(1)}"
    return None


def download_drive_pdf(file_id: str, dest_path: Path) -> None:
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) StudyDeckPDF/1.0",
        "Accept": "application/pdf,text/html;q=0.9,*/*;q=0.8",
    })
    url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"

    resp = session.get(url, stream=True, timeout=30, allow_redirects=True)
    if "accounts.google.com" in resp.url:
        resp.close()
        raise RuntimeError("File chưa bật 'Bất kỳ ai có đường liên kết' nên bị chuyển tới trang đăng nhập.")
    if resp.status_code == 404:
        resp.close()
        raise RuntimeError("Không tìm thấy file PDF trên Google Drive.")
    if resp.status_code == 403:
        resp.close()
        raise RuntimeError("Không có quyền truy cập file PDF này.")
    if resp.status_code == 429:
        resp.close()
        raise RuntimeError("Google Drive đang giới hạn lượt tải tạm thời.")
    if not resp.ok:
        code = resp.status_code
        resp.close()
        raise RuntimeError(f"Google Drive trả về mã lỗi {code}.")

    ct = (resp.headers.get("content-type") or "").lower()
    if "text/html" in ct:
        page_html = resp.text
        resp.close()
        confirm_url = extract_confirm_url(page_html, file_id)
        if not confirm_url:
            raise RuntimeError("Drive trả về trang HTML thay vì PDF (kiểm tra quyền công khai, hạn mức tải hoặc link Google Docs).")
        resp = session.get(confirm_url, stream=True, timeout=30, allow_redirects=True)
        if not resp.ok or "text/html" in (resp.headers.get("content-type") or "").lower():
            resp.close()
            raise RuntimeError("Tải PDF sau bước xác nhận thất bại hoặc vượt hạn mức tải ngày.")

    cl = resp.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > MAX_SIZE_BYTES:
        resp.close()
        raise RuntimeError("File PDF vượt giới hạn 25 MB.")

    total = 0
    head = b""
    try:
        with dest_path.open("wb") as f:
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                if len(head) < 1024:
                    head += chunk[: 1024 - len(head)]
                total += len(chunk)
                if total > MAX_SIZE_BYTES:
                    raise RuntimeError("File PDF vượt giới hạn 25 MB.")
                f.write(chunk)
    finally:
        resp.close()

    if total == 0:
        raise RuntimeError("File tải về trống.")
    if b"%PDF-" not in head:
        raise RuntimeError("Nội dung tải về không phải file PDF hợp lệ.")


def normalize_vi(raw: str) -> str:
    s = unicodedata.normalize("NFC", raw or "")
    s = re.sub(r"[\u200B-\u200D\uFEFF\u00AD]", "", s)
    s = s.replace("\u00A0", " ")
    s = re.sub(r"[ \t]+", " ", s).strip()
    return s


def remove_accents(s: str) -> str:
    out = unicodedata.normalize("NFD", (s or "").lower())
    out = "".join(ch for ch in out if unicodedata.category(ch) != "Mn")
    return out.replace("đ", "d")


def token_set(s: str) -> Set[str]:
    clean = re.sub(r"[^a-z0-9\s]", " ", remove_accents(s))
    return {w for w in clean.split() if len(w) >= 2 and w not in STOP_WORDS}


def jaccard(a: str, b: str) -> float:
    sa, sb = token_set(a), token_set(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def is_noise_line(line: str) -> bool:
    if not line or len(line) < 18:
        return True
    if re.match(r"^(trang|page)\s*\d+(\s*/\s*\d+)?$", line, re.I):
        return True
    if re.match(r"^\d+\s*/\s*\d+$", line):
        return True
    if re.match(r"^[0-9\s.,:;()\-–—/*+#]+$", line):
        return True
    if re.search(r"(https?://|www\.|\.(com|vn|org|edu|net)\b)", line, re.I):
        return True
    if re.search(r"(\.{4,}|…{2,})", line):
        return True
    if re.match(r"^(mục lục|lời nói đầu|tài liệu tham khảo|hết|copyright|biên soạn)", line, re.I):
        return True
    return False


def detect_heading(line: str) -> str:
    if not line or len(line) < 4 or len(line) > 92:
        return ""
    if re.match(r"^(trang|page)\s*\d+", line, re.I) or line.endswith((",", ";")):
        return ""
    if re.match(r"^(bài|chương|phần|mục|chủ đề|lesson|unit|chapter)\s+([ivxlcdm]+|\d+(?:\.\d+)*)(?:[\s:.\-–]+.*)?$", line, re.I):
        return re.sub(r"[.:]+$", "", line).strip()
    if re.match(r"^\d+(?:\.\d+)?[.)]\s+[A-ZÀ-Ỹ]", line) and len(line) <= 72 and not line.endswith((".", "!", "?")):
        return line.strip()
    letters = re.sub(r"[^A-Za-zÀ-ỹ]", "", line)
    if 6 <= len(letters) <= 58 and letters == letters.upper() and not line.endswith((".", "!", "?")):
        return line.strip()
    return ""


def trim_boundary(text: str, max_len: int) -> Tuple[str, bool]:
    s = normalize_vi(text)
    if len(s) <= max_len:
        return s, False
    cut = s[:max_len]
    min_idx = int(max_len * 0.55)
    best = -1
    for sep in (". ", "; ", ", ", " "):
        idx = cut.rfind(sep)
        if idx >= min_idx:
            best = idx
            break
    if best > 0:
        cut = cut[:best]
    cut = re.sub(r"[\s,;:\-–]+$", "", cut)
    return cut + "…", True


def short_title(raw: str, prefix: str) -> str:
    t, _ = trim_boundary(raw, 42)
    return f"{prefix}: {t}" if prefix else t


def negate_vi(sentence: str) -> str:
    padded = f" {sentence.strip()} "
    low = padded.lower()
    for src, dst in NEG_PAIRS:
        idx = low.find(src)
        if idx != -1:
            return (padded[:idx] + dst + padded[idx + len(src):]).strip()
    return ""


def extract_pdf_text(pdf_path: Path) -> Tuple[str, int, int, str]:
    doc = fitz.open(str(pdf_path))
    try:
        total_pages = len(doc)
        pages_to_read = min(total_pages, MAX_PAGES)
        chunks: List[str] = []
        for i in range(pages_to_read):
            chunks.append(doc[i].get_text("text"))
        raw = unicodedata.normalize("NFC", "\n".join(chunks))
    finally:
        doc.close()

    non_ws = [c for c in raw if not c.isspace()]
    if len(non_ws) < 40:
        raise RuntimeError("PDF có rất ít văn bản (khả năng là bản quét ảnh/scan không có lớp chữ OCR).")

    bad = sum(1 for c in non_ws if c == "\ufffd")
    warnings: List[str] = []
    if total_pages > pages_to_read:
        warnings.append(f"Đã xử lý {pages_to_read}/{total_pages} trang đầu.")
    if bad / len(non_ws) > 0.03:
        warnings.append(f"Phát hiện {round(bad / len(non_ws) * 100)}% ký tự lỗi font (bảng mã cũ non-Unicode).")

    return raw, total_pages, pages_to_read, " ".join(warnings)


def extract_facts(raw_text: str) -> Tuple[List[dict], List[dict], int, int, int]:
    current_lesson = "Nội dung chính"
    facts: List[dict] = []
    lesson_counts: Dict[str, int] = {}
    filtered = trimmed = dedup = 0

    skip_subject = re.compile(r"^(lưu ý|ví dụ|chú ý|ghi chú|hình|bảng|câu|nguồn|mục lục|bài tập)", re.I)
    def_re = re.compile(r"^([^:;=\n]{3,65}?)\s+(là|được định nghĩa là|có nghĩa là|được gọi là|chỉ|biểu thị)\s+(.{10,})$", re.I)
    colon_re = re.compile(r"^([^:\n]{3,52}):\s+(.{12,})$")
    fact_hint_re = re.compile(r"\d|gồm|giúp|tạo ra|tăng|giảm|sử dụng|được dùng|diễn ra|phụ thuộc|thuộc|gây ra|là", re.I)

    for raw_line in raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = re.sub(r"^[•▪◦●◆▸\-–—*]\s*", "", normalize_vi(raw_line))
        if not line:
            continue
        heading = detect_heading(line)
        if heading:
            current_lesson, _ = trim_boundary(heading, 50)
            continue

        parts = re.split(r'(?<=[.!?])\s+(?=[A-ZÀ-Ỹ0-9"“])', line)
        for p in parts:
            sent = normalize_vi(p)
            if is_noise_line(sent):
                filtered += 1
                continue

            subject = definition = verb = ""
            full = sent
            is_def = False

            m_def = def_re.match(sent)
            m_col = None if m_def else colon_re.match(sent)

            if m_def and not skip_subject.match(m_def.group(1).strip()):
                subject = normalize_vi(m_def.group(1))
                verb = m_def.group(2)
                definition = normalize_vi(m_def.group(3)).rstrip(".")
                full = f"{subject} {verb} {definition}"
                is_def = True
            elif m_col and not skip_subject.match(m_col.group(1).strip()) and re.search(r"[A-Za-zÀ-ỹ]", m_col.group(1)):
                subject = normalize_vi(m_col.group(1))
                verb = "là"
                definition = normalize_vi(m_col.group(2)).rstrip(".")
                full = f"{subject}: {definition}"
                is_def = True
            elif fact_hint_re.search(sent):
                full_clean, was_t = trim_boundary(sent.rstrip("."), 180)
                if was_t:
                    trimmed += 1
                full = full_clean
                words = full.split()
                subject = " ".join(words[: min(4, len(words))])
                definition = full
            else:
                filtered += 1
                continue

            if len(subject) < 3 or len(definition) < 10:
                filtered += 1
                continue

            if any(jaccard(full, f["full"]) >= 0.78 for f in facts):
                dedup += 1
                continue

            t_def, tr1 = trim_boundary(definition, 140)
            t_full, tr2 = trim_boundary(full, 185)
            t_subj, _ = trim_boundary(subject, 58)
            if tr1 or tr2:
                trimmed += 1

            facts.append({
                "lesson": current_lesson,
                "subject": t_subj,
                "def": t_def,
                "verb": verb,
                "full": t_full,
                "isDef": is_def,
            })
            lesson_counts[current_lesson] = lesson_counts.get(current_lesson, 0) + 1

    lessons = [{"name": k, "factCount": v} for k, v in lesson_counts.items()]
    return facts, lessons, filtered, trimmed, dedup


def build_questions(facts: List[dict], max_questions: int) -> List[dict]:
    pool = facts[:]
    random.shuffle(pool)
    def_facts = [f for f in pool if f["isDef"]]
    opt_source = def_facts if len(def_facts) >= 3 else pool

    target_mcq = round(max_questions * 0.6)
    target_tf = max_questions - target_mcq
    questions: List[dict] = []
    used: Set[str] = set()

    def make_mcq(fact: dict, idx: int) -> Optional[dict]:
        reverse = (idx % 3 == 1) and fact["isDef"] and len(def_facts) >= 4
        correct_raw = fact["subject"] if reverse else fact["def"]
        correct_key = remove_accents(correct_raw)

        others = [x for x in opt_source if x is not fact]
        random.shuffle(others)
        distractors: List[str] = []
        seen: Set[str] = {correct_key}

        for cand_fact in others:
            cand = cand_fact["subject"] if reverse else cand_fact["def"]
            ck = remove_accents(cand)
            if not cand or ck in seen:
                continue
            if reverse and (ck in correct_key or correct_key in ck):
                continue
            seen.add(ck)
            distractors.append(cand)
            if len(distractors) >= 3:
                break

        if len(distractors) < 2:
            return None

        raw_opts = [{"text": correct_raw, "isCorrect": True}] + [
            {"text": d, "isCorrect": False} for d in distractors
        ]
        random.shuffle(raw_opts)
        opts = [
            {"id": f"o_{oi + 1}", "text": o["text"], "isCorrect": o["isCorrect"]}
            for oi, o in enumerate(raw_opts)
        ]

        return {
            "id": "",
            "type": "mcq",
            "lesson": fact["lesson"],
            "title": short_title(fact["lesson"], "Nhận diện") if reverse else short_title(fact["subject"], "Khái niệm"),
            "prompt": (
                f'Khái niệm hoặc nội dung nào ứng với mô tả: "{fact["def"]}"?'
                if reverse
                else (
                    f'Phát biểu nào mô tả đúng về "{fact["subject"]}"?'
                    if fact["isDef"]
                    else f'Nội dung nào phù hợp với kiến thức trong bài "{fact["lesson"]}"?'
                )
            ),
            "options": opts,
            "explanation": fact["full"],
        }

    false_made = 0
    true_made = 0

    def make_tf(fact: dict) -> dict:
        nonlocal false_made, true_made
        want_false = false_made <= true_made
        if want_false:
            if fact["isDef"]:
                s_a = remove_accents(fact["subject"])
                cands = [x for x in opt_source if x["isDef"] and x is not fact]
                random.shuffle(cands)
                for other in cands:
                    s_b = remove_accents(other["subject"])
                    if not s_b or s_a in s_b or s_b in s_a:
                        continue
                    if jaccard(fact["def"], other["def"]) >= 0.65:
                        continue
                    false_made += 1
                    verb = fact["verb"] or "là"
                    return {
                        "id": "",
                        "type": "tf",
                        "lesson": fact["lesson"],
                        "title": short_title(other["subject"], "Nhận định"),
                        "prompt": f'{other["subject"]} {verb} {fact["def"]}.',
                        "answer": False,
                        "explanation": f'Sai — nội dung trên đúng ra thuộc về "{fact["subject"]}": {fact["full"]}',
                    }
            negated = negate_vi(fact["full"])
            if negated:
                false_made += 1
                return {
                    "id": "",
                    "type": "tf",
                    "lesson": fact["lesson"],
                    "title": short_title(fact["subject"], "Nhận định"),
                    "prompt": negated if negated.endswith(".") else negated + ".",
                    "answer": False,
                    "explanation": f'Sai — nhận định đúng là: {fact["full"]}',
                }

        true_made += 1
        return {
            "id": "",
            "type": "tf",
            "lesson": fact["lesson"],
            "title": short_title(fact["subject"], "Nhận định"),
            "prompt": fact["full"] if fact["full"].endswith(".") else fact["full"] + ".",
            "answer": True,
            "explanation": f'Đúng theo nội dung bài học: {fact["full"]}',
        }

    mcq_added = 0
    for idx, f in enumerate(pool):
        if mcq_added >= target_mcq:
            break
        q = make_mcq(f, idx)
        if q:
            questions.append(q)
            used.add(f["full"])
            mcq_added += 1

    tf_order = [f for f in pool if f["full"] not in used] + [f for f in pool if f["full"] in used]
    for f in tf_order:
        if len(questions) >= target_mcq + target_tf:
            break
        questions.append(make_tf(f))

    if len(questions) < max_questions:
        for f in pool:
            if len(questions) >= max_questions:
                break
            if f["full"] not in used:
                questions.append(make_tf(f))
                used.add(f["full"])

    random.shuffle(questions)
    questions = questions[:max_questions]
    for idx, q in enumerate(questions):
        q["id"] = f"q_{idx + 1}"
    return questions


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    file_id = os.environ.get("FILE_ID", "").strip()
    job_id = os.environ.get("JOB_ID", "").strip()
    max_q_raw = os.environ.get("MAX_QUESTIONS", "20").strip()
    out_path = Path(os.environ.get("OUTPUT_PATH", "/tmp/quiz_result.json"))

    if not DRIVE_ID_RE.match(file_id) or not JOB_ID_RE.match(job_id):
        print("::error::FILE_ID or JOB_ID invalid", file=sys.stderr)
        return 1

    max_q = max(5, min(60, int(max_q_raw) if max_q_raw.isdigit() else 20))
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()

    try:
        with tempfile.TemporaryDirectory() as td:
            pdf_path = Path(td) / "source.pdf"
            download_drive_pdf(file_id, pdf_path)
            raw_text, total_pages, pages_read, warning = extract_pdf_text(pdf_path)
            facts, lessons, filtered, trimmed, dedup = extract_facts(raw_text)
            if not facts:
                raise RuntimeError("Không trích xuất được ý chính nào đủ rõ từ PDF.")
            questions = build_questions(facts, max_q)

        mcq_count = sum(1 for q in questions if q["type"] == "mcq")
        tf_count = sum(1 for q in questions if q["type"] == "tf")

        write_json(out_path, {
            "jobId": job_id,
            "status": "done",
            "source": "github-actions-pymupdf",
            "createdAt": now_iso,
            "meta": {
                "fileId": file_id,
                "pages": total_pages,
                "pagesProcessed": pages_read,
                "lessonsFound": len(lessons),
                "mcqCount": mcq_count,
                "tfCount": tf_count,
                "trimmedCount": trimmed,
                "filteredCount": filtered,
                "dedupCount": dedup,
                "warning": warning,
            },
            "lessons": lessons,
            "questions": questions,
        })
        print(f"OK: {len(questions)} questions generated (MCQ={mcq_count}, TF={tf_count}).")
        return 0
    except Exception as exc:
        print(f"::warning::Job {job_id} failed: {exc}", file=sys.stderr)
        write_json(out_path, {
            "jobId": job_id,
            "status": "error",
            "error": str(exc),
            "createdAt": now_iso,
        })
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
