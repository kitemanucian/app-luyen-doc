import json
import os
import re
import threading
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

# 🌱 Nạp biến môi trường từ file .env (nếu có). Hoàn toàn tùy chọn —
# thiếu thư viện python-dotenv thì bỏ qua và chạy y như cũ.
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

import sys
import requests  # Gọi Gemini AI từ backend

# 🌐 Dịch nghĩa dự phòng bằng Gemini — vì Google dịch CHẶN IP máy chủ (Render → 429)
from dich_ai import dich_hang_loat as _gemini_dich_hang_loat
from dich_ai import dich_mot_tu as _gemini_dich_mot_tu
from dich_ai import _goi_gemini as _goi_gemini_text


# 🔋 THƯ VIỆN NẶNG — CHỈ NẠP KHI THỰC SỰ CẦN
# Vì sao: Render Free chỉ có 0.1 CPU + 512MB RAM. Nếu nạp sẵn cv2/PyMuPDF/OCR/spaCy
# ngay lúc khởi động thì app mất 60-120 giây mới "sống" (Render dễ coi là chết → web sập)
# và tốn ~150MB RAM vô ích khi chỉ cần đọc bài. Nay chúng chỉ được nạp khi có người
# tải PDF/ảnh lên, hoặc lần đầu phân tích bài tiếng Anh.
class _NapSau:
    """Đóng giả module: lần đầu ai đó dùng (.thuoc_tinh) mới thực sự import."""

    def __init__(self, ten: str):
        self._ten = ten
        self._m = None

    def __getattr__(self, ten_thuoc_tinh: str):
        if self._m is None:
            import importlib
            print(f"⏳ Nạp thư viện {self._ten} (lần đầu dùng)...")
            self._m = importlib.import_module(self._ten)
        return getattr(self._m, ten_thuoc_tinh)


cv2 = _NapSau("cv2")
np = _NapSau("numpy")
pymupdf = _NapSau("pymupdf")   # đọc PDF
pytesseract = _NapSau("pytesseract")

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

app = FastAPI()
THOI_DIEM_KHOI_DONG = time.time()


def _ram_mb() -> int:
    """RAM đỉnh đã dùng (MB) — để thấy trong Logs nếu app bị Render giết vì hết RAM."""
    try:
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(rss / (1024 * 1024)) if sys.platform == "darwin" else int(rss / 1024)
    except Exception:
        return 0


@app.get("/healthz")
def healthz():
    """🩺 NHỊP TIM SIÊU NHẸ: trả lời ngay, cho biết app còn sống + đang dùng bao nhiêu RAM."""
    return {
        "ok": True,
        "rss_mb": _ram_mb(),
        "uptime_giay": int(time.time() - THOI_DIEM_KHOI_DONG),
    }


def _theo_doi_ram():
    """In RAM mỗi 5 phút vào Logs — sau này nhìn Logs là biết app có bị giết vì hết RAM không."""
    while True:
        time.sleep(300)
        print(f"🧠 RAM đỉnh: {_ram_mb()} MB | uptime {int(time.time() - THOI_DIEM_KHOI_DONG)}s")


threading.Thread(target=_theo_doi_ram, daemon=True).start()

# 1. MỞ KHÓA CORS CHO TRÌNH DUYỆT GIAO TIẾP
# Mặc định "*" y như trước (chạy local không đổi gì).

# Khi deploy, đặt biến môi trường ALLOWED_ORIGINS cho an toàn, ví dụ:
#   ALLOWED_ORIGINS=https://app-luyen-doc.onrender.com
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "*").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 2. NÃO BỘ NLP (spaCy) — NẠP LƯỜI
# ⚠️ CHỈ nạp tagger + attribute_ruler + lemmatizer (bỏ "parser" và "ner").
# Web này không dùng cây phụ thuộc / thực thể, mà 2 tầng đó ngốn phần lớn RAM
# → bài dài hàng chục nghìn từ là nổ hạn mức 512MB của Render.
_nlp = None


def lay_nlp():
    """Trả về mô hình spaCy, chỉ nạp đúng 1 lần khi có bài tiếng Anh đầu tiên.
    Nhờ vậy lúc khởi động app nhẹ và nhanh hơn hẳn (rất quan trọng với Render Free)."""
    global _nlp
    if _nlp is None:
        import spacy
        print("⏳ Đang tải mô hình Ngôn ngữ học spaCy (lần đầu dùng)...")
        _nlp = spacy.load("en_core_web_sm", exclude=["parser", "ner"])
        print("✅ Đã tải xong spaCy!")
    return _nlp

# 3. NẠP TỪ ĐIỂN VÀO RAM (Bao gồm cả Cấp độ, Phiên âm và Nghĩa)
TU_DIEN = {}
du_ong_dan = "full-word.json"

if os.path.exists(du_ong_dan):
    with open(du_ong_dan, "r", encoding="utf-8") as file:
        data = json.load(file)
        for item in data:
            val = item.get("value", {})
            word = val.get("word", "")
            level = val.get("level", "")
            type_tu = val.get("type", "")  # Từ loại (noun, verb, adjective...)
            # Phiên âm nằm trong nhánh phonetics (us/uk), không phải cấp cao nhất
            phonetics = val.get("phonetics", {})
            # Bỏ dấu / ở đầu/cuối để hiển thị nhất quán (tooltip tự thêm cặp / / khi vẽ)
            ipa = (phonetics.get("us") or phonetics.get("uk") or "").strip("/")
            # Audio phát âm chuẩn Oxford (dùng khi bấm vào từ)
            audio = val.get("us", {}).get("mp3", "") or val.get("uk", {}).get("mp3", "")
            meaning = val.get("meaning", "Đang cập nhật")
            # Lấy câu ví dụ đầu tiên để tooltip có nội dung ngay
            vi_du_sach = val.get("examples", [])
            example = vi_du_sach[0] if vi_du_sach else ""

            # NẠP TẤT CẢ TỪ (không lọc cấp độ) để /tra-tu trả đủ phiên âm + ví dụ kể cả A1/A2.
            # Cấp độ chuẩn khi hiển thị sẽ ưu tiên bảng CSV (CEFR) ở bước 3.5.
            if word:
                TU_DIEN[word.lower()] = {
                    "level": level,
                    "ipa": ipa,
                    "meaning": meaning,
                    "example": example,
                    "audio": audio,
                    "type": type_tu,
                }
    print(f"✅ Đã nạp thành công {len(TU_DIEN)} từ vựng cốt lõi vào RAM!")
else:
    print(f"⚠️ Lỗi: Không tìm thấy file {du_ong_dan}.")

# 3.5 NẠP BẢNG CẤP ĐỘ CEFR TỪ CSV (9.936 TỪ — PHỦ CẢ A1/A2) ĐỂ THAY CHO CHỮ "CƠ BẢN"
CAP_DO_CSV = {}
# Ưu tiên bản CSV đặt NGAY CẠNH code (python_backend/ENGLISH_CERF_WORDS.csv) để project
# tự chứa khi deploy. Nếu không có thì quay về đường dẫn cũ "../../" — KHÔNG phá vỡ cách chạy hiện tại.
_goc_backend = os.path.dirname(os.path.abspath(__file__))
_cac_duong_csv = [
    os.path.join(_goc_backend, "ENGLISH_CERF_WORDS.csv"),
    os.path.join(_goc_backend, "..", "..", "ENGLISH_CERF_WORDS.csv"),
]
duong_csv = next((p for p in _cac_duong_csv if os.path.exists(p)), _cac_duong_csv[0])

# Thứ tự CEFR từ dễ → khó. CSV có Nhiều từ lặp lại với 2 cấp độ (vd: house = A1 + C1, man = A1 + C1,
# good = A1 + B2, water = A1 + B2...). Phải luôn giữ cấp độ DỄ NHẤT, nếu không từ vựng rất cơ bản
# sẽ bị xếp sai thành C1/C2 và bị tô màu sai trên bài đọc.
THU_TU_CEFR = {"A1": 0, "A2": 1, "B1": 2, "B2": 3, "C1": 4, "C2": 5}

def cap_do_de_nhat(a, b):
    """Chọn cấp độ DỄ hơn giữa 2 giá trị (A1 < A2 < B1 < B2 < C1 < C2)."""
    if not a:
        return b
    if not b:
        return a
    return a if THU_TU_CEFR.get(a, 9) <= THU_TU_CEFR.get(b, 9) else b

if os.path.exists(duong_csv):
    with open(duong_csv, "r", encoding="utf-8") as file:
        next(file, None)  # Bỏ dòng tiêu đề "headword,CEFR"
        for dong in file:
            dong = dong.strip()
            if not dong:
                continue
            phan = dong.rsplit(",", 1)  # Tách cấp độ nằm ở cuối dòng
            if len(phan) != 2:
                continue
            dau_tu, cap_do = phan[0].strip().lower(), phan[1].strip()
            # Một số dòng có nhiều biến thể viết tách bằng dấu / (vd: a.m./A.M./am/AM)
            for bien_the in dau_tu.split("/"):
                bien_the = bien_the.strip()
                if bien_the:
                    # Giữ cấp độ DỄ NHẤT khi từ lặp lại nhiều lần — từ cơ bản không bị xếp C1/C2
                    CAP_DO_CSV[bien_the] = cap_do_de_nhat(CAP_DO_CSV.get(bien_the), cap_do)
    print(f"✅ Đã nạp {len(CAP_DO_CSV)} cấp độ CEFR từ CSV vào RAM!")
else:
    print(f"⚠️ Không tìm thấy file {duong_csv} — chữ 'Cơ bản' sẽ còn xuất hiện.")


@lru_cache(maxsize=50000)   # 🚀 nhớ kết quả theo từng từ — bài sau mở lại gần như TỨC THÌ
# ⚠️ Từ điển tĩnh (CSV + full-word.json) nạp 1 lần vào RAM lúc khởi động nên kết quả
#    của hàm này KHÔNG BAO GIỜ đổi trong 1 phiên chạy → cache an toàn tuyệt đối.
def cap_do_cuoi_cung(tu: str) -> str:
    """Cấp độ CEFR: ưu tiên bảng CSV (9.936 từ, phủ cả A1/A2, chính xác hơn);
    từ nào CSV không có thì dùng level trong full-word.json."""
    if not tu:
        return ""
    return CAP_DO_CSV.get(tu) or (TU_DIEN.get(tu, {}).get("level") or "")


# 3.6 TỪ LOẠI (POS) — BẢN ĐỒ NHÃN TIẾNG ANH -> TIẾNG VIỆT
# Đủ 17 nhãn có trong full-word.json (noun, verb, adjective, adverb, preposition...)
POS_TV = {
    "noun": "danh từ",
    "verb": "động từ",
    "adjective": "tính từ",
    "adverb": "trạng từ",
    "pronoun": "đại từ",
    "preposition": "giới từ",
    "determiner": "từ hạn định",
    "number": "số từ",
    "conjunction": "liên từ",
    "exclamation": "thán từ",
    "modal verb": "trợ động từ tình thái",
    "ordinal number": "số thứ tự",
    "auxiliary verb": "trợ động từ",
    "indefinite article": "mạo từ không xác định",
    "linking verb": "động từ nối",
    "definite article": "mạo từ xác định",
    "infinitive marker": "tiểu từ nguyên mẫu",
}
# Nhãn spaCy (pos_) -> tiếng Việt — dự phòng cho từ KHÔNG có trong full-word.json
POS_SPACY_TV = {
    "NOUN": "danh từ", "PROPN": "danh từ riêng", "VERB": "động từ",
    "AUX": "trợ động từ", "ADJ": "tính từ", "ADV": "trạng từ",
    "PRON": "đại từ", "DET": "từ hạn định", "ADP": "giới từ",
    "CCONJ": "liên từ", "SCONJ": "liên từ phụ", "CONJ": "liên từ",
    "NUM": "số từ", "PART": "tiểu từ", "INTJ": "thán từ",
    "SYM": "ký hiệu", "X": "từ khác",
}


def pos_tieng_viet(tu: str, type_tu_dien: str = "", nhan_spacy: str = "") -> str:
    """Từ loại tiếng Việt: ưu tiên 'type' có sẵn trong full-word.json (noun, verb...);
    từ không có trong từ điển thì suy ra bằng spaCy (NOUN, VERB...). Không bao giờ lỗi.

    🚀 nhan_spacy: nhãn từ loại (NOUN/VERB...) ĐÃ CÓ SẴN từ lần gọi spaCy duy nhất của cả
    bài (lemmatize_va_pos) — dùng luôn, KHÔNG gọi nlp() lại từng từ nữa (nhanh gấp ~100 lần)."""
    if type_tu_dien:
        return POS_TV.get(type_tu_dien.lower(), type_tu_dien)
    if nhan_spacy:
        return POS_SPACY_TV.get(nhan_spacy, nhan_spacy)
    if not tu:
        return ""
    doc = lay_nlp()(tu)
    if len(doc) > 0:
        return POS_SPACY_TV.get(doc[0].pos_, doc[0].pos_)
    return ""


# 3.7 HỌ TỪ (WORD FAMILY) — FILE TĨNH BIÊN SOẠN SẴN, NẠP VÀO RAM ĐỂ TRA SIÊU NHANH
HO_TU = {}
duong_ho_tu = os.path.join(os.path.dirname(os.path.abspath(__file__)), "word-families.json")
if os.path.exists(duong_ho_tu):
    with open(duong_ho_tu, "r", encoding="utf-8") as file:
        HO_TU = json.load(file)
    print(f"✅ Đã nạp {len(HO_TU)} họ từ (word family) vào RAM!")
else:
    print("⚠️ Không tìm thấy word-families.json — mọi từ sẽ trả họ từ rỗng.")

# Danh sách từ đã xác nhận KHÔNG có họ từ (Gemini xem trước, lưu sẵn) —
# gặp từ này thì trả [] NGAY, không bao giờ gọi Gemini nữa (khỏi treo ~7s).
KHONG_CO_HO_TU = set()
duong_khong = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tu-khong-co-ho-tu.json")
if os.path.exists(duong_khong):
    with open(duong_khong, "r", encoding="utf-8") as file:
        KHONG_CO_HO_TU = set(json.load(file))
    print(f"✅ Đã nạp {len(KHONG_CO_HO_TU)} từ không có họ từ (trả [] ngay không gọi Gemini)!")
CACHE_HO_TU = {}

# 3.8 CỤM TỪ / THÀNH NGỮ / QUÁN NGỮ TIẾNG ANH — FILE TĨNH BIÊN SOẠN SẴN (GIỐNG word-families.json)
# Mỗi mục: {p: cụm từ chuẩn, t: loại (cụm động từ/thành ngữ/collocation...), m: nghĩa tiếng Việt}
CUM_TU_TIENG_ANH = []
duong_cum_tu = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cum_tu_tieng_anh.json")
if os.path.exists(duong_cum_tu):
    with open(duong_cum_tu, "r", encoding="utf-8") as file:
        CUM_TU_TIENG_ANH = json.load(file)
    # Sắp theo SỐ TỪ GIẢM DẦN: cụm dài khớp trước, cụm ngắn nằm bên trong sẽ không bị đếm trùng
    CUM_TU_TIENG_ANH.sort(key=lambda e: len(e.get("p", "").split()), reverse=True)
    print(f"✅ Đã nạp {len(CUM_TU_TIENG_ANH)} cụm từ/thành ngữ tiếng Anh vào RAM!")
else:
    print("⚠️ Không tìm thấy cum_tu_tieng_anh.json — tính năng Cụm từ tiếng Anh tạm tắt.")


def lemmatize_danh_sach(cac_tu: list[str]) -> list[str]:
    """Gọt gốc từ (lemma) cho TỪNG từ trong danh sách một cách AN TOÀN.

    ⚠️ KHÔNG nối hết rồi khớp theo VỊ TRÍ token như code cũ — vì từ có dấu nháy đơn
    (vd "it's", "world's") hoặc gạch nối (vd "built-in") bị spaCy tách thành NHIỀU token
    ("it" + "'s", "built" + "-" + "in") làm MỌI TỪ PHÍA SAU lệch cục: temperature nhận
    nhầm lemma "habitation" (bị tô C2 sai + hiện nghĩa "chỗ ở"), difference nhận "cosmic".

    Cách mới: nối các từ bằng dấu cách, rồi khớp từng từ theo KHOẢNG KÝ TỰ của chính nó
    (offset trong chuỗi đã nối) — tuyệt đối không bao giờ lệch, kể cả khi một từ tách
    thành nhiều token."""
    if not cac_tu:
        return []
    doc = lay_nlp()(" ".join(cac_tu))
    # Offset (vị trí ký tự) bắt đầu của từng từ trong chuỗi đã nối (mỗi từ cách 1 dấu cách)
    bat_dau = []
    vi_tri = 0
    for w in cac_tu:
        bat_dau.append(vi_tri)
        vi_tri += len(w) + 1
    cac_goc = []
    for i, w in enumerate(cac_tu):
        ket = bat_dau[i] + len(w)  # ký tự ngay sau từ thứ i (trong chuỗi đã nối)
        goc = w
        for t in doc:
            if bat_dau[i] <= t.idx < ket:
                # Bỏ qua dấu câu/dấu cách — lấy lemma của token chữ đầu tiên thuộc phạm vi từ này
                if not t.is_punct and not t.is_space:
                    goc = t.lemma_.lower()
                    break
        cac_goc.append(goc)
    return cac_goc


# Các gốc ĐÚNG LÀ trợ động từ thật — chỉ những từ này mới hiện "trợ động từ" trong tooltip.
TRO_DONG_TU_GOC = {
    "be", "am", "is", "are", "was", "were", "been", "being",
    "have", "has", "had", "do", "does", "did",
    "will", "would", "shall", "should", "can", "could", "may", "might", "must",
}


def lemmatize_va_pos(cac_tu: list[str]):
    """Gốt gốc từ + LẤY LUÔN nhãn từ loại bằng ĐÚNG 1 LẦN gọi spaCy cho cả danh sách.

    Trả về (danh sách gốc từ, {gốc từ: nhãn spaCy như 'NOUN'/'VERB'}).

    🐞 VÌ SAO CẦN HÀM NÀY: trước đây /lay-cap-do gọi pos_tieng_viet() cho TỪNG từ, mà
    từ nào không có trong full-word.json lại chạy nlp(từ) riêng → bài 300 từ = 300 lần
    spaCy ≈ 10 GIÂY > 7 giây trình duyệt chờ → bị ngắt → BẢNG CẤP ĐỘ TRỐNG → không tô màu.
    Nay chỉ 1 lần spaCy cho cả bài, phần còn lại là tra từ điển trong RAM.
    """
    if not cac_tu:
        return [], {}
    doc = lay_nlp()(" ".join(cac_tu))
    bat_dau = []
    vi_tri = 0
    for w in cac_tu:
        bat_dau.append(vi_tri)
        vi_tri += len(w) + 1
    cac_goc = []
    nhan_pos = {}
    for i, w in enumerate(cac_tu):
        ket = bat_dau[i] + len(w)
        goc = w
        for t in doc:
            if bat_dau[i] <= t.idx < ket:
                if not t.is_punct and not t.is_space:
                    goc = t.lemma_.lower()
                    nhan = t.pos_
                    # ⚠️ spaCy gắn nhãn AUX cho CẢ động từ chính ở dạng quá khứ phân từ /
                    # gerund (leavened, building...) khi nằm trong câu bị động.
                    # → Chỉ những gốc ĐÚNG LÀ trợ động từ thật (be/have/do/will/can/must...)
                    #   mới giữ "trợ động từ"; còn lại trả về "động từ" cho đúng.
                    if nhan == "AUX" and goc not in TRO_DONG_TU_GOC:
                        nhan = "VERB"
                    nhan_pos[goc] = nhan
                    break
        cac_goc.append(goc)
    return cac_goc, nhan_pos

# 3.6 BỘ NHỚ ĐỆM + DỊCH GOOGLE DÙNG CHUNG (GIẢM TẢI MẠNG CỰC MẠNH)
PHIEN_DICH = requests.Session()  # phiên kết nối dùng chung (keep-alive -> dịch nhanh hơn nhiều)
CACHE_DICH = {}     # cache nghĩa Google theo từ
CACHE_NGHIA = {}    # cache kết quả /nghia/{word}
CACHE_TRA_TU = {}   # cache toàn bộ kết quả /tra-tu
CACHE_AI = {}       # cache kết quả Gemini theo (từ, mode)

# ⛔ CẦU DAO AN TOÀN (circuit breaker): nhớ "Google/MyMemory đang bị chặn" trong 10 phút.
# Vì sao: Google dịch chặn IP máy chủ Render, mỗi lần thử vẫn phải chờ hết timeout → tra 1 từ
# mất tới 10 giây mới trả rỗng. Khi đã biết bị chặn thì đi thẳng sang Gemini cho nhanh.
THOI_DIEM_GOOGLE_LOI = 0.0
THOI_DIEM_MYMEMORY_LOI = 0.0
THOI_GIAN_NGHI = 10 * 60   # 10 phút


def _con_dung_duoc(moc_thoi_diem: float) -> bool:
    return time.time() >= moc_thoi_diem

def dich_mymemory(tu: str) -> str:
    """Dự phòng khi Google dịch lỗi (429/bị chặn/treo mạng): dùng MyMemory — miễn phí, không cần API key.
    CHỈ trả về kết quả KHÔNG rỗng — lần sau vẫn thử Google trước."""
    if not tu:
        return ""
    try:
        r = PHIEN_DICH.get(
            "https://api.mymemory.translated.net/get",
            params={"q": tu, "langpair": "en|vi"},
            timeout=6,
        )
        if r.ok:
            du_lieu = r.json()
            nghia = (du_lieu.get("responseData") or {}).get("translatedText") or ""
            # MyMemory đôi khi trả về đúng nguyên từ tiếng Anh (không phải bản dịch) -> coi như không dịch được
            if nghia.strip().lower() == tu.strip().lower():
                return ""
            return nghia.strip()
    except Exception:
        return ""
    return ""

def dich_google(tu: str) -> str:
    """Dịch 1 từ sang tiếng Việt. CHỈ cache kết quả KHÔNG rỗng — nếu mạng lỗi tạm thời thì lần
    tra sau sẽ THỬ LẠI thay vì trả "" mãi mãi (khắc phục lỗi từ A1/A2 bị kẹt "Đang tải nghĩa").

    Thứ tự nguồn: Google dịch → MyMemory → Gemini.
    Hai nguồn đầu bị chặn IP máy chủ (Render) thì cầu dao tự ngắt 10 phút và đi thẳng Gemini,
    nhờ vậy không còn cảnh mỗi từ phải chờ 5-10 giây rồi vẫn trả nghĩa rỗng.
    """
    global THOI_DIEM_GOOGLE_LOI, THOI_DIEM_MYMEMORY_LOI
    if not tu:
        return ""
    if tu in CACHE_DICH:
        return CACHE_DICH[tu]
    nghia = ""

    # 0) TRÊN MÁY CHỦ (Render): Google/MyMemory đều bị chặn IP → thử GEMINI TRƯỚC.
    #    Trước đây thử Google (chờ 5s) → MyMemory (chờ 6s) mới đến Gemini => mỗi từ mất ~20 giây.
    if LA_TREN_RENDER:
        nghia = _gemini_dich_mot_tu(tu)
        if nghia:
            CACHE_DICH[tu] = nghia
            return nghia

    # 1) Google dịch (nhanh + chuẩn nhất khi KHÔNG bị chặn)
    if _con_dung_duoc(THOI_DIEM_GOOGLE_LOI):
        try:
            r = PHIEN_DICH.get(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": "gtx", "sl": "en", "tl": "vi", "dt": "t", "q": tu},
                timeout=5,
            )
            if r.ok and r.json():
                nghia = "".join(doan[0] for doan in r.json()[0] if doan and doan[0])
            else:
                THOI_DIEM_GOOGLE_LOI = time.time() + THOI_GIAN_NGHI   # 429/bị chặn → ngắt 10 phút
        except Exception:
            THOI_DIEM_GOOGLE_LOI = time.time() + THOI_GIAN_NGHI       # timeout/mạng lỗi → ngắt
            nghia = ""

    # 2) MyMemory (miễn phí, cũng hay bị chặn từ IP datacenter)
    if not nghia and _con_dung_duoc(THOI_DIEM_MYMEMORY_LOI):
        nghia = dich_mymemory(tu)
        if not nghia:
            THOI_DIEM_MYMEMORY_LOI = time.time() + THOI_GIAN_NGHI

    # 3) Gemini — nguồn CHẠY ĐƯỢC từ máy chủ (đã kiểm chứng trên bản deploy)
    if not nghia:
        nghia = _gemini_dich_mot_tu(tu)

    if nghia:
        CACHE_DICH[tu] = nghia
    return nghia

def dich_google_hang_loat(cac_tu) -> dict:
    """Dịch SONG SONG + GỘP NHIỀU TỪ vào 1 request Google (nhiều dòng cách nhau \n).
    ~30 từ chỉ mất 1 request (~0.7s) thay vì 30 request — nhanh gấp nhiều lần.
    Dùng cho /phan-tich-bai-doc và /tu-dien-ho-tro (vá dữ liệu bài cũ).

    Từ nào Google/MyMemory bỏ sót (hay gặp khi máy chủ bị chặn IP) → bù bằng Gemini,
    nhờ vậy nghĩa KHÔNG BAO GIỜ trống trơn nữa.
    """
    global THOI_DIEM_GOOGLE_LOI
    if not cac_tu:
        return {}
    cac_tu = list(dict.fromkeys(cac_tu))  # bỏ trùng, giữ thứ tự
    ket_qua = {}
    cac_me = [cac_tu[i:i + 30] for i in range(0, len(cac_tu), 30)]  # chia mẻ 30 từ / request

    def xu_ly_me(me):
        global THOI_DIEM_GOOGLE_LOI
        ban_dich = {}
        if not _con_dung_duoc(THOI_DIEM_GOOGLE_LOI):   # cầu dao đang ngắt → khỏi tễn 10s chờ
            return ban_dich
        try:
            r = PHIEN_DICH.get(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": "gtx", "sl": "en", "tl": "vi", "dt": "t", "q": "\n".join(me)},
                timeout=10,
            )
            if r.ok and r.json():
                for doan in r.json()[0]:
                    if doan and doan[0] and doan[1]:
                        ban_dich[doan[1].strip().lower()] = doan[0].strip()
            else:
                THOI_DIEM_GOOGLE_LOI = time.time() + THOI_GIAN_NGHI
        except Exception:
            THOI_DIEM_GOOGLE_LOI = time.time() + THOI_GIAN_NGHI
        return ban_dich

    with ThreadPoolExecutor(max_workers=min(4, len(cac_me))) as tram:
        for kq in tram.map(xu_ly_me, cac_me):
            ket_qua.update(kq)

    # 1.5) TRÊN MÁY CHỦ: Google/MyMemory bị chặn IP → bù bằng GEMINI TRƯỚC cho nhanh
    # (thay vì mất 10s chờ Google rồi 6s chờ MyMemory).
    if LA_TREN_RENDER:
        con_thieu_som = [t for t in cac_tu if not ket_qua.get(t)]
        if con_thieu_som:
            ket_qua.update({k: v for k, v in _gemini_dich_hang_loat(con_thieu_som).items() if v})
        for t, n in ket_qua.items():
            if n:
                CACHE_DICH[t] = n
        return ket_qua

    # 2) Từ còn thiếu → MyMemory từng từ (chỉ khi chưa bị đánh dấu chặn)
    con_thieu = [t for t in cac_tu if not ket_qua.get(t)]
    if con_thieu and _con_dung_duoc(THOI_DIEM_MYMEMORY_LOI):
        def dich_1(t):
            return (t, dich_google(t))
        with ThreadPoolExecutor(max_workers=min(8, len(con_thieu))) as tram:
            for t, n in tram.map(dich_1, con_thieu):
                if n:
                    ket_qua[t] = n

    # 3) Vẫn còn thiếu → GEMINI (nguồn chạy được từ máy chủ). Gộp mẻ ở dich_ai.
    con_thieu = [t for t in cac_tu if not ket_qua.get(t)]
    if con_thieu:
        ket_qua.update(_gemini_dich_hang_loat(con_thieu))

    # Đổ vào cache chung — những lần tra 1 từ sau cũng siêu nhanh
    for t, n in ket_qua.items():
        if n:
            CACHE_DICH[t] = n
    return ket_qua

# 4. KHUÔN MẪU DỮ LIỆU NHẬN TỪ WEB
class ArticleRequest(BaseModel):
    text: str

# 5. TRẠM PHÂN TÍCH VÀ DỊCH THUẬT SIÊU TỐC
# ══════════════════════════════════════════════════════════════════════════════
# CHỐNG NỔ RAM KHI BÀI QUÁ DÀI
# Bài 100.000 từ (≈1 cuốn sách) mà đưa vào nlp(ca_bai) MỘT LẦN thì spaCy dựng cấu
# trúc cho TOÀN VĂN → vượt 512MB của Render → service bị kill (502 Bad Gateway +
# email "exceeded its memory limit"), kéo theo cron giám sát cũng báo lỗi.
# Cách chữa: cắt thành từng mẻ ~3.000 từ, xử lý lần lượt → RAM phẳng, không phụ
# thuộc độ dài bài.
# ══════════════════════════════════════════════════════════════════════════════
MAN_TOI_DA = 1500            # số từ mỗi mẻ đưa vào spaCy (đo thực tế: bài 216k từ chỉ ~188MB RAM)
BATCH_SPACY = 2              # số mẻ xử lý song song — nhỏ để RAM phẳng
KY_TU_TOI_DA = 1_500_000     # ≈150.000 từ — vượt mức này trả lỗi rõ ràng thay vì treo/OOM


def chia_van_ban(van_ban: str, moi_man: int = MAN_TOI_DA):
    """Cắt văn bản thành từng mẻ nhỏ, ưu tiên ranh giới câu/đoạn để không cắt vụn ngữ cảnh."""
    man, dem = [], 0
    for cau in re.split(r"(?<=[.!?])\s+|\n+", van_ban or ""):
        if not cau or not cau.strip():
            continue
        so_tu = len(cau.split())
        if so_tu > moi_man:                      # 1 câu/đoạn khổng lồ (sách không xuống dòng)
            if man:
                yield " ".join(man)
                man, dem = [], 0
            tu = cau.split()
            for i in range(0, len(tu), moi_man):
                yield " ".join(tu[i:i + moi_man])
            continue
        man.append(cau)
        dem += so_tu
        if dem >= moi_man:
            yield " ".join(man)
            man, dem = [], 0
    if man:
        yield " ".join(man)


def cac_token(van_ban: str):
    """Duyệt token theo từng mẻ — bộ nhớ KHÔNG phình theo độ dài bài."""
    for man in lay_nlp().pipe(chia_van_ban(van_ban), batch_size=BATCH_SPACY):
        for token in man:
            yield token


@app.post("/phan-tich-bai-doc")
def phan_tich(req: ArticleRequest):
    # Chặn đầu vào phi lý để không bao giờ chạm trần RAM lần nữa
    van_ban = req.text or ""
    if len(van_ban) > KY_TU_TOI_DA:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Bài quá dài ({len(van_ban.split()):,} từ). Hãy chia thành các bài nhỏ hơn "
                f"(dưới ~150.000 từ) rồi nạp lại — máy chủ sẽ phân tích nhanh và không bị quá tải."
            ),
        )
    
    ket_qua = []
    tu_da_loc = set()
    cac_tu_can_dich = set()  # gom các từ cần Google dịch để dịch SONG SONG 1 lượt cho nhanh

    for token in cac_token(van_ban):
        # BỘ LỌC THÉP: Loại bỏ dấu câu, khoảng trắng, số, và TỪ CƠ BẢN (Stop words như by, in, the...)
        if token.is_punct or token.is_space or token.is_digit or token.is_stop:
            continue
        
        # Tự động cắt đuôi lấy gốc từ (vd: "originally" -> "original", "spending" -> "spend")
        tu_goc = token.lemma_.lower()
        
        # Bỏ qua những từ quá ngắn (dưới 3 chữ cái)
        if len(tu_goc) < 3:
            continue
            
        # Cấp độ chuẩn CEFR: ưu tiên bảng CSV (phủ cả A1/A2), thiếu thì dùng level trong full-word.json
        cap_do_hieu_qua = CAP_DO_CSV.get(tu_goc) or (TU_DIEN.get(tu_goc, {}).get("level") or "")

        # Chỉ giữ lại từ vựng thuộc dải B1-C2 (theo CEFR chuẩn — đồng bộ với tooltip)
        if cap_do_hieu_qua in ["B1", "B2", "C1", "C2"] and tu_goc not in tu_da_loc:
            tu_da_loc.add(tu_goc)
            
            du_lieu_tu = TU_DIEN.get(tu_goc)
            if du_lieu_tu:
                nghia_tv = du_lieu_tu["meaning"]
                
                # AUTO-TRANSLATE: Nếu từ điển không có nghĩa, đánh dấu để dịch hàng loạt bên dưới
                if not nghia_tv or nghia_tv == "Đang cập nhật":
                    cac_tu_can_dich.add(tu_goc)
                    nghia_tv = "@@CANDICH@@"

                # Đóng gói kết quả hoàn chỉnh (kèm ví dụ có sẵn từ Oxford)
                ket_qua.append({
                    "word": tu_goc,
                    "level": cap_do_hieu_qua,
                    "ipa": du_lieu_tu["ipa"],
                    "meaning": nghia_tv,
                    "example": du_lieu_tu.get("example", ""),  # Giờ có ví dụ sẵn, không phải để trống
                    "pos": pos_tieng_viet(tu_goc, du_lieu_tu.get("type", ""))  # Từ loại (danh từ/động từ...)
                })
            else:
                # Từ thuộc B1-C2 trong CSV nhưng chưa có trong full-word.json -> dịch nghĩa, ipa/ví dụ để trống
                cac_tu_can_dich.add(tu_goc)
                ket_qua.append({
                    "word": tu_goc,
                    "level": cap_do_hieu_qua,
                    "ipa": "",
                    "meaning": "@@CANDICH@@",
                    "example": "",
                    "pos": pos_tieng_viet(tu_goc)  # Từ loại suy bằng spaCy
                })
            
    # Dịch SONG SONG — CHỈ tối đa 300 từ mỗi lượt. Dịch cả nghìn từ trong 1 request là
    # nguyên nhân request vượt thời gian chờ → frontend bỏ dở → từ kẹt "Đang tra nghĩa".
    # Số còn lại để trống, frontend nạp lười qua /nghia/{word} (có cache).
    if len(cac_tu_can_dich) > 300:
        print(f"ℹ️  Bài lớn: {len(cac_tu_can_dich)} từ cần dịch → dịch trước 300 từ.")
    ban_dich = dich_google_hang_loat(list(cac_tu_can_dich)[:300])
    for r in ket_qua:
        if r["meaning"] == "@@CANDICH@@":
            r["meaning"] = ban_dich.get(r["word"]) or "Không thể dịch tự động."

    # Bảng từ vựng của bài quá dài sẽ phình rất to (tải chậm + phình dữ liệu Supabase).
    # Giữ tối đa 2.500 mục, ưu tiên mục ĐÃ CÓ NGHĨA. Việc TÔ MÀU không phụ thuộc bảng này
    # (tô màu lấy từ /lay-cap-do theo toàn văn) nên tính năng đọc không bị ảnh hưởng.
    if len(ket_qua) > 2500:
        co_nghia = [r for r in ket_qua if r.get("meaning")]
        ket_qua = co_nghia[:2500]

    # Gửi trả về cho Web JavaScript
    return {"tu_vung_quan_trong": ket_qua}
# 6. TRẠM TRA CỨU NHANH (DÀNH CHO TOOLTIP VÀ CLICK CHUỘT)
@app.get("/tra-tu/{word}")
def tra_tu_nhanh(word: str):
    tu_sach = word.strip().lower()
    if not tu_sach:
        return {"word": "", "meaning": "", "ipa": "", "level": "", "example": "", "audio": ""}
    
    # BƯỚC 0: Nếu đã tra từ này rồi -> trả về ngay từ bộ nhớ đệm (0 giây, không gọi mạng)
    if tu_sach in CACHE_TRA_TU:
        return CACHE_TRA_TU[tu_sach]
    
    # 🛠️ GỌT ĐUÔI TỪ THÔNG MINH BẰNG SPACY (vd: descendants -> descendant)
    doc = lay_nlp()(tu_sach)
    tu_goc = doc[0].lemma_.lower() if len(doc) > 0 else tu_sach
    
    # Ưu tiên 1: Lấy trong RAM (từ điển B1-C2) — có IPA, ví dụ, audio sẵn.
    # ⚡ KHÔNG chặn người dùng chờ Google dịch: nghĩa (thường là "Đang cập nhật") sẽ được
    # front-end nạp RIÊNG qua /nghia/{word} — nên IPA + ví dụ hiện ra TỨC THÌ.
    du_lieu_tu = TU_DIEN.get(tu_goc) or TU_DIEN.get(tu_sach)
    if du_lieu_tu:
        nghia_goc = du_lieu_tu["meaning"]
        if not nghia_goc or nghia_goc == "Đang cập nhật":
            nghia_goc = ""
        ket_qua = {
            "word": tu_goc, 
            "meaning": nghia_goc,
            "ipa": du_lieu_tu["ipa"],
            "level": cap_do_cuoi_cung(tu_goc) or du_lieu_tu["level"],
            "example": du_lieu_tu.get("example", ""),
            "audio": du_lieu_tu.get("audio", ""),
            "pos": pos_tieng_viet(tu_goc, du_lieu_tu.get("type", ""))  # Từ loại (danh từ/động từ...)
        }
        CACHE_TRA_TU[tu_sach] = ket_qua
        return ket_qua
        
    # Ưu tiên 2: Từ ngoài từ điển (vd: A1/A2 không nằm trong full-word.json)
    # -> TRẢ NGAY cấp độ chuẩn CEFR từ CSV, KHÔNG gọi API ngoài (từng gây chậm tới 4s/lần
    #    và là nguyên nhân "rất lâu mới có nghĩa" ở các từ A1/A2). Nghĩa do /nghia nạp NỀN.
    cap_do = CAP_DO_CSV.get(tu_sach) or CAP_DO_CSV.get(tu_goc) or ""
    ket_qua = {
        "word": tu_sach,
        "meaning": "",   # nghĩa lấy RIÊNG qua /nghia/{word} — không chặn hiển thị
        "ipa": "",
        "level": cap_do,
        "example": "",
        "audio": "",
        "pos": pos_tieng_viet(tu_goc)  # Từ loại suy bằng spaCy
    }
    CACHE_TRA_TU[tu_sach] = ket_qua
    return ket_qua

# 6.2 TRẠM LẤY NGHĨA RIÊNG (KHÔNG CHẶN /tra-tu) — BẢNG CHI TIẾT NẠP NGHĨA SAU KHI CÓ IPA + VÍ DỤ
@app.get("/nghia/{word}")
def lay_nghia(word: str):
    tu = word.strip().lower()
    if not tu:
        return {"word": "", "meaning": ""}
    if tu in CACHE_NGHIA:
        return {"word": tu, "meaning": CACHE_NGHIA[tu]}
    # Gọt gốc từ (houses -> house) để dịch chuẩn và trúng cache nhiều hơn
    doc = lay_nlp()(tu)
    tu_goc = doc[0].lemma_.lower() if len(doc) > 0 else tu
    nghia = dich_google(tu_goc)
    if nghia:
        CACHE_NGHIA[tu] = nghia   # CHỈ cache khi có nghĩa — mạng lỗi thì lần sau thử lại
    return {"word": tu, "meaning": nghia}

# 6.3 TRẠM NẠP CẤP ĐỘ CEFR HÀNG LOẠT (CHO CẢ BÀI ĐỌC) — ĐỂ TÔ MÀU CHÍNH XÁC KỂ CẢ TỪ B1-C2 CHƯA CÓ TRONG DANH SÁCH CŨ
class CapDoRequest(BaseModel):
    words: list[str]

@app.post("/lay-cap-do")
def lay_cap_do(req: CapDoRequest):
    cac_tu = [w.strip().lower() for w in req.words if w.strip()]
    if not cac_tu:
        return {"levels": {}, "lemmas": {}}
    # Lemmatize theo TỪNG từ (khớp theo khoảng ký tự) — từ có nháy đơn/gạch nối vd "it's",
    # "world's", "built-in" bị spaCy tách thành nhiều token nhưng KHÔNG còn làm lệch mọi từ
    # phía sau (bug khiến temperature nhận lemma "habitation" → tô C2 sai + nghĩa sai).
    tu_goc_list, nhan_pos = lemmatize_va_pos(cac_tu)   # 1 lần spaCy cho cả bài (nhanh gấp ~100 lần)
    levels = {}
    lemmas = {}   # bản đồ dạng-trong-bài -> gốc từ chuẩn (vd "leavened" -> "leaven", "wealthier" -> "wealthy")
    # để front-end khớp BIẾN THỂ PHI HÌNH THÁI với từ trong bảng phân tích (không phụ thuộc CSV
    # có chứa đúng dạng biến thể đó hay không).
    pos = {}   # dạng-trong-bài -> từ loại tiếng Việt (để tooltip hover từ nào cũng hiện NGAY)
    for i, w in enumerate(cac_tu):
        tu_goc = tu_goc_list[i] if i < len(tu_goc_list) else w
        levels[w] = CAP_DO_CSV.get(tu_goc) or (TU_DIEN.get(tu_goc, {}).get("level") or "")
        if tu_goc and tu_goc != w:
            lemmas[w] = tu_goc
        pos[w] = pos_tieng_viet(tu_goc, TU_DIEN.get(tu_goc, {}).get("type", ""), nhan_pos.get(tu_goc, ""))
    return {"levels": levels, "lemmas": lemmas, "pos": pos}

# 6.4 TRẠM VÁ DỮ LIỆU BÀI CŨ (TRA ĐỒNG LOẠT CHO CẢ BÀI ĐỌC)
# - Từ điển tĩnh: IPA, ví dụ, audio
# - Bảng CEFR: cấp độ chuẩn
# - Google dịch GỘP MẺ (nhiều từ / 1 request): nghĩa tiếng Việt còn thiếu
# Front-end gọi khi MỞ bài (cũ lẫn mới), rồi LƯU NGƯỢC Supabase để bài cũ sửa VĨNH VIỄN.
class TuDienHoTroRequest(BaseModel):
    words: list[str]

@app.post("/tu-dien-ho-tro")
def tu_dien_ho_tro(req: TuDienHoTroRequest):
    cac_tu = []
    for w in req.words or []:
        w = (w or "").strip().lower()
        if w and w not in cac_tu:
            cac_tu.append(w)
    # Mỗi lượt tối đa 400 từ (frontend gửi theo mẻ 60) — tránh request khổng lồ bị timeout
    cac_tu = cac_tu[:400]
    if not cac_tu:
        return {"results": {}}

    # Lemmatize theo TỪNG từ (khớp theo khoảng ký tự) — từ có nháy đơn/gạch nối vd "it's",
    # "world's", "built-in" bị spaCy tách thành nhiều token nhưng KHÔNG còn làm lệch mọi từ
    # phía sau (bug khiến temperature nhận nghĩa/cấp độ của habitation, difference của cosmic).
    tu_goc_list, nhan_pos = lemmatize_va_pos(cac_tu)   # 1 lần spaCy cho cả bài

    ket_qua = {}
    can_dich = set()
    for i, tu in enumerate(cac_tu):
        tu_goc = tu_goc_list[i] if i < len(tu_goc_list) else tu
        du_lieu_tu = TU_DIEN.get(tu_goc) or TU_DIEN.get(tu)
        level = cap_do_cuoi_cung(tu_goc) or cap_do_cuoi_cung(tu)
        if du_lieu_tu:
            nghia = du_lieu_tu["meaning"]
            if not nghia or nghia == "Đang cập nhật":
                nghia = ""
                can_dich.add(tu_goc)
            ket_qua[tu] = {
                "word": tu_goc,
                "meaning": nghia,
                "ipa": du_lieu_tu["ipa"],
                "level": level,
                "example": du_lieu_tu.get("example", ""),
                "audio": du_lieu_tu.get("audio", ""),
                "pos": pos_tieng_viet(tu_goc, du_lieu_tu.get("type", ""), nhan_pos.get(tu_goc, "")),
            }
        else:
            can_dich.add(tu_goc)
            ket_qua[tu] = {
                "word": tu_goc, "meaning": "", "ipa": "",
                "level": level, "example": "", "audio": "",
                "pos": pos_tieng_viet(tu_goc, nhan_spacy=nhan_pos.get(tu_goc, "")),
            }

    # Dịch GỘP MẺ nghĩa còn thiếu — tối đa 250 từ/lượt; từ nào chưa kịp thì để trống,
    # lượt sau (hoặc /nghia) sẽ vá tiếp. Không bao giờ để 1 request phải dịch cả nghìn từ.
    ban_dich = dich_google_hang_loat(sorted(can_dich)[:250])
    for tu, kq in ket_qua.items():
        if not kq["meaning"]:
            kq["meaning"] = ban_dich.get(kq["word"]) or ban_dich.get(tu) or ""

    return {"results": ket_qua}

# 6.5 TRẠM AI GEMINI — API KEY ĐƯỢC GIẤU KÍN TRONG BACKEND (KHÔNG LỘ RA TRÌNH DUYỆT)
# Mẹo bảo mật: Khi public, đặt biến môi trường GEMINI_API_KEY trên server, Python sẽ ưu tiên đọc nó.
# 🔐 KHÔNG BAO GIỜ viết key cứng vào code: vừa mất an toàn, vừa bị GitHub chặn push.
# Key lấy theo thứ tự: file .env (khi chạy ở máy) → biến môi trường (khi chạy trên server).
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
if not GEMINI_API_KEY:
    print("⚠️  Chưa có GEMINI_API_KEY — tính năng AI sẽ tạm không hoạt động.")
    print("   • Chạy ở máy : tạo file python_backend/.env với dòng GEMINI_API_KEY=...")
    print("   • Trên server: thêm biến môi trường GEMINI_API_KEY (Render → Environment).")
# Model mới nhất hợp lệ cho tài khoản này — gemini-flash-latest/gemini-2.5-flash đã bị Google
# "no longer available to new users" (404) nên không thể dùng; gemini-3.6-flash trả lời OK.
GEMINI_MODEL = "gemini-3.6-flash"


def trich_van_ban(phien_ban: dict) -> str:
    """Lấy text từ phản hồi Gemini. Model 3.x có thể chèn part 'thought' (KHÔNG có khóa
    'text') vào TRƯỚC part nội dung — nên phải tìm part ĐẦU TIÊN có text thay vì mù quáng
    lấy parts[0], nếu không json.loads() sẽ lỗi và endpoint trả rỗng."""
    try:
        for p in phien_ban["candidates"][0]["content"]["parts"]:
            if "text" in p and p["text"]:
                return p["text"]
    except Exception:
        pass
    return ""


class AiTuRequest(BaseModel):
    word: str
    mode: str = "day_du"  # "day_du" (đủ cả 3) | "nghia" (chỉ nghĩa) | "vi_du" (chỉ ví dụ)

@app.post("/ai-tra-tu")
def ai_tra_tu(req: AiTuRequest):
    tu = req.word.strip()
    if not tu:
        return {"error": "Từ rỗng."}

    # BỘ NHỚ ĐỆM: cùng từ + cùng chế độ -> không gọi Gemini lần 2 (cực nhanh)
    khoa_cache = (tu.lower(), req.mode)
    if khoa_cache in CACHE_AI:
        return CACHE_AI[khoa_cache]

    if req.mode == "nghia":
        yeu_cau = '{"ipa": "phiên âm", "meaning": "nghĩa tiếng Việt ngắn"}'
    elif req.mode == "vi_du":
        yeu_cau = '{"ipa": "phiên âm", "example": "1 câu ví dụ tiếng Anh chứa từ này"}'
    else:
        yeu_cau = '{"ipa": "phiên âm", "meaning": "nghĩa tiếng Việt ngắn", "example": "1 câu ví dụ tiếng Anh chứa từ này"}'

    prompt = f'Tra từ tiếng Anh: "{tu}". Trả về ĐÚNG 1 cục JSON duy nhất, không giải thích, không dùng markdown: {yeu_cau}'

    try:
        # Dùng chung bộ gọi Gemini có TỰ THỬ LẠI + ĐỔI MODEL khi gặp 503 "high demand"
        van_ban = _goi_gemini_text(prompt, timeout=14)
        if not van_ban:
            raise RuntimeError("Gemini đang quá tải (503) — thử lại sau ít giây")
        van_ban = re.sub(r"```json|```", "", van_ban).strip()
        du_lieu = json.loads(van_ban)
        ket_qua = {
            "word": tu,
            "ipa": (du_lieu.get("ipa", "") or "").strip("/"),
            "meaning": du_lieu.get("meaning", ""),
            "example": du_lieu.get("example", "")
        }
    except Exception as e:
        ket_qua = {"word": tu, "ipa": "", "meaning": "", "example": "", "error": str(e)}

    CACHE_AI[khoa_cache] = ket_qua
    return ket_qua


# ============================================================
# 🔎 CHẨN ĐOÁN GEMINI (tạm thời) — đo thời gian + xem Gemini trả gì
# ============================================================
class ThuGeminiRequest(BaseModel):
    words: list[str] = []
    che_do: str = "thuong"   # "thuong" | "tat_suy_nghi" | "ngan"
    model: str = ""          # để trống = GEMINI_MODEL


@app.post("/debug-gemini")
def debug_gemini(req: ThuGeminiRequest):
    # Chỉ bật khi đặt biến môi trường CHO_PHEP_CHAN_DOAN=1 (tránh bị người lạ lợi dụng đốt quota)
    if os.environ.get("CHO_PHEP_CHAN_DOAN") != "1":
        return JSONResponse({"loi": "đã tắt"}, status_code=404)
    ds_tu = json.dumps(req.words, ensure_ascii=False)
    prompt = (
        "Bạn là từ điển Anh–Việt. Dịch nghĩa của từng từ tiếng Anh sau sang tiếng Việt, "
        "mỗi nghĩa NGẮN GỌN (2-6 chữ).\n"
        "Trả về ĐÚNG 1 cục JSON duy nhất, không markdown, dạng {\"từ\": \"nghĩa\"}.\n"
        f"Các từ: {ds_tu}"
    )
    than = {"contents": [{"parts": [{"text": prompt}]}]}
    if req.che_do == "tat_suy_nghi":
        than["generationConfig"] = {"thinkingConfig": {"thinkingBudget": 0}}
    elif req.che_do == "ngan":
        than["generationConfig"] = {"maxOutputTokens": 400, "temperature": 0}
    t0 = time.time()
    try:
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{req.model or GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}",
            json=than, timeout=25,
        )
        giay = round(time.time() - t0, 2)
        if not r.ok:
            return {"giay": giay, "http": r.status_code, "loi": r.text[:300]}
        van_ban = trich_van_ban(r.json())
        return {"giay": giay, "http": r.status_code, "do_dai": len(van_ban), "text": van_ban[:600]}
    except Exception as e:
        return {"giay": round(time.time() - t0, 2), "loi": str(e)}

# 6.6 TRẠM HỌ TỪ (WORD FAMILY) — 100% OFFLINE, CHỈ TRA TỪ FILE TĨNH (KHÔNG CẦN MẠNG/GEMINI)
@app.get("/word-family/{word}")
def tra_ho_tu(word: str):
    """Trả về các biến thể cùng gốc của 1 từ (vd succeed: success/succeed/successful/successfully).
    Tra từ file tĩnh word-families.json (siêu nhanh); từ ngoài file trả [] NGAY — không bao giờ gọi Gemini."""
    tu = word.strip().lower()
    if not tu:
        return {"word": "", "family": []}
    if tu in CACHE_HO_TU:
        return CACHE_HO_TU[tu]

    # 1) Tìm trong file tĩnh — tra chính xác trước, rồi tra theo GỐC TỪ (lemma)
    gia_dinh = HO_TU.get(tu)
    tu_goc = tu
    if gia_dinh is None:
        doc = lay_nlp()(tu)
        tu_goc = doc[0].lemma_.lower() if len(doc) > 0 else tu
        gia_dinh = HO_TU.get(tu_goc)
    if gia_dinh:
        ket_qua = {"word": tu, "family": gia_dinh}
    elif tu in KHONG_CO_HO_TU or tu_goc in KHONG_CO_HO_TU:
        # 2) Đã xác nhận từ này KHÔNG có họ từ → trả [] ngay, không gọi Gemini (nhanh như file tĩnh)
        ket_qua = {"word": tu, "family": []}
    else:
        # 3) Chạy 100% OFFLINE: từ ngoài 2 file tĩnh thì trả [] NGAY — không bao giờ gọi Gemini.
        # (Trước đây từng treo 4-8 giây + phụ thuộc mạng/Google quota; giờ tra cực nhanh, ổn định.)
        ket_qua = {"word": tu, "family": []}
    CACHE_HO_TU[tu] = ket_qua
    return ket_qua


# 6.7 TRẠM NHẬN DIỆN CỤM TỪ / THÀNH NGỮ TRONG BÀI ĐỌC — 100% OFFLINE, TRA FILE TĨNH CỰC NHANH
class CumTuRequest(BaseModel):
    text: str = ""


def tim_cum_tu_loi(van_ban: str):
    """Quét văn bản, trả các cụm từ/thành ngữ/quán ngữ nằm trong cum_tu_tieng_anh.json.
    - Khớp NHIỀU TỪ liên tiếp (giữa các từ chỉ được là khoảng trắng, không vượt dấu câu).
    - Có ranh giới từ (word boundary) để không khớp nhầm vào giữa từ khác.
    - Cụm dài khớp trước; cụm ngắn rơi vào giữa cụm dài đã nhận sẽ không bị đếm trùng."""
    if not van_ban or not van_ban.strip():
        return []
    thap = van_ban.lower()
    cac_khoang_da_nhan = []  # các đoạn [đầu, cuối] đã do cụm DÀI HƠN chiếm
    ket_qua = []

    def giao_nhau(a, b):
        return not (b[0] >= a[1] or a[0] >= b[1])

    for e in CUM_TU_TIENG_ANH:
        tu = (e.get("p") or "").strip()
        if not tu:
            continue
        cac_tu = tu.split()
        mau = r"\b" + r"\s+".join(re.escape(t) for t in cac_tu) + r"\b"
        dem = 0
        for m in re.finditer(mau, thap):
            if any(giao_nhau((m.start(), m.end()), khoang) for khoang in cac_khoang_da_nhan):
                continue
            dem += 1
            cac_khoang_da_nhan.append((m.start(), m.end()))
        if dem:
            ket_qua.append({
                "cum_tu": tu,
                "loai": e.get("t", ""),
                "nghia": e.get("m", ""),
                "so_lan": dem,
            })
    return ket_qua


@app.post("/tim-cum-tu")
def tim_cum_tu(req: CumTuRequest):
    """Trả danh sách cụm từ/thành ngữ xuất hiện trong văn bản gửi lên (kèm số lần xuất hiện)."""
    return {"cum_tu": tim_cum_tu_loi((req.text or "").strip())}


# 7. TRẠM ĐỌC FILE, ẢNH OCR VÀ DỌN RÁC THÔNG MINH
@app.post("/doc-tai-lieu")
def doc_tai_lieu(file: UploadFile = File(...)):
    noi_dung_file = file.file.read()
    van_ban_tho = ""
    so_trang_bi_cat = 0

    # 🛡️ PHANH CHỐNG NỔ RAM: gói Free chỉ có 512MB, file/video quá lớn là bị Render giết ngay
    if len(noi_dung_file) > 25 * 1024 * 1024:
        return {"error": "File quá lớn (giới hạn 25MB). Bạn chia nhỏ file rồi tải lại giúp mình nhé!"}
    # file.filename có thể là None (theo kiểu FastAPI) -> phải bảo vệ trước khi gọi .lower()
    filename = (file.filename or "").lower()
    
    try:
        # 1. NẾU LÀ FILE PDF
        if filename.endswith(".pdf"):
            doc = pymupdf.open(stream=noi_dung_file, filetype="pdf")
            # 🛡️ Tối đa 80 trang: PDF vài trăm trang sẽ làm app hết RAM và bị Render giết
            cac_trang = [str(page.get_text()) for _, page in zip(range(80), doc)]
            so_trang_bi_cat = max(0, len(doc) - len(cac_trang))
            doc.close()

            # --- XÓA HEADER PDF LẶP Ở ĐẦU MỖI TRANG (xử lý TỪNG TRANG, an toàn tuyệt đối) ---
            # Nhiều file PDF bài IELTS lặp TÊN BÀI ở đầu mỗi trang (vd "Andrea Palladio. Italian
            # architect"). Header này thường KHÔNG có số nên regex "X 2 X" không bắt được, và sau
            # bước gộp dòng nó dính chặt vào văn bản ("...an Andrea Palladio. Italian architect
            # uncompromising exhibition..."). Cách an toàn: dòng ĐẦU TIÊN của trang nào xuất hiện
            # ở ≥ 2 trang thì đó là header trang — xóa nó khỏi đầu mọi trang (kể cả tiêu đề trùng
            # header ở trang 1). Không bao giờ đụng dòng đầu dạng nhãn đoạn "A." hoặc số trang.
            dong_dau_cac_trang = []
            for t in cac_trang:
                for d in t.split("\n"):
                    d = d.strip()
                    if not d:
                        continue
                    # Dòng đầu là nhãn đoạn ("A. ...") hoặc số trang -> trang này không có header
                    if re.match(r"^[A-J][.\s]", d) or d.isdigit():
                        break
                    dong_dau_cac_trang.append(d.lower())
                    break
            header_lap = {d for d, dem in Counter(dong_dau_cac_trang).items()
                          if dem >= 2 and len(d) <= 60}
            if header_lap:
                for i, t in enumerate(cac_trang):
                    cac_dong = t.split("\n")
                    while cac_dong and cac_dong[0].strip().lower() in header_lap:
                        cac_dong.pop(0)
                    cac_trang[i] = "\n".join(cac_dong)

            # --- NỐI CÁC TRANG THÔNG MINH ---
            # Nếu cuối trang trước kết thúc GIỮA CÂU (không có dấu câu kết thúc) thì nối liền với
            # trang sau (vd "This is an" ở cuối trang 1 + "uncompromising exhibition..." ở đầu trang
            # 2 phải thành 1 câu duy nhất sau bước gộp dòng). Nếu kết thúc bằng dấu câu (hết câu/hết
            # đoạn) thì chèn dòng trống ngăn cách đoạn — tuyệt đối không gộp 2 đoạn văn khác nhau.
            van_ban_tho = ""
            for t in cac_trang:
                t = t.strip("\n")
                if not t:
                    continue
                if van_ban_tho:
                    dong_cuoi_trang_truoc = van_ban_tho.rstrip()
                    if dong_cuoi_trang_truoc and re.search(r'[.!?"”’]\s*$', dong_cuoi_trang_truoc):
                        van_ban_tho += "\n\n"   # hết câu -> tách đoạn
                    else:
                        van_ban_tho += "\n"      # câu đứt giữa 2 trang -> nối liền (bước gộp dòng sẽ ghép)
                van_ban_tho += t
            
        # 2. NẾU LÀ FILE TEXT
        elif filename.endswith(".txt"):
            van_ban_tho = noi_dung_file.decode("utf-8")
            
        # 3. NẾU LÀ HÌNH ẢNH (KÍCH HOẠT MẮT THẦN OCR)
        elif filename.endswith((".png", ".jpg", ".jpeg")):
            # Chuyển đổi dữ liệu ảnh thô thành mảng ma trận cho OpenCV
            nparr = np.frombuffer(noi_dung_file, np.uint8)
            img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
            
            # imdecode có thể trả về None (ảnh hỏng/không hợp lệ) -> phải kiểm tra trước khi xử lý
            if img is None:
                return {"error": "Không thể đọc ảnh — file có thể bị hỏng hoặc không phải ảnh hợp lệ."}
            
            # --- Tiền xử lý ảnh (Giúp đọc ảnh chụp bị tối/mờ) ---
            # Chuyển ảnh sang dạng Trắng Đen (Grayscale)
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
            # Khử nhiễu và làm sắc nét chữ (Otsu's thresholding)
            _, thresh = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            
            # Ra lệnh cho Tesseract quét và bóc chữ từ ảnh trắng đen đó
            van_ban_tho = pytesseract.image_to_string(thresh, lang='eng')
            
        else:
            return {"error": "Hệ thống hỗ trợ file PDF, TXT và Hình ảnh (PNG/JPG)."}
            
    except Exception as e:
        return {"error": f"Lỗi đọc file/ảnh: {str(e)}"}

    # --- BỘ LỌC DỌN RÁC IELTS ĐẶC TRỊ ---
    van_ban_sach = van_ban_tho

    # Xóa câu hướng dẫn "You should spend about 20 minutes on Questions 14-26, which are based
    # on Reading Passage 1 below." ⚠️ PDF thường NGẮT DÒNG giữa câu này (vd "...Reading \nPassage 1
    # below.") nên trước đây dùng [^\n] không vượt dòng -> KHÔNG xóa được -> chữ "Question 1-13"
    # trong câu này khiến bước cắt câu hỏi ở dưới nuốt nhầm CẢ BÀI ĐỌC. Nay cho \s+ vượt dòng và
    # BUỘC kết thúc bằng "below." (câu hướng dẫn IELTS luôn kết thúc như vậy) nên an toàn tuyệt đối.
    van_ban_sach = re.sub(r'(?is)You should spend about \d+\s+minutes?\s+on\s+Questions?\s+[\d\s\-–]+.*?below\.', '', van_ban_sach)
    # Xóa tiêu đề "Reading Passage 3" / "SECTION 1" — BẮT BUỘC có số, để từ "passage" viết
    # thường trong câu (vd "this passage describes...") không bao giờ bị xóa mất.
    van_ban_sach = re.sub(r'(?i)\b(?:SECTION|READING\s+PASSAGE|PASSAGE)\s*\d+\b', '', van_ban_sach)

    # Cắt phần CÂU HỎI ở cuối bài — nhưng CHỈ khi "Questions 8-13" đứng ĐẦU DÒNG. Trước đây tìm
    # \bQuestions? bừa ở GIỮA văn bản nên khớp nhầm "Question 1-13" trong câu hướng dẫn ở ĐẦU bài
    # ("...on Question 1-13 which...") rồi CẮT SẠCH cả bài đọc. Câu hỏi IELTS luôn bắt đầu dòng
    # "Questions 8-13" nên anchor ^ ở đầu dòng là an toàn tuyệt đối.
    match = re.search(r'(?im)^\s*Questions?\s+\d+([-\sto]+\d+)?', van_ban_sach)
    if match:
        van_ban_sach = van_ban_sach[:match.start()]

    # Xóa tiêu đề PDF lặp ở ĐẦU bài — CHỈ khi 2 dòng đầu THẬT SỰ là tiêu đề (không phải đoạn văn).
    # Trước đây dùng re.sub() quét TOÀN văn bản: nếu file không có tiêu đề thì dòng đầu tiên của
    # BÀI ĐỌC (vd "A The device...") bị hiểu nhầm là tiêu đề và bị XÓA MẤT — mất nguyên đoạn A.
    def la_tieu_de_pdf(dong):
        dong = dong.strip()
        if not dong or len(dong) > 80:
            return False
        if re.match(r'^[A-J]\b', dong):   # "A The device..." là đoạn văn có nhãn, không phải tiêu đề
            return False
        if re.search(r'[.!?]["”’]?\s*$', dong):  # kết thúc bằng dấu câu -> là câu văn
            return False
        return True

    # Header PDF lặp trong CÙNG 1 dòng dạng "Tiêu đề 2 Tiêu đề" — chắc chắn là header, xóa luôn
    # (kể cả khi dòng kế tiếp là đoạn A của bài đọc). Chỉ áp dụng cho TOÀN DÒNG khớp "X N X" nên
    # tuyệt đối không ăn nhầm chữ của đoạn văn.
    van_ban_sach = re.sub(r'(?im)^\s*(.{8,}?)\s+\d+\s+\1\s*$', '', van_ban_sach)

    lines = [line.strip() for line in van_ban_sach.split('\n') if len(line.strip()) > 5]
    if len(lines) >= 2 and la_tieu_de_pdf(lines[0]) and la_tieu_de_pdf(lines[1]):
        title_1 = re.escape(lines[0])
        title_2 = re.escape(lines[1])
        # Chỉ xóa ở ĐẦU văn bản (^), không xóa tràn toàn bài — tránh ăn nhầm chữ trùng tên trong đoạn
        van_ban_sach = re.sub(fr'^\s*{title_1}(\s+\d+)?\b', '', van_ban_sach, flags=re.IGNORECASE)
        van_ban_sach = re.sub(fr'^\s*{title_2}(\s+\d+)?\b', '', van_ban_sach, flags=re.IGNORECASE)
        
    # (Đã XÓA bước "bỏ số lẫn giữa chữ" — trước đây nó nuốt mất số liệu THẬT của bài đọc:
    #  "over 70 per cent" -> "over per cent", "in 1998 the" -> "in the", "20 minutes" -> "minutes".
    #  Header PDF lặp dạng "Tiêu đề 2 Tiêu đề" đã được xóa an toàn ở bước dòng "X N X" ở trên,
    #  nên bước này hoàn toàn không cần thiết.)
    
    # Nhãn đoạn A-J đứng đầu dòng riêng: "A\nText..." -> "A. Text..." (tránh mất nhãn khi PDF để
    # nhãn riêng dòng). ⚠️ PHẢI chạy TRƯỚC bước gộp dòng — nếu chạy sau thì "A\nText" đã bị gộp
    # thành "A Text" nên nhãn bị nuốt mất (vd "on A Vicenza is..." thay vì "on\n\nA. Vicenza is...").
    van_ban_sach = re.sub(r"^([A-J])[.\s]*\n(?=[A-Z0-9'\"‘“])", r'\1. ', van_ban_sach, flags=re.M)

    van_ban_sach = re.sub(r'(?<!\n)\n(?!\n)', ' ', van_ban_sach)
    # Nhãn A-J nằm giữa câu: "...text. A Next..." -> "...text.\n\nA. Next..."
    # ⚠️ CHỈ tách khi nhãn đứng SAU DẤU CÂU kết thúc câu (., !, ?) — không bao giờ sau chữ thường/số.
    # Trước đây nhóm bắt chứa [a-z0-9] nên bất kỳ cụm "chữ thường A-J chữ hoa" (vd "in A City",
    # "to A Place", "is A Great") đều bị chèn "\n\n" — làm văn bản nát bấy. Nay chỉ tách sau
    # dấu câu và sau nhãn phải là chữ hoa nên an toàn tuyệt đối với mọi bài đọc.
    van_ban_sach = re.sub(r'([.!?]["\'”’]?)\s*([A-J])\s*\.?\s+(?=[A-Z\'"‘“])', lambda m: m.group(1) + '\n\n' + m.group(2) + '. ', van_ban_sach)
    # Nhãn đoạn bị dính sau tiêu đề/đầu câu KHÔNG có dấu câu (vd "...years on A. Vicenza is..."):
    # tách khi nhãn có dấu chấm "A." và theo sau là chữ hoa. An toàn tuyệt đối — không đụng tới
    # "in A City" (sau A không có dấu chấm), không đụng "section A.1", "Q. A famous...".
    van_ban_sach = re.sub(r'([a-z0-9])\s+([A-J])\.\s+(?=[A-Z\'"‘“])', lambda m: m.group(1) + '\n\n' + m.group(2) + '. ', van_ban_sach)
    
    van_ban_sach = re.sub(r' {2,}', ' ', van_ban_sach)
    van_ban_sach = re.sub(r'\n{3,}', '\n\n', van_ban_sach)

    # ⚠️ BÁO LỖI RÕ RÀNG nếu không đọc được chữ nào — trước đây trả text_sach rỗng làm ô
    # nội dung để trống (chỉ có tiêu đề từ tên file) và web cứ báo "vui lòng nhập nội dung".
    if not van_ban_sach.strip():
        return {"error": "Không đọc được chữ nào từ file — PDF có thể không có lớp chữ (bản scan chỉ là ảnh) hoặc ảnh quá mờ. Hãy thử file có chữ chọn được, ảnh rõ nét hơn, hoặc dán văn bản trực tiếp vào ô."}

    ket_qua = {"text_sach": van_ban_sach.strip()}
    if so_trang_bi_cat:
        ket_qua["canh_bao"] = (
            f"PDF còn {so_trang_bi_cat} trang chưa đọc (giới hạn 80 trang/lần để web không bị quá tải). "
            "Bạn chia nhỏ file rồi tải phần tiếp theo nhé!"
        )
    return ket_qua


# ============================================================
# 🇨🇳 TÍNH NĂNG TIẾNG TRUNG — MÔ-ĐUN RIÊNG BIỆT (KHÔNG ĐỤNG VÀO TIẾNG ANH)
# Tất cả route của bản tiếng Trung đều có tiền tố /cn và nằm trong cn_module.py
# ============================================================
from cn_module import router as cn_router

app.include_router(cn_router, prefix="/cn")


# ============================================================
# 🔒 LỚP BẢO HIỂM: TỰ "GÕ CỬA" CHÍNH MÌNH ĐỂ WEB KHÔNG NGỦ
# ============================================================
# Vì sao cần: Render Free cho app "ngủ đông" sau 15 phút không ai truy cập,
# học viên vào phải chờ ~45 giây. Mỗi lần web tự gọi chính nó thì Render coi như
# "có người truy cập" → app THỨC LIÊN TỤC trong giờ học.
#
# Qua 23h thì NGHỈ GỌI → app được ngủ để tiết kiệm 750 giờ máy/tháng của Render
# Free (chạy 6h-23h ≈ 527 giờ/tháng → an toàn; chạy 24/7 ≈ 744 giờ → dễ vượt hạn).
#
# Chạy ở máy bạn: lớp này TẮT (không gọi đi đâu cả) → hành vi cũ giữ nguyên 100%.
# ============================================================
URL_GIU_THUC = (
    os.environ.get("RENDER_EXTERNAL_URL")       # Render tự cấp biến này khi deploy
    or os.environ.get("URL_GIU_THUC")           # hoặc bạn tự đặt biến này
    or "https://app-luyen-doc.onrender.com"    # địa chỉ web thật của bạn
).strip()

# 🪶 ĐÍCH GÕ CỬA SIÊU NHẸ (chỉ vài chục byte) — dùng cho lớp bảo hiểm chống ngủ VÀ cho cron-job.org.
# Trước đây cron trỏ vào trang chủ (index.html ~200KB) nên cron-job.org báo "output too large".
DICH_GIU_THUC = URL_GIU_THUC.rstrip("/") + "/giu-thuc"

# ============================================================
# 🪶 NHỊP TIM CHO DỊCH VỤ GIÁM SÁT + NHẬT KÝ GỌI CỬA (tự chẩn đoán cron-job.org)
#
# Vì sao cần: nhiều dịch vụ giám sát (cron-job.org, UptimeRobot...) gọi thẳng TRANG CHỦ
# '/' (≈109 KB) → bị báo "output too large". Gặp đúng chúng (hoặc lệnh HEAD) thì app trả
# về {"ok":true} = 12 byte. NGƯỜI DÙNG THẬT MỞ WEB KHÔNG BỊ ẢNH HƯỞNG GÌ.
#
# Nhật ký giúp trả lời câu hỏi "cron-job.org thực sự gọi địa chỉ nào?":
#   mở https://app-luyen-doc.onrender.com/nhat-ky-giu-thuc
# ============================================================
DANH_SACH_GIAM_SAT = (
    "cron-job", "uptimerobot", "pingdom", "betteruptime", "betterstack", "freshping",
    "statuscake", "site24x7", "hetrix", "checkly", "montastic", "updown", "healthchecks",
    "cronitor", "nagios", "zabbix", "datadog", "newrelic", "sematext", "statuspage",
)
NHAT_KY_GIU_THUC = deque(maxlen=40)     # 40 lượt "gọi cửa" gần nhất


def _ghi_nhat_ky(duong_dan, phuong_thuc, ua, ket_qua):
    NHAT_KY_GIU_THUC.append({
        "gio_vn": time.strftime("%H:%M:%S", time.gmtime(time.time() + 7 * 3600)),
        "duong_dan": duong_dan,
        "phuong_thuc": phuong_thuc,
        "trinh_duyet": (ua or "?")[:70],
        "tra_ve": ket_qua,
    })


@app.middleware("http")
async def nhip_tim_cho_giam_sat(request: Request, call_next):
    """Trả nhịp tim 12 byte cho dịch vụ giám sát/Lệnh HEAD; mọi truy cập khác giữ nguyên.
    Đồng thời ghi lại mọi lượt gọi cửa để bạn tự kiểm tra."""
    ua = (request.headers.get("user-agent") or "").lower()
    duong_dan = request.url.path or "/"
    la_giam_sat = any(k in ua for k in DANH_SACH_GIAM_SAT)
    # Trình duyệt thật luôn khai báo AppleWebKit/Chrome/Safari/Firefox. Cron-job.org khai
    # "mozilla/4.0 (compatible; cron-job.org…)" — trước đây bị coi là trình duyệt nên nhận
    # nguyên trang 109KB → cron-job.org báo "Response data too big" rồi TỰ TẮT job.
    la_trinh_duyet = ("mozilla" in ua) and any(
        k in ua for k in ("applewebkit", "chrome", "safari", "firefox", "edg/", "opr/")
    )
    if duong_dan in ("/", "/index.html") and (
        request.method == "HEAD" or la_giam_sat or not la_trinh_duyet
    ):
        _ghi_nhat_ky(duong_dan, request.method, ua, "nhịp tim 12 byte")
        return JSONResponse({"ok": True})
    dap_ung = await call_next(request)
    _ghi_nhat_ky(duong_dan, request.method, ua, f"{dap_ung.headers.get('content-length', '?')} byte")
    return dap_ung
LA_TREN_RENDER = bool(
    os.environ.get("RENDER")
    or os.environ.get("RENDER_EXTERNAL_URL")
    or os.environ.get("URL_GIU_THUC")
)

TRANG_THAI_GIU_THUC = {
    "dang_bat": False,
    "dia_chi": URL_GIU_THUC,
    "dia_chi_goi": DICH_GIU_THUC,   # địa chỉ nhịp tim siêu nhẹ đang được gõ mỗi 10 phút
    "so_lan_goi": 0,
    "lan_goi_cuoi": None,
}


def _tu_goi_cua_giu_thuc():
    """Vòng lặp nền: gõ cửa chính web 10 phút/lần trong khoảng 06h-23h giờ VN."""
    while True:
        try:
            gio_vn = (time.gmtime().tm_hour + 7) % 24      # giờ Việt Nam
            if 6 <= gio_vn < 23:
                requests.get(DICH_GIU_THUC, timeout=30)     # gõ cửa nhịp tim: vài chục byte, KHÔNG tốn Gemini
                TRANG_THAI_GIU_THUC["so_lan_goi"] += 1
                TRANG_THAI_GIU_THUC["lan_goi_cuoi"] = time.strftime(
                    "%H:%M:%S giờ VN", time.gmtime(time.time() + 7 * 3600)
                )
        except Exception:
            pass        # mạng trục trặc thì 10 phút sau thử lại (KHÔNG được làm sập app)
        time.sleep(600)  # 10 phút


if LA_TREN_RENDER:
    TRANG_THAI_GIU_THUC["dang_bat"] = True
    threading.Thread(target=_tu_goi_cua_giu_thuc, daemon=True).start()
    print(f"🔒 Lớp bảo hiểm chống ngủ: BẬT — tự gõ cửa {URL_GIU_THUC} mỗi 10 phút (06h-23h giờ VN)")
else:
    print("ℹ️  Lớp bảo hiểm chống ngủ: TẮT (chỉ bật khi chạy trên Render).")


@app.get("/giu-thuc")
def giu_thuc():
    """🪶 NHỊP TIM SIÊU NHẸ — dùng địa chỉ này cho cron-job.org (hoặc bất kỳ dịch vụ ping nào).

    • Chỉ trả về vài chục byte → cron-job.org KHÔNG còn báo "output too large".
    • Chạm vào là Render thức dậy, nhưng KHÔNG gọi Gemini/Google dịch → KHÔNG tốn tiền.
    • Địa chỉ đầy đủ: https://app-luyen-doc.onrender.com/giu-thuc
    """
    return {
        "ok": True,
        "gio_vn": time.strftime("%H:%M:%S giờ VN", time.gmtime(time.time() + 7 * 3600)),
    }


@app.get("/nhat-ky-giu-thuc")
def nhat_ky_giu_thuc():
    """🔍 Xem 40 lượt "gọi cửa" gần nhất: ai gọi, vào địa chỉ nào, trả về bao nhiêu byte.

    Dùng để kiểm tra cron-job.org THỰC SỰ đang gọi địa chỉ nào: tìm dòng có trinh_duyet
    chứa "cron-job" → xem duong_dan và tra_ve của nó.
    """
    return {
        "huong_dan": "Dong nao co trinh_duyet chua 'cron-job' la luot goi cua cron-job.org — xem duong_dan va tra_ve",
        "gan_nhat": list(reversed(NHAT_KY_GIU_THUC)),
    }


@app.get("/trang-thai-giu-thuc")
def trang_thai_giu_thuc():
    """Mở địa chỉ này trên trình duyệt để xem lớp bảo hiểm có đang chạy hay không."""
    return TRANG_THAI_GIU_THUC


# ============================================================
# 🌐 PHỤC VỤ GIAO DIỆN WEB TRÊN CÙNG TÊN MIỀN (tùy chọn)
# Chỉ kích hoạt khi tồn tại thư mục public/ do Dockerfile tạo lúc deploy.
# Chạy local KHÔNG có public/ => KHÔNG mount => hành vi cũ giữ nguyên 100%.
# ============================================================
try:
    from fastapi.staticfiles import StaticFiles

    _thu_muc_public = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "public")
    if os.path.isdir(_thu_muc_public):
        app.mount("/", StaticFiles(directory=_thu_muc_public, html=True), name="giao-dien")
        print(f"🌐 Đang phục vụ giao diện web tại '/' từ: {os.path.abspath(_thu_muc_public)}")
    else:
        print("ℹ️  Không thấy thư mục public/ — bỏ qua phục vụ giao diện (chạy local dùng Live Server).")
except Exception as _loi_mount:
    print(f"⚠️ Không mount được giao diện tĩnh: {_loi_mount}")


# ============================================================
# 🔥 HÂM NÓNG spaCy CHẠY NỀN (25 giây sau khi web đã sống)
# Vì sao: spaCy được nạp "lười" để web khởi động nhanh (Render Free chỉ 0.1 CPU).
# Nhưng hệ quả là người dùng ĐẦU TIÊN mở bài tiếng Anh phải chờ ~20 giây mới đọc được
# (đúng cảnh "phải chờ khá lâu"). Hâm nóng ngầm sau khi web đã sống thì web vẫn boot nhanh
# mà lúc có người dùng thì mô hình đã sẵn sàng.
# ============================================================
def _ham_nong_spacy():
    try:
        nlp = lay_nlp()
        nlp("This is a warm up sentence.")   # ép spaCy nạp bảng từ loại + tạo cache
        print("🔥 spaCy đã sẵn sàng — đọc bài tiếng Anh không còn phải chờ nạp.")
    except Exception as _loi:
        print(f"⚠️ Không hâm nóng được spaCy: {_loi}")


threading.Timer(25.0, _ham_nong_spacy).start()