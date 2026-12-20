# -*- coding: utf-8 -*-
"""
DỊCH NGHĨA BẰNG GEMINI — "nguồn sống còn" khi Google dịch bị chặn
==================================================================
Vì sao cần file này:
  - translate.googleapis.com (Google dịch) **chặn IP máy chủ** (Render → 429). Đo thực tế
    trên bản deploy: 100% lượt dịch trả rỗng.
  - api.mymemory.translated.net cũng thường bị chặn/giới hạn với IP datacenter.
  → Trước đây mọi nghĩa tiếng Việt đều TRỐNG: rê chuột vào từ chỉ thấy mỗi từ,
    bảng ghi "Chưa tra được nghĩa tự động (Google đang giới hạn)".
  Gemini thì CHẠY ĐƯỢC từ server (đã kiểm chứng: "ubiquitous" → "có mặt ở khắp nơi"),
  nên dùng làm nguồn dịch dự phòng, gộp nhiều từ vào 1 request cho tiết kiệm hạn mức.

Cách dùng:
    from dich_ai import dich_hang_loat
    nghia = dich_hang_loat(["ubiquitous", "resilient"])            # Anh → Việt
    nghia = dich_hang_loat(["学习", "时间"], nguon="zh")            # Trung → Việt
    # -> {"ubiquitous": "có mặt khắp nơi", ...}
"""
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor

import requests

# Đọc cùng biến môi trường với main.py (không import main để tránh vòng lặp import)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash")
URL_GEMINI = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"

# Bộ nhớ đệm: (nguồn, từ) -> nghĩa. CHỈ lưu kết quả KHÁC RỖNG (lỗi mạng thì lần sau thử lại).
_CACHE = {}
_SO_TU_MOI_ME = 40          # Anh: 40 từ / 1 request
_SO_TU_MOI_ME_ZH = 25       # Trung: 25 từ / 1 request (chữ Hán tốn token hơn)


def _goi_gemini(prompt: str, timeout: int = 20) -> str:
    """Gọi Gemini, trả về phần chữ. Lỗi gì cũng trả "" (không bao giờ ném lỗi ra ngoài)."""
    if not GEMINI_API_KEY:
        return ""
    try:
        r = requests.post(
            URL_GEMINI.format(model=GEMINI_MODEL, key=GEMINI_API_KEY),
            json={"contents": [{"parts": [{"text": prompt}]}]},
            timeout=timeout,
        )
        r.raise_for_status()
        for p in r.json()["candidates"][0]["content"]["parts"]:
            # Model 3.x có thể chèn part "thought" (không có khóa "text") trước nội dung
            if p.get("text"):
                return p["text"]
    except Exception:
        return ""
    return ""


def _boc_json(van_ban: str) -> dict:
    """Bóc JSON ra khỏi câu trả lời (Gemini hay bọc ```json ... ``` hoặc thêm lời dẫn)."""
    if not van_ban:
        return {}
    van_ban = re.sub(r"```(?:json)?", "", van_ban).strip()
    dau, cuoi = van_ban.find("{"), van_ban.rfind("}")
    if dau < 0 or cuoi <= dau:
        return {}
    try:
        du_lieu = json.loads(van_ban[dau:cuoi + 1])
    except Exception:
        return {}
    if not isinstance(du_lieu, dict):
        return {}
    return {str(k).strip(): str(v).strip() for k, v in du_lieu.items() if isinstance(v, (str, int, float))}


def dich_hang_loat(cac_tu, nguon: str = "en") -> dict:
    """Dịch nghĩa NHIỀU từ sang tiếng Việt bằng Gemini (gộp mẻ). Trả {từ_thường: nghĩa}.

    nguon: "en" (Anh → Việt) hoặc "zh" (Trung → Việt).
    Không có API key / mạng lỗi → trả {} (nơi gọi tự xử lý tiếp).
    """
    if not cac_tu:
        return {}

    # Chuẩn hoá + bỏ từ đã có trong cache
    can_dich = []
    for t in cac_tu:
        t = (t or "").strip()
        if not t:
            continue
        khoa = t.lower()
        if (_CACHE.get((nguon, khoa)) or "") == "" and khoa not in can_dich:
            can_dich.append(khoa)
    ket_qua = {k: _CACHE[(nguon, k)] for k in can_dich if _CACHE.get((nguon, k))}
    can_dich = [k for k in can_dich if not ket_qua.get(k)]
    if not can_dich:
        return ket_qua

    moi_me = _SO_TU_MOI_ME_ZH if nguon == "zh" else _SO_TU_MOI_ME
    la_trung = nguon == "zh"

    def dich_me(me):
        ds_tu = json.dumps(me, ensure_ascii=False)
        if la_trung:
            prompt = (
                "Bạn là từ điển Trung–Việt. Dịch nghĩa của từng từ tiếng Trung sau sang tiếng Việt, "
                "mỗi nghĩa NGẮN GỌN (2-8 chữ), đúng nghĩa từ điển, không phiên âm, không giải thích.\n"
                "Trả về ĐÚNG 1 cục JSON duy nhất, không markdown, dạng {\"từ\": \"nghĩa\"}.\n"
                f"Các từ: {ds_tu}"
            )
        else:
            prompt = (
                "Bạn là từ điển Anh–Việt. Dịch nghĩa của từng từ tiếng Anh sau sang tiếng Việt, "
                "mỗi nghĩa NGẮN GỌN (2-6 chữ), đúng nghĩa từ điển (không dịch máy móc từng chữ).\n"
                "Trả về ĐÚNG 1 cục JSON duy nhất, không markdown, dạng {\"từ\": \"nghĩa\"}.\n"
                f"Các từ: {ds_tu}"
            )
        return me, _boc_json(_goi_gemini(prompt))

    cac_me = [can_dich[i:i + moi_me] for i in range(0, len(can_dich), moi_me)]
    # Chạy song song tối đa 3 mẻ: 1 bài ~100 từ vẫn xong trong ~10 giây, không vượt timeout của web
    with ThreadPoolExecutor(max_workers=min(3, len(cac_me))) as tram:
        ket_qua_me = list(tram.map(dich_me, cac_me))

    for me, ban_dich in ket_qua_me:
        for tu in me:
            nghia = (ban_dich.get(tu) or ban_dich.get(tu.capitalize()) or "").strip()
            if nghia:
                # Bỏ dấu ngoặc kép thừa và phần giải thích dài dòng nếu model lỡ thêm
                nghia = nghia.strip('"\'').strip()
                _CACHE[(nguon, tu)] = nghia
                ket_qua[tu] = nghia
    return ket_qua


def dich_mot_tu(tu: str, nguon: str = "en") -> str:
    """Dịch 1 từ (dùng chung cơ chế cache/mẻ với dich_hang_loat)."""
    tu = (tu or "").strip().lower()
    if not tu:
        return ""
    return dich_hang_loat([tu], nguon=nguon).get(tu, "")
