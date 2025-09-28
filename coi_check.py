import re, sys, json
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple

import pdfplumber, fitz
from PIL import Image
import pytesseract
from rapidfuzz import fuzz
from dateutil import parser as dtparser

# ---------------- CONFIG ----------------
LANDLORDS = [
    "Cactus Arrowhead Vistas LLC",
    "Cactus Crossing LLC",
    "Cactus Investments LLC",
    "Cactus Investments Park LLC",
    "Cactus Stapley At 60 LLC",
]
PROPERTY_MANAGER = "Cactus REI"
TWO_MILLION = 2_000_000

# If Tesseract not in PATH on Windows, uncomment and set:
pytesseract.pytesseract.tesseract_cmd = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
# ----------------------------------------

DATE_TOKEN = r'(?:\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}[/-]\d{1,2}[/-]\d{1,2})'

# Dynamic policy type detector
POLICY_TYPE_ANCHOR = re.compile(
    r'\b('
    r'COMMERCIAL\s+GENERAL\s+LIABILITY|GENERAL\s+LIABILITY|LIABILITY|LIAB|'
    r'AUTOMOBILE\s+LIABILITY|AUTO\s+LIAB|GARAGE\s+LIABILITY|'
    r'UMBRELLA|EXCESS|WORKERS\'?\s*COMPENSATION|EMPLOYERS\'?\s*LIABILITY|'
    r'PROPERTY|PROFESSIONAL\s+LIABILITY|ERRORS\s*&\s*OMISSIONS|E&O'
    r')\b', re.I
)

# Label patterns → normalized keys
LIMIT_LABEL_MAP = {
    r'\bEACH\s+OCCURRENCE\b': 'Each Occurrence',
    r'DAMAGE\s+TO\s+PREMISES.*RENTED': 'Damage To Premises Rented',
    r'\bDAMAGE\s+TO\s+PREMISES\b': 'Damage To Premises Rented',  # split variant
    r'\bMED\s*EXP\b.*ONE\s+PERSON': 'Med Exp (Any one person)',
    r'PERSONAL.*ADV.*INJURY': 'Personal & Adv Injury',
    r'\bGENERAL\s+AGGREGATE\b': 'General Aggregate',
    r'PRODUCTS.*COMPLETED.*OPERATIONS.*AGG': 'Products-Completed Operations Aggregate',
    r'PRODUCTS[^\n]*OPS.*AGG': 'Products-Completed Operations Aggregate',  # alt wording
    r'\bCOMBINED\s+SINGLE\s+LIMIT\b|CSL': 'Combined Single Limit',
    r'\bEACH\s+ACCIDENT\b': 'Each Accident',
    r'\bE\.?L\.?\s+EACH\s+ACCIDENT\b': 'Each Accident',  # WC wording
    r'\bAGGREGATE\b': 'Aggregate',
}

HEADER_CERT_HOLDER = re.compile(r'^\s*CERTIFICATE\s+HOLDER\s*$', re.I)
STOP_HEADERS = re.compile(r'^\s*(CANCELLATION|AUTHORIZED\s+REPRESENTATIVE)\b', re.I)

CITY_STATE_ZIP_RX = re.compile(r'\b[A-Z]{2}\s*\d{5}(-\d{4})?\b')  # e.g., AZ 85258

def norm_spaces(s: str) -> str:
    return re.sub(r'[ \t]+', ' ', s).strip()

def norm_name(s: str) -> str:
    s = s.upper()
    s = re.sub(r'[^\w\s]', ' ', s)
    s = re.sub(r'\bL\.?L\.?C\.?\b', ' LLC ', s)
    s = re.sub(r'\s+', ' ', s).strip()
    return s

def normalize_date(raw: Optional[str]) -> Optional[str]:
    if not raw: return None
    try:
        return dtparser.parse(raw, dayfirst=False, fuzzy=True).strftime('%Y-%m-%d')
    except:
        return None

def score_holder_text(txt: str) -> int:
    """Heuristic score: higher = more likely to be the Certificate Holder block."""
    u = txt.upper()
    score = 0
    # landlord names
    for ll in LANDLORDS:
        if fuzz.partial_ratio(norm_name(ll), norm_name(u)) >= 85:
            score += 50
    # property manager variants
    for pm in ["C/O CACTUS REI", "C/O CACTUS REI LLC", "CACTUS REI", "CACTUS REI LLC",
               "CACTUS REI PROPERTY MGMT", "CACTUS REI PROPERTY MANAGEMENT"]:
        if fuzz.partial_ratio(norm_name(pm), norm_name(u)) >= 85:
            score += 30
    # address hints
    if "C/O" in u: score += 10
    if CITY_STATE_ZIP_RX.search(u): score += 10
    if re.search(r'\d', u) and re.search(r'\b(ST|AVE|DR|RD|BLVD|PKWY|SUITE|STE|#)\b', u): score += 10
    # obvious non-holder noise penalty
    if re.search(r'WORKERS?|EMPLOYERS?\s+LIABILITY|E\.L\.', u): score -= 40
    if re.search(r'DESCRIPTION\s+OF\s+OPERATIONS', u, re.I): score -= 40
    return score

def get_pages_text(path: str) -> List[str]:
    # digital text first
    pages = []
    with pdfplumber.open(path) as pdf:
        for p in pdf.pages:
            pages.append(p.extract_text() or "")
    if sum(len(x) for x in pages) >= 200:
        return pages
    # OCR fallback (full-page)
    doc = fitz.open(path)
    pages = []
    for i in range(len(doc)):
        mat = fitz.Matrix(300/72, 300/72)
        pix = doc[i].get_pixmap(matrix=mat, alpha=False)
        img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
        pages.append(pytesseract.image_to_string(img))
    doc.close()
    return pages

# -------- Certificate Holder (text-based) --------
def extract_certificate_holder_block(page_text: str) -> str:
    lines = [l.rstrip() for l in page_text.splitlines()]
    out, cap = [], False
    for ln in lines:
        if not cap and HEADER_CERT_HOLDER.search(ln):
            cap = True
            continue
        if cap:
            if STOP_HEADERS.search(ln):
                break
            if ln.strip():
                out.append(ln.strip())
    if out:
        return "\n".join(out[-8:]).strip()  # keep last lines (address-ish)
    # Fallback: last 30 lines before cancellation
    tail = [l.strip() for l in lines[-35:] if l.strip()]
    for i, ln in enumerate(tail):
        if re.search(r'\bCANCELLATION\b', ln, re.I):
            blk = tail[max(0, i-15):i]
            return "\n".join(blk).strip()
    return "\n".join(tail[-12:]).strip()

# -------- Certificate Holder (positional fallback) --------
def extract_certificate_holder_positional_fallback(pdf_path: str) -> str:
    """
    Dynamic fallback:
      - Find bottom-most 'CANCELLATION'
      - Take a narrow left rectangle above it
      - Keep only address-like lines (names, C/O, LLC, city/state/ZIP)
    """
    best = ""
    NAME_RX = re.compile(r'\b(LLC|LLP|INC|CO\.?|COMPANY|C\/O|CACTUS)\b', re.I)

    def is_addressish(ln: str) -> bool:
        ln_u = ln.upper()
        if NAME_RX.search(ln_u): return True
        if CITY_STATE_ZIP_RX.search(ln_u): return True
        if re.search(r'\d', ln_u) and re.search(r'\b(ST|AVE|DR|RD|BLVD|PKWY|SUITE|STE|#)\b', ln_u): return True
        return False

    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            W, H = page.width, page.height
            words = page.extract_words(use_text_flow=True) or []
            if not words:
                continue

            cancel_tops = [w["top"] for w in words if re.fullmatch(r'CANCELLATION', w["text"], flags=re.I)]
            if not cancel_tops:
                continue
            y_cancel = max(cancel_tops)  # bottom-most

            # Narrow left zone just above cancellation
            x0, x1 = 0, W * 0.42
            y0, y1 = max(0, y_cancel - H * 0.32), y_cancel - 2

            region = page.within_bbox((x0, y0, x1, y1))
            rwords = region.extract_words(use_text_flow=True) or []
            if not rwords:
                continue

            rwords.sort(key=lambda w: (round(w["top"]), w["x0"]))
            lines, cur_y, cur = [], None, []
            for w in rwords:
                y = round(w["top"])
                if cur_y is None or abs(y - cur_y) > 3:
                    if cur:
                        lines.append(" ".join(cur))
                    cur_y, cur = y, [w["text"]]
                else:
                    cur.append(w["text"])
            if cur:
                lines.append(" ".join(cur))

            # Drop remarks-ish lines first
            filtered = []
            for ln in lines:
                if re.search(r'^(DESCRIPTION\s+OF\s+OPERATIONS|LOC:|ATTACHED|ADDITIONAL\s+INSURED|CERTIFICATE\s+IS\s+ISSUED)', ln, re.I):
                    break
                if ln.strip():
                    filtered.append(ln.strip())

            # Keep only address-like lines
            addr_only = [ln for ln in filtered if is_addressish(ln)]
            cand = "\n".join(addr_only[-8:] if addr_only else filtered[-8:]).strip()
            if len(cand) > len(best):
                best = cand
    return best.strip()

def extract_certificate_holder_positional_headered(pdf_path: str) -> str:
    """
    Read the Certificate Holder box precisely:
      - Find 'CERTIFICATE' then 'HOLDER' on the same line.
      - Capture the left column under it until 'CANCELLATION' / 'AUTHORIZED REPRESENTATIVE'.
      - Rebuild lines by Y; strip remarks/LOC noise.
    """
    best = ""
    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            words = page.extract_words(use_text_flow=True, keep_blank_chars=False) or []
            if not words:
                continue

            # Find 'CERTIFICATE' + 'HOLDER' on roughly same Y
            header_idx = None
            for i, w in enumerate(words):
                if re.fullmatch(r'CERTIFICATE', w["text"], flags=re.I):
                    if i + 1 < len(words):
                        w2 = words[i + 1]
                        if re.fullmatch(r'HOLDER', w2["text"], flags=re.I) and abs(w["top"] - w2["top"]) < 6:
                            header_idx = i
                            break
            if header_idx is None:
                continue

            # Start Y just below the header
            y0 = max(words[header_idx]["bottom"], words[header_idx + 1]["bottom"])

            # Stop Y at the first stop header
            stop_y = pdf.pages[0].height
            for w in words:
                if re.match(r'^(CANCELLATION|AUTHORIZED\s+REPRESENTATIVE|SHOULD\s+ANY\s+OF\s+THE\s+ABOVE)', w["text"], re.I):
                    stop_y = min(stop_y, w["top"])

            # Left column (slightly wider to be safe)
            x0, x1 = 0, pdf.pages[0].width * 0.60
            region = pdf.pages[0].within_bbox((x0, y0, x1, stop_y))
            rwords = region.extract_words(use_text_flow=True) or []
            if not rwords:
                continue

            # Rebuild lines by Y
            rwords.sort(key=lambda ww: (round(ww["top"]), ww["x0"]))
            lines, cur_y, cur = [], None, []
            for w in rwords:
                y = round(w["top"])
                if cur_y is None or abs(y - cur_y) > 4:
                    if cur: lines.append(" ".join(cur))
                    cur_y, cur = y, [w["text"]]
                else:
                    cur.append(w["text"])
            if cur: lines.append(" ".join(cur))

            # Remove noise
            filtered = []
            STOP_RX = re.compile(r'^(DESCRIPTION\s+OF\s+OPERATIONS|LOC:|ATTACHED|ADDITIONAL\s+INSURED|CERTIFICATE\s+IS\s+ISSUED)', re.I)
            for ln in lines:
                if STOP_RX.search(ln): break
                if ln.strip(): filtered.append(ln.strip())

            txt = "\n".join(filtered[-8:]).strip()  # keep last few (address-shaped) lines
            if len(txt) > len(best): best = txt
    return best.strip()

def extract_certificate_holder_image_ocr(pdf_path: str) -> str:
    """
    Crop likely Certificate Holder regions and OCR them.
    Choose the highest-scoring block by landlord/PM/address heuristics.
    """
    best_txt, best_score = "", -10**9
    with fitz.open(pdf_path) as doc:
        for i in range(len(doc)):
            page = doc[i]
            W, H = page.rect.width, page.rect.height

            # Strategy A: dynamic region above 'CANCELLATION' (found via pdfplumber)
            try:
                with pdfplumber.open(pdf_path) as pp:
                    p = pp.pages[i]
                    words = p.extract_words(use_text_flow=True) or []
                    canc_tops = [w["top"] for w in words if re.fullmatch(r'CANCELLATION', w["text"], flags=re.I)]
                    if canc_tops:
                        y_cancel = max(canc_tops)
                        x0, x1 = 0.00 * W, 0.45 * W
                        y0, y1 = max(0, y_cancel - 0.32 * H), y_cancel - 2
                        rect = fitz.Rect(x0, y0, x1, y1)
                        pix = page.get_pixmap(matrix=fitz.Matrix(3, 3), clip=rect, alpha=False)
                        img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                        txt = pytesseract.image_to_string(img, config="--psm 6")
                        txt = "\n".join(ln.strip() for ln in txt.splitlines() if ln.strip())
                        sc = score_holder_text(txt)
                        if sc > best_score and len(txt) > 10:
                            best_txt, best_score = txt, sc
            except Exception:
                pass

            # Strategy B: generic bottom-left bands
            rects = [
                fitz.Rect(0.00 * W, 0.60 * H, 0.50 * W, 0.95 * H),
                fitz.Rect(0.00 * W, 0.65 * H, 0.52 * W, 0.98 * H),
                fitz.Rect(0.00 * W, 0.58 * H, 0.48 * W, 0.93 * H),
            ]
            for rect in rects:
                pix = page.get_pixmap(matrix=fitz.Matrix(3, 3), clip=rect, alpha=False)
                img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                txt = pytesseract.image_to_string(img, config="--psm 6")
                txt = "\n".join(ln.strip() for ln in txt.splitlines() if ln.strip())
                sc = score_holder_text(txt)
                if sc > best_score and len(txt) > 10:
                    best_txt, best_score = txt, sc

    # Final clean
    best_txt = "\n".join(
        ln for ln in best_txt.splitlines()
        if not re.match(r'^\s*(DESCRIPTION\s+OF\s+OPERATIONS|LOC:|ATTACHED|ADDITIONAL\s+INSURED)', ln, re.I)
    ).strip()
    return best_txt

def parse_certificate_holder(holder_text: str) -> Tuple[Optional[str], bool]:
    nh = norm_name(holder_text)
    # landlord (best fuzzy ≥ 88)
    best = None; best_score = 0
    for orig in LANDLORDS:
        cand = norm_name(orig)
        sc = fuzz.partial_ratio(cand, nh)
        if sc > best_score:
            best, best_score = orig, sc
    landlord = best if best_score >= 88 else None

    # property manager (accept common variants)
    rei_score = max(
        fuzz.partial_ratio(norm_name("C/O CACTUS REI"), nh),
        fuzz.partial_ratio(norm_name("C/O CACTUS REI LLC"), nh),
        fuzz.partial_ratio(norm_name("CACTUS REI"), nh),
        fuzz.partial_ratio(norm_name("CACTUS REI LLC"), nh),
    )
    has_pm = rei_score >= 88
    return landlord, has_pm

# -------- Policies (dynamic) --------
def collect_coverages_blocks(pages_text: List[str]) -> List[str]:
    blocks = []
    for page in pages_text:
        lines = [l for l in page.splitlines()]
        for i, ln in enumerate(lines):
            if POLICY_TYPE_ANCHOR.search(ln):
                blocks.append("\n".join(lines[max(0, i-2): min(len(lines), i+60)]))
                break
    return blocks

def split_policy_rows(block: str) -> List[str]:
    rows, cur = [], []
    for ln in [norm_spaces(l) for l in block.splitlines() if l.strip()]:
        if POLICY_TYPE_ANCHOR.search(ln):
            if cur:
                rows.append("\n".join(cur))
                cur = []
        cur.append(ln)
    if cur:
        rows.append("\n".join(cur))
    return rows

def _first_amount_after(text: str, start_idx: int) -> Optional[float]:
    sub = text[start_idx:]
    m = re.search(r'\$?\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]+)?)', sub)
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except:
            pass
    m2 = re.search(r'([0-9]+(?:\.[0-9]+)?)\s*M(ILLION)?', sub, re.I)
    if m2:
        return float(m2.group(1)) * 1_000_000
    return None

def find_amount_near_label(lines: List[str], i: int, patt: str) -> Optional[float]:
    line = lines[i]
    m = re.search(patt, line, re.I)
    if m:
        amt = _first_amount_after(line, m.end())
        if amt is not None:
            return amt
    for k in (1, 2):
        if i + k < len(lines):
            nxt = lines[i + k]
            m1 = re.search(r'\$?\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]+)?)', nxt)
            if m1:
                try:
                    return float(m1.group(1).replace(',', ''))
                except:
                    pass
            m2 = re.search(r'([0-9]+(?:\.[0-9]+)?)\s*M(ILLION)?', nxt, re.I)
            if m2:
                return float(m2.group(1)) * 1_000_000
    return None

def parse_policy_row(row: str) -> Dict[str, Any]:
    out = {
        "type": None, "policy_number": None,
        "effective": None, "expiration": None,
        "limits": {}, "limits_over_2m": []
    }
    # TYPE
    type_matches = [m.group(0) for m in re.finditer(POLICY_TYPE_ANCHOR, row)]
    if type_matches:
        out["type"] = max(type_matches, key=len).upper()
    # DATES
    dates = re.findall(DATE_TOKEN, row)
    eff_raw = dates[0] if dates else None
    exp_raw = dates[1] if len(dates) > 1 else None
    out["effective"] = normalize_date(eff_raw)
    out["expiration"] = normalize_date(exp_raw)
    # POLICY NUMBER (token before first date)
    if eff_raw:
        before = row.split(eff_raw)[0]
        tokens = [t.strip(",.;:()") for t in before.split() if t and t.upper() != 'X']
        for tok in reversed(tokens):
            if not re.fullmatch(DATE_TOKEN, tok):
                if re.search(r'[A-Za-z0-9]', tok):
                    out["policy_number"] = tok
                    break
    # LIMITS (by labels)
    lines = row.splitlines()
    for i, ln in enumerate(lines):
        for patt, label in LIMIT_LABEL_MAP.items():
            if re.search(patt, ln, re.I):
                amt = find_amount_near_label(lines, i, patt)
                if amt is not None:
                    out["limits"][label] = amt
    # OVER 2M
    for k, v in out["limits"].items():
        if v is not None and v >= TWO_MILLION:
            out["limits_over_2m"].append([k, v])
    return out

def extract_cgl_limits_positional(pdf_path: str) -> Dict[str, float]:
    """
    Positional read bounded to the CGL table only, focusing on the amount column.
    Avoids leaking Workers' Comp/EL "Each Accident" into CGL.
    """
    import statistics
    results: Dict[str, float] = {}

    def words_to_lines(words):
        words.sort(key=lambda w: (round(w["top"]), w["x0"]))
        lines, cur_y, cur = [], None, []
        for w in words:
            y = round(w["top"])
            if cur_y is None or abs(y - cur_y) > 3:
                if cur:
                    lines.append((cur_y, cur))
                cur_y, cur = y, [w]
            else:
                cur.append(w)
        if cur:
            lines.append((cur_y, cur))
        return lines

    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            words = page.extract_words(use_text_flow=True) or []
            if not words:
                continue
            lines = words_to_lines(words)

            # locate CGL header and next policy header to bound the band
            cgl_y, y_end = None, None
            for idx, (y, ws) in enumerate(lines):
                text = " ".join(w["text"] for w in ws)
                if re.search(r'\bCOMMERCIAL\s+GENERAL\s+LIABILITY\b', text, re.I):
                    cgl_y = y
                    for y2, ws2 in lines[idx+1: idx+80]:
                        t2 = " ".join(w["text"] for w in ws2)
                        if re.search(POLICY_TYPE_ANCHOR, t2) and not re.search(r'COMMERCIAL\s+GENERAL\s+LIABILITY', t2, re.I):
                            y_end = y2
                            break
                    break
            if cgl_y is None:
                continue
            if y_end is None:
                y_end = cgl_y + 9999

            band = [(y, ws) for (y, ws) in lines if cgl_y - 2 <= y < y_end]

            # numeric tokens in band
            nums = []
            for y, ws in band:
                for w in ws:
                    t = w["text"]
                    if re.fullmatch(r'\$?\d{1,3}(?:,\d{3})*(?:\.\d+)?', t) or re.fullmatch(r'\d+(?:\.\d+)?\s*M(?:ILLION)?', t, re.I):
                        nums.append((y, w["x0"], t))
            if not nums:
                continue

            # focus on right-most amount column via median x
            median_x = statistics.median(nx for _, nx, _ in nums)
            nums = [(ny, nx, t) for (ny, nx, t) in nums if nx >= median_x * 0.9]

            # labels → nearest right-side amount
            for patt, label in LIMIT_LABEL_MAP.items():
                if label == "Each Accident":
                    continue  # never return WC/EL fields for CGL
                best_val = None
                for y, ws in band:
                    line = " ".join(w["text"] for w in ws)
                    m = re.search(patt, line, re.I)
                    if not m:
                        continue
                    ref_x = None
                    idx = m.end()
                    count = 0
                    for w in ws:
                        count += len(w["text"]) + 1
                        if count >= idx:
                            ref_x = w["x0"]; break
                    if ref_x is None and ws:
                        ref_x = sum(w["x0"] for w in ws) / len(ws)

                    cands = [(ny, nx, t) for (ny, nx, t) in nums if abs(ny - y) <= 3 and nx >= ref_x]
                    if not cands:
                        cands = [(ny, nx, t) for (ny, nx, t) in nums if 0 < (ny - y) <= 6]
                    if not cands:
                        continue

                    ny, nx, t = min(cands, key=lambda c: abs(c[1] - ref_x))
                    if re.search(r'M', t, re.I):
                        v = float(re.sub(r'[^\d\.]', '', t)) * 1_000_000
                    else:
                        v = float(t.replace(',', '').replace('$', ''))
                    best_val = v
                    break
                if best_val is not None:
                    results[label] = best_val

            if results:
                return results
    return results

def is_meaningful_policy(pol: Dict[str, Any]) -> bool:
    if not pol.get("type"):
        return False

    t = pol["type"].strip().upper()
    num = (pol.get("policy_number") or "").strip().upper()
    has_limits = bool(pol["limits"])

    # kill generic "LIABILITY" rows unless they have real limits
    if t == "LIABILITY" and not has_limits:
        return False

    # drop placeholder policy numbers
    if num in {"MM/DD/YYYY", "MM-DD-YYYY"}:
        return False

    # must have at least a real number OR any date OR any limit
    if not (pol.get("policy_number") or pol.get("effective") or pol.get("expiration") or has_limits):
        return False

    # drop accidental date as policy number
    if pol.get("policy_number") and re.fullmatch(DATE_TOKEN, pol["policy_number"]):
        return False

    return True

# ---------------- MAIN EVAL ----------------
def evaluate_pdf(path: str) -> Dict[str, Any]:
    pages_text = get_pages_text(path)

    # 1) Certificate holder: header-anchored → text-scan → positional fallback
    holder_text = extract_certificate_holder_positional_headered(path)

    if len(holder_text) < 20:
        for ptxt in pages_text:
            blk = extract_certificate_holder_block(ptxt)
            if len(blk) > len(holder_text):
                holder_text = blk

    if len(holder_text) < 20:
        holder_text = extract_certificate_holder_positional_fallback(path)

    # 2) If weak score or WC/EL noise, try image OCR fallback and keep better
    if (score_holder_text(holder_text) < 20 or
        re.search(r'WORKERS?|EMPLOYERS?\s+LIABILITY|E\.L\.', holder_text, re.I)):
        ocr_txt = extract_certificate_holder_image_ocr(path)
        if score_holder_text(ocr_txt) > score_holder_text(holder_text):
            holder_text = ocr_txt

    # Clean noisy lines
    holder_text = "\n".join(
    ln for ln in holder_text.splitlines()
    if not re.match(
        r'^\s*(DESCRIPTION\s+OF\s+OPERATIONS|LOC:|CERTIFICATE\s+HOLDER\s+IS\b|CERTIFICATE\s+HOLDER\b|ATTACHED)',
        ln, re.I
    )
).strip()

    # Parse landlord + property manager flags
    landlord, has_pm = parse_certificate_holder(holder_text)

    

    # 3) Policies (dynamic)
    policies: List[Dict[str, Any]] = []
    for block in collect_coverages_blocks(pages_text):
        for row in split_policy_rows(block):
            pol = parse_policy_row(row)
            if is_meaningful_policy(pol):
                sig = (pol["type"], pol.get("policy_number"), pol.get("effective"), pol.get("expiration"))
                if not any((p["type"], p.get("policy_number"), p.get("effective"), p.get("expiration")) == sig for p in policies):
                    policies.append(pol)

    # 4) Positional override for CGL limits (fix column drift)
    pos_limits = extract_cgl_limits_positional(path)
    if pos_limits:
        for p in policies:
            t = (p.get("type") or "").upper()
            if "COMMERCIAL" in t and "GENERAL" in t and "LIABILITY" in t:
                p["limits"].update(pos_limits)
                p["limits_over_2m"] = [
                    [k, v] for k, v in p["limits"].items()
                    if v is not None and v >= TWO_MILLION
                ]

    return {
        "file": Path(path).name,
        "certificate_holder_raw": holder_text,
        "certificate_holder": {
            "landlord": landlord,
            "has_property_manager_cactus_rei": has_pm
        },
        "policies": policies,
        "rules": {
            "holder_has_landlord": landlord is not None,
            "holder_has_cactus_rei": has_pm
        }
    }

def main():
    if len(sys.argv) < 2:
        print("Usage: python coi_check.py <input.pdf>")
        sys.exit(1)
    inpath = sys.argv[1]
    if not Path(inpath).exists():
        print(f"File not found: {inpath}")
        sys.exit(1)
    print(json.dumps(evaluate_pdf(inpath), indent=2))

if __name__ == "__main__":
    main()
