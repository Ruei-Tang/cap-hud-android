import asyncio
import glob
import hashlib
import json
import os
import random
import re
import shutil
import sqlite3
import zipfile

# 1. 最優先綁定 SSL 憑證（確保 Android 上 edge-tts HTTPS 連線正常）
try:
    import certifi
    os.environ["SSL_CERT_FILE"] = certifi.where()
    os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()
except Exception:
    pass

import flet as ft

try:
    import flet_audio as fta
except Exception:
    fta = None

try:
    import edge_tts
except Exception:
    edge_tts = None


# --- 儲存目錄定位（相容 Android Flet 沙盒與本機桌面測試） ---
def get_app_storage_dir():
    for env_key in ("FLET_APP_STORAGE_DATA", "ANDROID_PRIVATE"):
        val = os.environ.get(env_key)
        if val:
            os.makedirs(val, exist_ok=True)
            return val
    base = os.path.dirname(os.path.abspath(__file__))
    local_dir = os.path.join(base, "local_storage")
    os.makedirs(local_dir, exist_ok=True)
    return local_dir


def get_audio_cache_dir():
    tmp = os.environ.get("FLET_APP_STORAGE_TEMP") or get_app_storage_dir()
    cdir = os.path.join(tmp, "cap_audio_cache")
    os.makedirs(cdir, exist_ok=True)
    return cdir


APP_STORAGE = get_app_storage_dir()
DEFAULT_INTERNAL_DATA = os.path.join(APP_STORAGE, "cap_data")
os.makedirs(DEFAULT_INTERNAL_DATA, exist_ok=True)
DB_PATH = os.path.join(APP_STORAGE, "cap_progress.db")
CACHE_DIR = get_audio_cache_dir()

# 手機端常見外部題庫資料夾（使用者直接將 cap_data 放進手機即可自動偵測）
ANDROID_PUBLIC_CANDIDATES = [
    "/storage/emulated/0/cap_data",
    "/storage/emulated/0/Download/cap_data",
    "/storage/emulated/0/Documents/cap_data",
    "/sdcard/cap_data",
    "/sdcard/Download/cap_data",
]

# --- 護眼柔光配色盤 (Eye-Friendly Daylight Study Palette) ---
BG_MAIN = "#F1F5F9"
BG_HEADER = "#0F172A"
BG_PANEL = "#FFFFFF"
BG_SUB = "#F8FAFC"
BG_BTN = "#EFF6FF"
BORDER_DIM = "#CBD5E1"
ACCENT_TEAL = "#0D9488"
ACCENT_BLUE = "#2563EB"
ACCENT_AMBER = "#D97706"
GREEN_OK = "#059669"
GREEN_BG = "#ECFDF5"
RED_ALERT = "#DC2626"
RED_BG = "#FEF2F2"
TEXT_MAIN = "#1E293B"
TEXT_DIM = "#475569"
TEXT_MUTED = "#64748B"

SUBJECT_ORDER = ["國文", "英文", "數學", "社會", "自然"]
SUBJECT_CODE_TO_NAME = {
    "CH": "國文",
    "EN": "英文",
    "ENGLISH": "英文",
    "MATH": "數學",
    "SOC": "社會",
    "SCI": "自然",
}

VOICE_OPTIONS = {
    "曉曉(中英雙語)": "zh-CN-XiaoxiaoNeural",
    "Jenny(美式英文)": "en-US-JennyNeural",
}

CAP_GRADE_CUTOFFS = {
    "CH": {"mode": "count", "total": 42, "cutoffs": [("A++", 40), ("A+", 38), ("A", 36), ("B++", 32), ("B+", 27), ("B", 18), ("C", 0)]},
    "EN": {"mode": "count", "total": 43, "cutoffs": [("A++", 42), ("A+", 40), ("A", 38), ("B++", 34), ("B+", 28), ("B", 16), ("C", 0)]},
    "MATH": {"mode": "math_weighted", "choice_total": 25, "non_choice_max": 6, "cutoffs": [("A++", 93.20), ("A+", 85.70), ("A", 76.20), ("B++", 66.80), ("B+", 54.40), ("B", 38.60), ("C", 0.0)]},
    "SOC": {"mode": "count", "total": 54, "cutoffs": [("A++", 52), ("A+", 50), ("A", 47), ("B++", 41), ("B+", 34), ("B", 21), ("C", 0)]},
    "SCI": {"mode": "count", "total": 50, "cutoffs": [("A++", 48), ("A+", 46), ("A", 43), ("B++", 37), ("B+", 30), ("B", 19), ("C", 0)]},
}


def estimate_cap_level(subject_code, choice_correct, non_choice_score=0):
    cfg = CAP_GRADE_CUTOFFS.get(subject_code)
    if not cfg:
        return "--", ""
    if cfg["mode"] == "math_weighted":
        weighted = (choice_correct / 25.0) * 85.0 + (min(non_choice_score, 6) / 6.0) * 15.0
        for lvl, th in cfg["cutoffs"]:
            if weighted >= th:
                return lvl, f"加權 {weighted:.1f} 分（選擇 {choice_correct}/25＋非選 {non_choice_score}/6）"
        return "C", f"加權 {weighted:.1f} 分"
    for lvl, th in cfg["cutoffs"]:
        if choice_correct >= th:
            return lvl, f"答對 {choice_correct}/{cfg['total']} 題"
    return "C", f"答對 {choice_correct}/{cfg['total']} 題"


class CAPProgressDB:
    def __init__(self, db_path=DB_PATH):
        self.db_path = db_path
        self._init_db()

    def _init_db(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS progress (
                    question_id TEXT PRIMARY KEY,
                    weight REAL DEFAULT 1.0,
                    wrong_count INTEGER DEFAULT 0,
                    correct_count INTEGER DEFAULT 0,
                    bookmarked INTEGER DEFAULT 0,
                    last_correct INTEGER DEFAULT -1,
                    last_score INTEGER DEFAULT -1
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            conn.commit()

    def get_all_settings(self):
        with sqlite3.connect(self.db_path) as conn:
            return {r[0]: r[1] for r in conn.execute("SELECT key, value FROM settings").fetchall()}

    def set_settings(self, mapping):
        if not mapping:
            return
        with sqlite3.connect(self.db_path) as conn:
            conn.executemany(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [(str(k), str(v)) for k, v in mapping.items()],
            )
            conn.commit()

    def set_setting(self, key, value):
        self.set_settings({key: value})

    def get_all_progress(self):
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT question_id, weight, wrong_count, correct_count, bookmarked, last_correct, last_score FROM progress"
            ).fetchall()
            return {
                r[0]: {
                    "weight": r[1],
                    "wrong_count": r[2],
                    "correct_count": r[3],
                    "bookmarked": bool(r[4]),
                    "last_correct": r[5],
                    "last_score": r[6],
                }
                for r in rows
            }

    def get_item_progress(self, qid):
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT weight, wrong_count, correct_count, bookmarked, last_correct, last_score FROM progress WHERE question_id = ?",
                (qid,),
            ).fetchone()
            if not row:
                return {"weight": 1.0, "wrong_count": 0, "correct_count": 0, "bookmarked": False, "last_correct": -1, "last_score": -1}
            return {
                "weight": row[0],
                "wrong_count": row[1],
                "correct_count": row[2],
                "bookmarked": bool(row[3]),
                "last_correct": row[4],
                "last_score": row[5],
            }

    def toggle_bookmark(self, qid):
        cur = self.get_item_progress(qid)
        new_bm = 0 if cur["bookmarked"] else 1
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO progress (question_id, weight, wrong_count, correct_count, bookmarked, last_correct, last_score)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(question_id) DO UPDATE SET bookmarked=excluded.bookmarked
                """,
                (qid, cur["weight"], cur["wrong_count"], cur["correct_count"], new_bm, cur["last_correct"], cur["last_score"]),
            )
            conn.commit()
        return bool(new_bm)

    def update_weight(self, qid, is_correct, score=-1):
        cur = self.get_item_progress(qid)
        w = cur["weight"]
        wrong_cnt = cur["wrong_count"]
        correct_cnt = cur["correct_count"]
        if is_correct:
            new_w = max(1.0, round(w * 0.6, 2))
            correct_cnt += 1
        else:
            new_w = min(50.0, round(w * 2.5 + 2.0, 2))
            wrong_cnt += 1
        last_correct = 1 if is_correct else 0
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO progress (question_id, weight, wrong_count, correct_count, bookmarked, last_correct, last_score)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(question_id) DO UPDATE SET
                    weight=excluded.weight, wrong_count=excluded.wrong_count,
                    correct_count=excluded.correct_count, last_correct=excluded.last_correct,
                    last_score=excluded.last_score
                """,
                (qid, new_w, wrong_cnt, correct_cnt, 1 if cur["bookmarked"] else 0, last_correct, score),
            )
            conn.commit()
        return new_w, wrong_cnt, correct_cnt

    def reset_all(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("DELETE FROM progress")
            conn.commit()


class CAPQuestionBank:
    def __init__(self):
        self.items = []
        self.years = []
        self.subjects = []
        self.data_dirs = []
        self.formula_sheets = {}

    def resolve_image_path(self, filename, source_dir=None):
        if not filename:
            return None
        dirs = []
        if source_dir:
            dirs.extend([source_dir, os.path.join(source_dir, "images")])
        for d in self.data_dirs:
            dirs.extend([d, os.path.join(d, "images")])
        for d in dirs:
            p = os.path.join(d, filename)
            if os.path.isfile(p):
                return p
        return None

    def load_from_folders(self, candidate_dirs):
        self.items = []
        self.data_dirs = []
        self.scan_diagnostics = []
        self.formula_sheets = {}
        seen_exams = set()
        json_files = []

        for d in candidate_dirs:
            if not d:
                continue
            norm_d = normalize_android_path(d)
            found, msg = walk_json_files(norm_d, "_CAP_")
            self.scan_diagnostics.append(msg)
            if found:
                for fp, sdir in found:
                    json_files.append((fp, sdir))
                    if sdir not in self.data_dirs:
                        self.data_dirs.append(sdir)

        for fp, source_dir in json_files:
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    data = json.load(f)
                yr = int(data.get("year", 0))
                sc = str(data.get("subject_code", "CH")).upper()
                sname = data.get("subject_name") or SUBJECT_CODE_TO_NAME.get(sc, sc)
                if (yr, sname) in seen_exams:
                    continue
                seen_exams.add((yr, sname))

                f_img = data.get("formula_sheet_image")
                if f_img:
                    resolved = self.resolve_image_path(f_img, source_dir)
                    if resolved:
                        self.formula_sheets[(yr, sc)] = resolved

                for q in data.get("questions", []):
                    qtype = q.get("question_type", "single_choice")
                    mode = "open_short_answer" if qtype == "hybrid" else "single_choice"
                    raw_imgs = q.get("images") or []
                    if isinstance(raw_imgs, str):
                        raw_imgs = [raw_imgs] if raw_imgs else []
                    img_paths = [p for im in raw_imgs if (p := self.resolve_image_path(im, source_dir))]
                    exp = q.get("explanation") if isinstance(q.get("explanation"), dict) else {}
                    self.items.append({
                        "id": q.get("id") or f"{yr}_CAP_{sc}_{int(q.get('number', 0)):02d}",
                        "year": yr,
                        "subject_code": sc,
                        "subject_name": sname,
                        "number": int(q.get("number", 0)),
                        "display_number": q.get("display_number") or f"第{q.get('number', 0)}題",
                        "section_name": q.get("section") or "一、單題",
                        "sub_subject": q.get("sub_subject") or "",
                        "grade_level": q.get("grade_level") or "國九",
                        "interaction_mode": mode,
                        "max_score": int(q.get("max_score", 3 if mode == "open_short_answer" else 1)),
                        "passage_title": q.get("passage_title") or "",
                        "passage": q.get("passage") or "",
                        "stem": q.get("question") or "",
                        "options": q.get("options") or {},
                        "answer": str(q.get("answer") or "").strip().upper(),
                        "reference_answer": q.get("reference_answer") or "",
                        "scoring_rubric": q.get("scoring_rubric") or "",
                        "image_files": img_paths,
                        "explanation_detail": exp,
                    })
            except Exception:
                continue

        self.years = sorted({x["year"] for x in self.items}, reverse=True)
        rank = {name: i for i, name in enumerate(SUBJECT_ORDER)}
        self.subjects = sorted({x["subject_name"] for x in self.items}, key=lambda s: (rank.get(s, 99), s))
        self.items.sort(key=lambda x: (-x["year"], rank.get(x["subject_name"], 99), x["number"]))
        return len(seen_exams), len(self.items)



def normalize_android_path(path_str):
    """將 Android SAF 路徑（如 /tree/primary:Download/gsat_data）正規化為標準 /storage/emulated/0/... 路徑"""
    if not path_str:
        return ""
    s = path_str.strip()
    if "primary:" in s:
        tail = s.split("primary:", 1)[1].lstrip("/")
        return os.path.join("/storage/emulated/0", tail)
    return s


def walk_json_files(root_dir, pattern_substr, max_depth=3):
    """遞迴掃描資料夾內符合的 JSON 檔案（相容子資料夾分類），同時回傳 (files, status_msg)"""
    found = []
    if not root_dir:
        return found, "空路徑"
    norm_dir = normalize_android_path(root_dir)
    if not os.path.exists(norm_dir):
        return found, f"不存在：{norm_dir}"
    if not os.path.isdir(norm_dir):
        return found, f"非資料夾：{norm_dir}"
    try:
        entries = os.listdir(norm_dir)
    except PermissionError:
        return found, f"🔒 權限被系統阻擋（請開啟「所有檔案存取權」或改用 ZIP 匯入）：{norm_dir}"
    except Exception as e:
        return found, f"讀取錯誤 ({e})：{norm_dir}"

    base_depth = norm_dir.rstrip(os.sep).count(os.sep)
    for cur_root, dirs, files in os.walk(norm_dir):
        cur_depth = cur_root.rstrip(os.sep).count(os.sep) - base_depth
        if cur_depth >= max_depth:
            dirs[:] = []
        for fn in sorted(files):
            if fn.lower().endswith(".json") and pattern_substr.lower() in fn.lower():
                found.append((os.path.join(cur_root, fn), cur_root))
    if not found:
        if len(entries) == 0:
            return found, f"⚠ 資料夾看起來是空的（Android 11+ 若未開啟「所有檔案存取權」會隱藏 JSON 檔！）：{norm_dir}"
        return found, f"⚠ 找到 {len(entries)} 個項目，但沒有 {pattern_substr}*.json：{norm_dir}"
    return found, f"✅ 找到 {len(found)} 份題庫：{norm_dir}"


def import_files_into_dir(file_paths, target_dir):
    """將使用者選擇的 ZIP / JSON / PNG 檔案匯入至指定資料夾"""
    os.makedirs(target_dir, exist_ok=True)
    imported_json = 0
    imported_png = 0
    for fp in file_paths:
        if not fp or not os.path.isfile(fp):
            continue
        low = fp.lower()
        if low.endswith(".zip"):
            with zipfile.ZipFile(fp, "r") as zf:
                for member in zf.namelist():
                    base = os.path.basename(member)
                    if not base or member.endswith("/"):
                        continue
                    if base.lower().endswith(".json") or base.lower().endswith(".png"):
                        dst = os.path.join(target_dir, base)
                        with zf.open(member) as src_f, open(dst, "wb") as dst_f:
                            shutil.copyfileobj(src_f, dst_f)
                        if base.lower().endswith(".json"):
                            imported_json += 1
                        else:
                            imported_png += 1
        elif low.endswith(".json"):
            shutil.copy2(fp, os.path.join(target_dir, os.path.basename(fp)))
            imported_json += 1
        elif low.endswith(".png"):
            shutil.copy2(fp, os.path.join(target_dir, os.path.basename(fp)))
            imported_png += 1
    return imported_json, imported_png


class CAPMobileApp:
    def __init__(self, page: ft.Page):
        self.page = page
        self.page.title = "CAP 國中會考全科目學習終端"
        self.page.bgcolor = BG_MAIN
        self.page.padding = 0
        self.page.theme_mode = ft.ThemeMode.LIGHT

        self.db = CAPProgressDB()
        self.bank = CAPQuestionBank()
        self._saved = self.db.get_all_settings()
        self._is_restoring = True

        # 保持 Service 參照避免被 Flet 回收
        self.file_picker = ft.FilePicker()
        if hasattr(self.page, "services"):
            self.page.services.append(self.file_picker)
        self.audio_player = None

        self.filtered_pool = []
        self.seq_index = 0
        self.random_deck = []
        self.random_index = 0
        self.history = []
        self.short_term_queue = []
        self.last_qid = None
        self.current_item = None
        self.answered_current = False
        self.current_img_idx = 0
        self.session_total = 0
        self.session_correct = 0

        self._build_ui()
        self._restore_preferences()
        self._reload_bank()
        self._is_restoring = False

    def _candidate_dirs(self):
        saved = self._saved.get("data_dir") or ""
        dirs = [saved, DEFAULT_INTERNAL_DATA] + ANDROID_PUBLIC_CANDIDATES
        out = []
        for d in dirs:
            if d and d not in out:
                out.append(d)
        return out

    def _save_preferences(self):
        if self._is_restoring:
            return
        payload = {
            "filter_subject": self.dd_subject.value or "全部科目",
            "filter_year": self.dd_year.value or "全部年度",
            "filter_grade": self.dd_grade.value or "全部年級",
            "filter_order": self.dd_order.value or "隨機抽題",
            "tts_voice": self.dd_voice.value or "曉曉(中英雙語)",
            "tts_auto": self.dd_auto_tts.value or "手動播音",
        }
        if self.current_item:
            payload["last_qid"] = self.current_item["id"]
        self.db.set_settings(payload)

    def _restore_preferences(self):
        s = self._saved
        if s.get("filter_grade") in ("全部年級", "國七", "國八", "國九"):
            self.dd_grade.value = s["filter_grade"]
        if s.get("filter_order") in ("隨機抽題", "依序刷題", "加權抽題", "只刷錯題", "只刷標記⭐"):
            self.dd_order.value = s["filter_order"]
        if s.get("tts_voice") in VOICE_OPTIONS:
            self.dd_voice.value = s["tts_voice"]
        if s.get("tts_auto") in ("手動播音", "自動念題目", "答後念詳解"):
            self.dd_auto_tts.value = s["tts_auto"]

    def _build_ui(self):
        # 頂部狀態列
        self.lbl_session = ft.Text("0/0 (0%)", color="#FBBF24", size=12, weight=ft.FontWeight.BOLD)
        self.lbl_pool = ft.Text("載入中…", color="#34D399", size=12, weight=ft.FontWeight.BOLD)

        header = ft.Container(
            bgcolor=BG_HEADER,
            padding=ft.Padding.symmetric(horizontal=12, vertical=8),
            content=ft.Row(
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                controls=[
                    ft.Text("🎓 CAP 國中會考", color="#FFFFFF", size=15, weight=ft.FontWeight.BOLD),
                    ft.Row(
                        spacing=8,
                        controls=[
                            self.lbl_pool,
                            self.lbl_session,
                            ft.IconButton(ft.Icons.FOLDER_OPEN, icon_color="#38BDF8", tooltip="匯入/指定題庫", on_click=self._open_data_dialog, icon_size=20),
                            ft.IconButton(ft.Icons.EMOJI_EVENTS, icon_color="#FBBF24", tooltip="會考落點換算", on_click=self._open_level_dialog, icon_size=20),
                        ],
                    ),
                ],
            ),
        )

        # 精簡 2 排篩選列（手機/平板皆不擠壓）
        self.dd_subject = ft.Dropdown(label="科目", value="全部科目", options=[ft.dropdown.Option("全部科目")], dense=True, expand=True, on_select=self._on_filter_change)
        self.dd_year = ft.Dropdown(label="年度", value="全部年度", options=[ft.dropdown.Option("全部年度")], dense=True, expand=True, on_select=self._on_filter_change)
        self.dd_grade = ft.Dropdown(
            label="年級", value="全部年級",
            options=[ft.dropdown.Option(x) for x in ("全部年級", "國七", "國八", "國九")],
            dense=True, expand=True, on_select=self._on_filter_change,
        )
        self.dd_order = ft.Dropdown(
            label="出題", value="隨機抽題",
            options=[ft.dropdown.Option(x) for x in ("隨機抽題", "依序刷題", "加權抽題", "只刷錯題", "只刷標記⭐")],
            dense=True, expand=True, on_select=self._on_filter_change,
        )
        self.dd_voice = ft.Dropdown(
            label="語音", value="曉曉(中英雙語)",
            options=[ft.dropdown.Option(x) for x in VOICE_OPTIONS.keys()],
            dense=True, expand=True, on_select=lambda e: self._save_preferences(),
        )
        self.dd_auto_tts = ft.Dropdown(
            label="朗讀", value="手動播音",
            options=[ft.dropdown.Option(x) for x in ("手動播音", "自動念題目", "答後念詳解")],
            dense=True, expand=True, on_select=lambda e: self._save_preferences(),
        )

        filter_bar = ft.Container(
            bgcolor=BG_PANEL,
            border=ft.Border.all(1, BORDER_DIM),
            border_radius=ft.BorderRadius.all(10),
            padding=ft.Padding.symmetric(horizontal=8, vertical=6),
            margin=ft.Margin.symmetric(horizontal=8, vertical=4),
            content=ft.Column(
                spacing=6,
                controls=[
                    ft.Row(spacing=6, controls=[self.dd_subject, self.dd_year, self.dd_grade]),
                    ft.Row(spacing=6, controls=[self.dd_order, self.dd_voice, self.dd_auto_tts]),
                ],
            ),
        )

        # 題目資訊標籤 + 書籤 + 公式表 + 朗讀按鈕列
        self.lbl_meta = ft.Text("尚未載入題庫", color=ACCENT_TEAL, size=13, weight=ft.FontWeight.BOLD, expand=True)
        self.btn_bookmark = ft.IconButton(ft.Icons.STAR_BORDER, icon_color=TEXT_MUTED, tooltip="加入書籤", on_click=self._on_toggle_bookmark, icon_size=22)
        self.btn_formula = ft.Button("📐 公式表", on_click=self._open_formula_dialog, visible=False)
        self.btn_speak = ft.IconButton(ft.Icons.VOLUME_UP, icon_color=ACCENT_TEAL, tooltip="朗讀題目", on_click=self._on_speak_stem, icon_size=22)
        self.btn_stop = ft.IconButton(ft.Icons.STOP_CIRCLE_OUTLINED, icon_color=TEXT_MUTED, tooltip="停止播音", on_click=self._on_stop_audio, icon_size=22)

        meta_row = ft.Row(
            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
            controls=[self.lbl_meta, self.btn_formula, self.btn_speak, self.btn_stop, self.btn_bookmark],
        )

        # 題組文章與原卷圖表卡片
        self.img_view = ft.Image(src="", fit=ft.BoxFit.CONTAIN, height=220, visible=False)
        self.lbl_img_nav = ft.Text("", size=12, color=TEXT_DIM)
        self.img_nav_row = ft.Row(
            visible=False,
            alignment=ft.MainAxisAlignment.CENTER,
            controls=[
                ft.Button("◀ 上一張", on_click=lambda e: self._switch_image(-1)),
                self.lbl_img_nav,
                ft.Button("下一張 ▶", on_click=lambda e: self._switch_image(1)),
                ft.Button("🔍 放大", on_click=self._open_zoom_dialog),
            ],
        )
        self.txt_passage = ft.Text("", size=15, color=TEXT_MAIN, selectable=True)
        self.passage_card = ft.Container(
            visible=False,
            bgcolor=BG_SUB,
            border=ft.Border.all(1, BORDER_DIM),
            border_radius=ft.BorderRadius.all(10),
            padding=ft.Padding.all(12),
            content=ft.Column(spacing=8, controls=[self.img_view, self.img_nav_row, self.txt_passage]),
        )

        # 題幹 + 選項區
        self.txt_stem = ft.Text("", size=16, color=TEXT_MAIN, weight=ft.FontWeight.W_600, selectable=True)
        self.options_col = ft.Column(spacing=8)

        # 回饋與四層詳解區
        self.lbl_feedback = ft.Text("", size=15, weight=ft.FontWeight.BOLD)
        self.exp_col = ft.Column(spacing=6)
        self.feedback_card = ft.Container(
            visible=False,
            bgcolor=BG_PANEL,
            border=ft.Border.all(1, BORDER_DIM),
            border_radius=ft.BorderRadius.all(10),
            padding=ft.Padding.all(12),
            content=ft.Column(
                spacing=8,
                controls=[
                    ft.Row(
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        controls=[
                            self.lbl_feedback,
                            ft.Button("🎓 念詳解", on_click=self._on_speak_explanation),
                        ],
                    ),
                    self.exp_col,
                ],
            ),
        )

        # 主題卡容器（可捲動）
        main_card = ft.Container(
            bgcolor=BG_PANEL,
            border=ft.Border.all(1, BORDER_DIM),
            border_radius=ft.BorderRadius.all(12),
            padding=ft.Padding.all(12),
            margin=ft.Margin.symmetric(horizontal=8, vertical=4),
            content=ft.Column(
                spacing=10,
                controls=[meta_row, self.passage_card, self.txt_stem, self.options_col, self.feedback_card],
            ),
        )

        self.scroll_body = ft.Column(
            expand=True,
            scroll=ft.ScrollMode.AUTO,
            spacing=4,
            controls=[filter_bar, main_card],
        )

        # 底部固定導覽列
        bottom_bar = ft.Container(
            bgcolor=BG_PANEL,
            border=ft.Border.only(top=ft.BorderSide(1, BORDER_DIM)),
            padding=ft.Padding.symmetric(horizontal=12, vertical=8),
            content=ft.Row(
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                controls=[
                    ft.Button("⬅ 上一題", on_click=lambda e: self.prev_question()),
                    ft.Button("🔄 重掃題庫", on_click=lambda e: self._reload_bank(show_toast=True)),
                    ft.Button("下一題 ➔", on_click=lambda e: self.next_question()),
                ],
            ),
        )

        self.page.add(
            ft.SafeArea(
                expand=True,
                content=ft.Column(expand=True, spacing=0, controls=[header, self.scroll_body, bottom_bar]),
            )
        )

    def _snack(self, msg):
        sb = ft.SnackBar(content=ft.Text(msg))
        self.page.overlay.append(sb)
        sb.open = True
        self.page.update()

    def _reload_bank(self, show_toast=False):
        n_exams, n_items = self.bank.load_from_folders(self._candidate_dirs())
        subj_vals = ["全部科目"] + self.bank.subjects
        self.dd_subject.options = [ft.dropdown.Option(x) for x in subj_vals]
        if self._is_restoring and self._saved.get("filter_subject") in subj_vals:
            self.dd_subject.value = self._saved["filter_subject"]
        elif self.dd_subject.value not in subj_vals:
            self.dd_subject.value = "全部科目"

        year_vals = ["全部年度"] + [f"{y}年" for y in self.bank.years]
        self.dd_year.options = [ft.dropdown.Option(x) for x in year_vals]
        if self._is_restoring and self._saved.get("filter_year") in year_vals:
            self.dd_year.value = self._saved["filter_year"]
        elif self.dd_year.value not in year_vals:
            self.dd_year.value = "全部年度"

        if n_items == 0:
            self.lbl_pool.value = "無題庫"
            self.lbl_meta.value = "尚未偵測到 *_CAP_*.json"
            self.txt_stem.value = (
                "請點右上角 📂 圖示，選擇：\n"
                "1. 「匯入題庫 ZIP / JSON / PNG」（免權限，最推薦）\n"
                "2. 或將 cap_data 資料夾放到手機 /Download/cap_data 後按「🔄 重掃題庫」"
            )
            self.passage_card.visible = False
            self.options_col.controls.clear()
            self.feedback_card.visible = False
            self.page.update()
            return

        if show_toast:
            self._snack(f"已載入 {n_exams} 份考卷，共 {n_items} 題！")
        self._apply_filters()

    def _on_filter_change(self, e):
        self._apply_filters()

    def _apply_filters(self):
        subj = self.dd_subject.value or "全部科目"
        yr_str = self.dd_year.value or "全部年度"
        grade = self.dd_grade.value or "全部年級"
        order = self.dd_order.value or "隨機抽題"
        prog_map = self.db.get_all_progress()

        pool = []
        for it in self.bank.items:
            if subj != "全部科目" and it["subject_name"] != subj:
                continue
            if yr_str != "全部年度" and f"{it['year']}年" != yr_str:
                continue
            if grade != "全部年級" and it.get("grade_level") != grade:
                continue
            if order == "只刷錯題":
                p = prog_map.get(it["id"])
                if not p or p["wrong_count"] <= 0:
                    continue
            elif order == "只刷標記⭐":
                p = prog_map.get(it["id"])
                if not p or not p["bookmarked"]:
                    continue
            pool.append(it)

        self.filtered_pool = pool
        self.seq_index = 0
        if self._is_restoring and order in ("依序刷題", "只刷標記⭐"):
            saved_qid = self._saved.get("last_qid")
            if saved_qid:
                for idx, it in enumerate(pool):
                    if it["id"] == saved_qid:
                        self.seq_index = idx
                        break

        self.random_deck = list(pool)
        random.shuffle(self.random_deck)
        self.random_index = 0
        self.short_term_queue.clear()
        self._save_preferences()

        if not pool:
            self.lbl_pool.value = "0 題"
            self.current_item = None
            self.txt_stem.value = "目前篩選條件下沒有題目。"
            self.passage_card.visible = False
            self.options_col.controls.clear()
            self.feedback_card.visible = False
            self.page.update()
            return

        self.lbl_pool.value = f"{len(pool)} 題"
        self.next_question(initial=True)

    def _pick_next_item(self, initial=False):
        order = self.dd_order.value or "隨機抽題"
        if order in ("依序刷題", "只刷標記⭐"):
            if not initial:
                self.seq_index = (self.seq_index + 1) % len(self.filtered_pool)
            return self.filtered_pool[self.seq_index]

        if order == "隨機抽題":
            if not self.random_deck:
                self.random_deck = list(self.filtered_pool)
                random.shuffle(self.random_deck)
                self.random_index = 0
            elif not initial:
                self.random_index += 1
                if self.random_index >= len(self.random_deck):
                    self.random_deck = list(self.filtered_pool)
                    random.shuffle(self.random_deck)
                    if len(self.random_deck) > 1 and self.random_deck[0]["id"] == self.last_qid:
                        self.random_deck.append(self.random_deck.pop(0))
                    self.random_index = 0
            return self.random_deck[self.random_index]

        # 加權抽題 / 只刷錯題
        due = None
        rem = []
        for qid, cd in self.short_term_queue:
            if cd <= 1 and due is None:
                due = qid
            else:
                rem.append((qid, cd - 1))
        self.short_term_queue = rem
        if due:
            for x in self.filtered_pool:
                if x["id"] == due:
                    return x

        prog_map = self.db.get_all_progress()
        cands = [x for x in self.filtered_pool if x["id"] != self.last_qid] or self.filtered_pool
        weights = [prog_map.get(x["id"], {}).get("weight", 1.0) for x in cands]
        return random.choices(cands, weights=weights, k=1)[0]

    def prev_question(self):
        if len(self.history) >= 2:
            self.history.pop()
            self._render_question(self.history[-1], push_history=False)

    def next_question(self, initial=False):
        if not self.filtered_pool:
            return
        self._stop_audio_sync()
        item = self._pick_next_item(initial=initial)
        self._render_question(item, push_history=True)

    def _render_question(self, item, push_history=True):
        self.current_item = item
        self.last_qid = item["id"]
        self.answered_current = False
        self.current_img_idx = 0
        if push_history:
            self.history.append(item)
            if len(self.history) > 80:
                self.history.pop(0)
        if not self._is_restoring:
            self.db.set_setting("last_qid", item["id"])

        prog = self.db.get_item_progress(item["id"])
        self.lbl_meta.value = f"{item['year']}年 {item['subject_name']} · {item['grade_level']} · {item['display_number']} (權重 {prog['weight']:.1f}x)"
        self.btn_bookmark.icon = ft.Icons.STAR if prog["bookmarked"] else ft.Icons.STAR_BORDER
        self.btn_bookmark.icon_color = ACCENT_AMBER if prog["bookmarked"] else TEXT_MUTED
        self.btn_formula.visible = (item["year"], item["subject_code"]) in self.bank.formula_sheets

        # 附圖與文章
        imgs = item.get("image_files") or []
        passage_txt = (item.get("passage_title") + "\n" if item.get("passage_title") else "") + (item.get("passage") or "")
        self.passage_card.visible = bool(imgs or passage_txt.strip())
        self.txt_passage.value = passage_txt.strip()
        self.txt_passage.visible = bool(passage_txt.strip())
        self._update_image_display()

        self.txt_stem.value = item["stem"]
        self.feedback_card.visible = False
        self.exp_col.controls.clear()

        # 選項區
        self.options_col.controls.clear()
        if item["interaction_mode"] == "single_choice":
            for k in sorted(item["options"].keys()):
                txt = item["options"][k]
                btn = ft.Container(
                    bgcolor=BG_BTN,
                    border=ft.Border.all(1, BORDER_DIM),
                    border_radius=ft.BorderRadius.all(10),
                    padding=ft.Padding.symmetric(horizontal=14, vertical=12),
                    ink=True,
                    on_click=lambda e, key=k: self._on_pick_choice(key),
                    content=ft.Text(f"({k})  {txt}", size=15, color=TEXT_MAIN, weight=ft.FontWeight.W_500),
                    data=k,
                )
                self.options_col.controls.append(btn)
        else:
            # 數學非選題：先看詳解與 0-3 分評分規準，再自評給分
            self.options_col.controls.append(
                ft.Button("🔍 檢視官方參考解答與 0–3 分給分規準", on_click=self._on_reveal_nonchoice)
            )

        self.page.update()

        if self.dd_auto_tts.value == "自動念題目":
            self.page.run_task(self._speak_text_async, item["stem"])

    def _update_image_display(self):
        imgs = (self.current_item or {}).get("image_files") or []
        if imgs:
            self.img_view.src = imgs[self.current_img_idx]
            self.img_view.visible = True
            self.img_nav_row.visible = True
            self.lbl_img_nav.value = f"{self.current_img_idx + 1} / {len(imgs)}"
        else:
            self.img_view.visible = False
            self.img_nav_row.visible = False

    def _switch_image(self, delta):
        imgs = (self.current_item or {}).get("image_files") or []
        if not imgs:
            return
        self.current_img_idx = (self.current_img_idx + delta) % len(imgs)
        self._update_image_display()
        self.page.update()

    def _on_pick_choice(self, chosen_key):
        if self.answered_current or not self.current_item:
            return
        self.answered_current = True
        ans = self.current_item["answer"]
        is_ok = chosen_key == ans

        for ctrl in self.options_col.controls:
            k = ctrl.data
            if k == ans:
                ctrl.bgcolor = GREEN_BG
                ctrl.border = ft.Border.all(2, GREEN_OK)
            elif k == chosen_key and not is_ok:
                ctrl.bgcolor = RED_BG
                ctrl.border = ft.Border.all(2, RED_ALERT)

        self._finalize_answer(is_ok, ans)

    def _on_reveal_nonchoice(self, e):
        if not self.current_item:
            return
        self._show_explanation(include_rubric=True)
        self.lbl_feedback.value = "📋 請對照參考解答與給分規準，點選本次自評分數："
        self.lbl_feedback.color = ACCENT_BLUE
        self.options_col.controls.clear()
        score_row = ft.Row(
            wrap=True,
            spacing=8,
            controls=[
                ft.Button(f"{s} 分", on_click=lambda ev, sc=s: self._on_self_score(sc))
                for s in (3, 2, 1, 0)
            ],
        )
        self.options_col.controls.append(score_row)
        self.page.update()

    def _on_self_score(self, score):
        if self.answered_current or not self.current_item:
            return
        self.answered_current = True
        is_ok = score == 3
        self._finalize_answer(is_ok, f"自評 {score}/3 分", score=score)

    def _finalize_answer(self, is_ok, ans_label, score=-1):
        qid = self.current_item["id"]
        new_w, wrong_cnt, _ = self.db.update_weight(qid, is_ok, score=score)
        self.session_total += 1
        if is_ok:
            self.session_correct += 1
        pct = (self.session_correct / self.session_total * 100.0) if self.session_total else 0.0
        self.lbl_session.value = f"{self.session_correct}/{self.session_total} ({pct:.0f}%)"

        if not is_ok:
            self.short_term_queue.append((qid, random.randint(2, 4)))
            self.lbl_feedback.value = f"✖ 答錯！正解：{ans_label}（權重 {new_w:.1f}x）"
            self.lbl_feedback.color = RED_ALERT
        else:
            self.lbl_feedback.value = f"✔ 答對！正解：{ans_label}（權重 {new_w:.1f}x）"
            self.lbl_feedback.color = GREEN_OK

        self._show_explanation(include_rubric=(self.current_item["interaction_mode"] == "open_short_answer"))
        self.page.update()

        if self.dd_auto_tts.value == "答後念詳解":
            self.page.run_task(self._speak_explanation_async)

    def _show_explanation(self, include_rubric=False):
        item = self.current_item
        ed = item.get("explanation_detail") or {}
        self.exp_col.controls.clear()
        if include_rubric:
            if item.get("reference_answer"):
                self.exp_col.controls.append(ft.Text("【完整參考解答】", color=GREEN_OK, weight=ft.FontWeight.BOLD, size=14))
                self.exp_col.controls.append(ft.Text(item["reference_answer"], color=TEXT_MAIN, size=14, selectable=True))
            if item.get("scoring_rubric"):
                self.exp_col.controls.append(ft.Text("【會考 0–3 分給分規準】", color=ACCENT_BLUE, weight=ft.FontWeight.BOLD, size=14))
                self.exp_col.controls.append(ft.Text(str(item["scoring_rubric"]), color=TEXT_MAIN, size=14, selectable=True))

        for title, key, color in [
            ("【核心考點】", "knowledge_point", ACCENT_BLUE),
            ("【解題關鍵】", "key_clue", ACCENT_TEAL),
            ("【誘答選項分析】", "distractor_analysis", ACCENT_AMBER),
            ("【語譯／觀念整理】", "translation", "#6D28D9"),
        ]:
            val = (ed.get(key) or "").strip()
            if val:
                self.exp_col.controls.append(ft.Text(title, color=color, weight=ft.FontWeight.BOLD, size=14))
                self.exp_col.controls.append(ft.Text(val, color=TEXT_MAIN, size=14, selectable=True))
        self.feedback_card.visible = True

    def _on_toggle_bookmark(self, e):
        if not self.current_item:
            return
        bm = self.db.toggle_bookmark(self.current_item["id"])
        self.btn_bookmark.icon = ft.Icons.STAR if bm else ft.Icons.STAR_BORDER
        self.btn_bookmark.icon_color = ACCENT_AMBER if bm else TEXT_MUTED
        self.page.update()

    # --- 語音朗讀 (Edge TTS + flet-audio) ---
    def _stop_audio_sync(self):
        if self.audio_player is not None:
            try:
                self.page.run_task(self.audio_player.pause)
            except Exception:
                pass

    def _on_stop_audio(self, e):
        self._stop_audio_sync()

    def _on_speak_stem(self, e):
        if self.current_item:
            self.page.run_task(self._speak_text_async, self.current_item["stem"])

    def _on_speak_explanation(self, e):
        if self.current_item:
            self.page.run_task(self._speak_explanation_async)

    async def _speak_explanation_async(self):
        if not self.current_item:
            return
        ed = self.current_item.get("explanation_detail") or {}
        parts = [ed.get(k, "").strip() for k in ("knowledge_point", "key_clue", "distractor_analysis", "translation") if ed.get(k, "").strip()]
        if parts:
            await self._speak_text_async("。".join(parts), force_voice="zh-CN-XiaoxiaoNeural")

    async def _speak_text_async(self, text, force_voice=None):
        if not text or edge_tts is None or fta is None:
            return
        clean = re.sub(r"\s+", " ", text).strip()[:1800]
        voice = force_voice or VOICE_OPTIONS.get(self.dd_voice.value, "zh-CN-XiaoxiaoNeural")
        key = hashlib.md5(f"{voice}_{clean}".encode("utf-8")).hexdigest()
        mp3_path = os.path.join(CACHE_DIR, f"{key}.mp3")
        try:
            if not os.path.exists(mp3_path) or os.path.getsize(mp3_path) == 0:
                comm = edge_tts.Communicate(clean, voice, rate="-10%")
                await comm.save(mp3_path)
            if self.audio_player is not None:
                try:
                    await self.audio_player.pause()
                    await self.audio_player.release()
                except Exception:
                    pass
            self.audio_player = fta.Audio(src=mp3_path, autoplay=True)
            self.page.update()
        except Exception:
            pass

    # --- 彈出視窗：放大原圖 / 公式表 / 落點換算 / 題庫匯入與手機路徑設定 ---
    def _open_zoom_dialog(self, e):
        imgs = (self.current_item or {}).get("image_files") or []
        if not imgs:
            return
        dlg = ft.AlertDialog(
            title=ft.Text("高解析原卷圖表"),
            content=ft.InteractiveViewer(content=ft.Image(src=imgs[self.current_img_idx], fit=ft.BoxFit.CONTAIN)),
            actions=[ft.Button("關閉", on_click=lambda ev: self._close_dialog(dlg))],
        )
        self._show_dialog(dlg)

    def _open_formula_dialog(self, e):
        if not self.current_item:
            return
        fpath = self.bank.formula_sheets.get((self.current_item["year"], self.current_item["subject_code"]))
        if not fpath:
            return
        dlg = ft.AlertDialog(
            title=ft.Text(f"{self.current_item['year']}年 數學官方參考公式表"),
            content=ft.InteractiveViewer(content=ft.Image(src=fpath, fit=ft.BoxFit.CONTAIN)),
            actions=[ft.Button("關閉", on_click=lambda ev: self._close_dialog(dlg))],
        )
        self._show_dialog(dlg)

    def _open_level_dialog(self, e):
        prog = self.db.get_all_progress()
        lines = []
        for yr in self.bank.years:
            lines.append(ft.Text(f"── {yr}年國中教育會考 ──", weight=ft.FontWeight.BOLD, color=ACCENT_BLUE))
            for sc, sname in [("CH", "國文"), ("EN", "英文"), ("MATH", "數學"), ("SOC", "社會"), ("SCI", "自然")]:
                sub_items = [x for x in self.bank.items if x["year"] == yr and x["subject_code"] == sc]
                if not sub_items:
                    continue
                c_ok = sum(1 for x in sub_items if x["interaction_mode"] == "single_choice" and prog.get(x["id"], {}).get("last_correct") == 1)
                nc_s = sum(max(0, prog.get(x["id"], {}).get("last_score", 0)) for x in sub_items if x["interaction_mode"] != "single_choice")
                lvl, desc = estimate_cap_level(sc, c_ok, nc_s)
                lines.append(ft.Text(f"  {sname}：{lvl}  ({desc})", size=13))
        dlg = ft.AlertDialog(
            title=ft.Text("🏆 歷年會考落點即時換算"),
            content=ft.Container(width=340, height=380, content=ft.Column(scroll=ft.ScrollMode.AUTO, controls=lines or [ft.Text("尚無作答紀錄")])),
            actions=[ft.Button("關閉", on_click=lambda ev: self._close_dialog(dlg))],
        )
        self._show_dialog(dlg)

    def _open_data_dialog(self, e):
        tf_path = ft.TextField(
            label="手機題庫資料夾路徑（例如 /storage/emulated/0/Download/cap_data）",
            value=self._saved.get("data_dir") or "/storage/emulated/0/Download/cap_data",
            text_size=13,
        )

        async def do_pick_files(ev):
            res = await self.file_picker.pick_files(allow_multiple=True, file_type=ft.FilePickerFileType.ANY)
            if not res:
                return
            paths = [f.path for f in res if getattr(f, "path", None)]
            if paths:
                nj, np_ = import_files_into_dir(paths, DEFAULT_INTERNAL_DATA)
                self._close_dialog(dlg)
                self._reload_bank()
                self._snack(f"已匯入 {nj} 份題庫 JSON 與 {np_} 張圖檔！")

        async def do_pick_dir(ev):
            dpath = await self.file_picker.get_directory_path()
            if dpath:
                tf_path.value = normalize_android_path(dpath)
                self.page.update()

        def do_save_path(ev):
            val = normalize_android_path((tf_path.value or "").strip())
            self._saved["data_dir"] = val
            self.db.set_setting("data_dir", val)
            self._close_dialog(dlg)
            self._reload_bank(show_toast=True)

        dlg = ft.AlertDialog(
            title=ft.Text("📂 手機題庫管理與即時更新"),
            content=ft.Column(
                tight=True,
                spacing=10,
                controls=[
                    ft.Text("方式一（最推薦・免系統權限）：直接選取 ZIP 題庫包或 JSON/PNG 匯入 App 內建空間。", size=13, color=TEXT_DIM),
                    ft.Button("📦 匯入題庫 ZIP / JSON / PNG", on_click=do_pick_files),
                    ft.Divider(),
                    ft.Text("方式二：指定手機外接資料夾（如 Download/cap_data），日後直接丟新檔即可更新。", size=13, color=TEXT_DIM),
                    tf_path,
                    ft.Row(spacing=8, controls=[ft.Button("📁 瀏覽資料夾", on_click=do_pick_dir), ft.Button("✔ 套用此路徑", on_click=do_save_path)]),
                    ft.Text("診斷紀錄（若顯示空資料夾或權限阻擋，請至手機「設定→應用程式→權限」開啟「所有檔案存取權」，或改用上方「📦 匯入 ZIP」）：", size=11, color=TEXT_MUTED),
                    ft.Text("\n".join(getattr(self.bank, "scan_diagnostics", [])[:4]) or "尚無紀錄", size=11, color=TEXT_MUTED, selectable=True),
                ],
            ),
            actions=[ft.Button("關閉", on_click=lambda ev: self._close_dialog(dlg))],
        )
        self._show_dialog(dlg)

    def _show_dialog(self, dlg):
        self.page.overlay.append(dlg)
        dlg.open = True
        self.page.update()

    def _close_dialog(self, dlg):
        dlg.open = False
        self.page.update()


def main(page: ft.Page):
    CAPMobileApp(page)


if __name__ == "__main__":
    if hasattr(ft, "run"):
        ft.run(main)
    else:
        ft.app(main)
