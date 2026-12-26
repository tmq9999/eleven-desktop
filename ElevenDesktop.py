#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Eleven Desktop — SRT -> MP3, đa tài khoản, parts/resume, ghép 1 file."""
import hashlib, json, os, re, shutil, subprocess, sys, threading, time, urllib.request, urllib.error
from pathlib import Path

BASE = Path(__file__).resolve().parent
FF = BASE / "ffmpeg" / "ffmpeg.exe"
FP = BASE / "ffmpeg" / "ffprobe.exe"
if not FF.exists():  # Linux/mac test fallback
    FF, FP = "ffmpeg", "ffprobe"

# ---------- Logic ----------
def _tc(s):
    s = s.replace(",", ".")
    h, m, sec = s.split(":")
    return int(h) * 3600 + int(m) * 60 + float(sec)

def parse_srt(text):
    blocks = re.split(r"\n\s*\n", text.replace("\r\n", "\n").strip())
    cues = []
    for i, b in enumerate(blocks, 1):
        m = re.match(r"(?:\d+\s*\n)?(\d+:\d\d:\d\d[,.]\d{3})\s*-->\s*(\d+:\d\d:\d\d[,.]\d{3})[^\n]*\n([\s\S]+)", b.strip())
        if not m or "-->" in m.group(3):
            raise ValueError(f"Kiểm tra đoạn SRT thứ {i}")
        t = re.sub(r"<[^>]*>", "", m.group(3)).replace("\n", " ").strip()
        t = re.sub(r"\s+", " ", t)
        a, z = _tc(m.group(1)), _tc(m.group(2))
        if not t or z <= a or z > 86400:
            raise ValueError(f"Kiểm tra đoạn SRT thứ {i}")
        cues.append({"a": a, "z": z, "text": t})
    for i in range(1, len(cues)):
        cues[i - 1]["z"] = min(cues[i - 1]["z"], cues[i]["a"])
        if cues[i - 1]["z"] <= cues[i - 1]["a"]:
            raise ValueError(f"Mốc bắt đầu phải tăng dần: đoạn {i}")
    return cues

def per_char(model):
    return 0.5 if "turbo" in model else 1.0

def plan_cues(cues, accounts, reserve, model):
    budgets = [max(0, int(a.get("remaining", 0)) - reserve) for a in accounts]
    out, ai = [], 0
    for i, c in enumerate(cues):
        cost = int(-(-len(c["text"]) * per_char(model) // 1))
        while ai < len(accounts) - 1 and budgets[ai] < cost:
            ai += 1
        out.append({"i": i, "ai": ai, "cost": cost, "over": budgets[ai] < cost})
        budgets[ai] -= cost
    return out

def cue_hash(c, voice, model):
    return hashlib.sha256(f"{c['text']}|{voice}|{model}".encode()).hexdigest()

def parse_keys(text):
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        k, _, v = line.partition("|")
        out.append({"label": "", "key": k.strip(), "voice": v.strip()})
    return out

# ---------- API ----------
def api(key, path, body=None):
    req = urllib.request.Request("https://api.elevenlabs.io/" + path,
        data=json.dumps(body).encode() if body else None,
        headers={"xi-api-key": key, **({"Content-Type": "application/json"} if body else {})},
        method="POST" if body else "GET")
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read()) if path.endswith("subscription") else r.read()
    except urllib.error.HTTPError as e:
        try: msg = json.loads(e.read()).get("detail", {}).get("message", "")
        except Exception: msg = ""
        raise RuntimeError(f"HTTP {e.code} {path}: {msg}".strip())

def fetch_remaining(a):
    try:
        j = api(a["key"], "v1/user/subscription")
        a["remaining"] = max(0, j["character_limit"] - j["character_count"])
    except RuntimeError as e:
        if "401" in str(e) or "user_read" in str(e):
            a["remaining"] = 10000  # key thiếu quyền user_read: tạm tính gói Free
        else:
            raise
    return a

def synth(a, cue, model):
    return api(a["key"], f"v1/text-to-speech/{a['voice']}?output_format=mp3_44100_128",
               {"text": cue["text"], "model_id": model})

# ---------- FFmpeg ----------
def duration(path):
    out = subprocess.run([FP, "-v", "quiet", "-print_format", "json", "-show_format", str(path)],
                         capture_output=True, text=True).stdout
    return float(json.loads(out)["format"]["duration"])

def run_ff(*args):
    subprocess.run([FF, "-y", "-v", "error", *args], check=True)

def silence(path, secs):
    if secs <= 0.005: return
    run_ff("-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", f"{secs:.3f}",
           "-c:a", "libmp3lame", "-b:a", "128k", str(path))

def atempo(path, out, speed):
    f, s = [], speed
    while s > 2.0: f.append("atempo=2.0"); s /= 2.0
    f.append(f"atempo={s:.4f}")
    run_ff("-i", str(path), "-af", ",".join(f), "-c:a", "libmp3lame", "-b:a", "128k", str(out))

def merge(parts_dir, cues, out_path):
    tmp = parts_dir / "_merge"; shutil.rmtree(tmp, ignore_errors=True); tmp.mkdir()
    lst, pos = [], 0.0
    for i, c in enumerate(cues):
        src = parts_dir / f"{i+1:03d}.mp3"
        if c["a"] - pos > 0.005:
            s = tmp / f"s{i}.mp3"; silence(s, c["a"] - pos); lst.append(s)
        seg = tmp / f"c{i}.mp3"; d = duration(src)
        if d > (c["z"] - c["a"]) * 1.001:
            atempo(src, seg, d / (c["z"] - c["a"]))
        else:
            shutil.copy(src, seg)
        lst.append(seg); pos = max(pos, c["a"] + min(d, c["z"] - c["a"]))
    if cues[-1]["z"] - pos > 0.005:
        s = tmp / "end.mp3"; silence(s, cues[-1]["z"] - pos); lst.append(s)
    concat = tmp / "list.txt"
    concat.write_text("".join(f"file '{p.resolve()}'\n" for p in lst), encoding="utf-8")
    run_ff("-f", "concat", "-safe", "0", "-i", str(concat), "-c", "copy", str(out_path))
    shutil.rmtree(tmp, ignore_errors=True)
    return out_path

# ---------- GUI ----------
def main():
    import customtkinter as ctk
    from tkinter import filedialog, messagebox, simpledialog

    ctk.set_appearance_mode("dark"); ctk.set_default_color_theme("blue")
    BG, SIDEBAR, CARD, ACCENT, GREEN, FG, DIM = "#0d1220", "#141a33", "#1a2138", "#7c3aed", "#4ade80", "#e6edf3", "#8b98a9"
    root = ctk.CTk(); root.title("Eleven Desktop"); root.geometry("1060x720"); root.minsize(900, 600)
    root.configure(fg_color=BG)
    state = {"cues": [], "srt": "", "accounts": [], "stop": False}

    # Sidebar
    side = ctk.CTkFrame(root, width=210, corner_radius=0, fg_color=SIDEBAR); side.pack(side="left", fill="y")
    side.pack_propagate(False)
    ctk.CTkLabel(side, text="🎙", font=ctk.CTkFont(size=30), fg_color=ACCENT, corner_radius=12, width=52, height=52).pack(padx=18, pady=(18, 14))
    nav = {}
    for label, icon in [("Trang chủ", "🏠"), ("Tài khoản", "👤"), ("Xử lý âm thanh", "🎵"), ("Cài đặt", "⚙")]:
        b = ctk.CTkButton(side, text=f"{icon}  {label}", anchor="w", height=40, corner_radius=10,
                          fg_color=ACCENT if label == "Trang chủ" else "transparent", hover_color="#232b4d",
                          text_color="white", font=ctk.CTkFont(size=13, weight="bold"))
        b.pack(fill="x", padx=14, pady=4); nav[label] = b
        b.configure(command=lambda l=label: [n.configure(fg_color=ACCENT if n is nav[l] else "transparent") for n in nav.values()])
    ctk.CTkLabel(side, text="Eleven Desktop\nv2.0.0", text_color=DIM, font=ctk.CTkFont(size=11), anchor="w").pack(side="bottom", padx=18, pady=16)

    main_f = ctk.CTkFrame(root, corner_radius=0, fg_color=BG); main_f.pack(side="left", fill="both", expand=True, padx=22, pady=18)
    ctk.CTkLabel(main_f, text="Eleven Desktop", font=ctk.CTkFont(size=26, weight="bold")).pack(anchor="w")
    ctk.CTkLabel(main_f, text="SRT → MP3   •   Quản lý tài khoản   •   Lập kế hoạch   •   Ghép audio", text_color=DIM).pack(anchor="w", pady=(2, 14))

    cols = ctk.CTkFrame(main_f, corner_radius=0, fg_color=BG); cols.pack(fill="both", expand=True)
    left = ctk.CTkFrame(cols, corner_radius=16, fg_color=CARD, width=360); left.pack(side="left", fill="y", padx=(0, 14))
    left.pack_propagate(False)
    ctk.CTkLabel(left, text="👥  TÀI KHOẢN", font=ctk.CTrFont(size=13, weight="bold") if False else ctk.CTkFont(size=13, weight="bold")).pack(anchor="w", padx=18, pady=(16, 10))
    acc_list = ctk.CTkFrame(left, corner_radius=10, fg_color="#121830"); acc_list.pack(fill="x", padx=18)
    ctk.CTkLabel(acc_list, text="#", width=30).grid(row=0, column=0, padx=8, pady=6)
    ctk.CTkLabel(acc_list, text="Tên").grid(row=0, column=1, padx=8, pady=6, sticky="w")
    ctk.CTkLabel(acc_list, text="Credit còn lại").grid(row=0, column=2, padx=8, pady=6)
    empty = ctk.CTkLabel(acc_list, text="👥\nChưa có tài khoản\nThêm có tài khoản để bắt đầu sử dụng", text_color=DIM, justify="center")
    empty.grid(row=1, column=0, columnspan=3, padx=10, pady=18)
    def refresh_tree():
        for w in acc_list.winfo_children(): w.destroy()
        ctk.CTkLabel(acc_list, text="#", width=30).grid(row=0, column=0, padx=8, pady=6)
        ctk.CTkLabel(acc_list, text="Tên").grid(row=0, column=1, padx=8, pady=6, sticky="w")
        ctk.CTkLabel(acc_list, text="Credit còn lại").grid(row=0, column=2, padx=8, pady=6)
        if not state["accounts"]:
            ctk.CTkLabel(acc_list, text="👥\nChưa có tài khoản\nThêm có tài khoản để bắt đầu sử dụng", text_color=DIM, justify="center").grid(row=1, column=0, columnspan=3, padx=10, pady=18)
            return
        for i, a in enumerate(state["accounts"], 1):
            ctk.CTkLabel(acc_list, text=str(i), width=30).grid(row=i, column=0, padx=8, pady=4)
            ctk.CTkLabel(acc_list, text=a.get("label") or f"Acc {i}").grid(row=i, column=1, padx=8, pady=4, sticky="w")
            ctk.CTkLabel(acc_list, text=str(a.get("remaining", "—"))).grid(row=i, column=2, padx=8, pady=4)
    def add_account(key=None, voice=None):
        if key is None:
            key = simpledialog.askstring("Thêm tài khoản", "API key:", parent=root)
            if not key: return
            voice = simpledialog.askstring("Thêm tài khoản", "Voice ID:", parent=root) or ""
        state["accounts"].append({"label": f"Acc {len(state['accounts'])+1}", "key": key.strip(), "voice": (voice or "").strip(), "remaining": "—"})
        try: key_entry.delete(0, "end")
        except Exception: pass
        refresh_tree(); say(f"Đã thêm {state['accounts'][-1]['label']}.")
    def import_keys():
        p = filedialog.askopenfilename(filetypes=[("Text", "*.txt")])
        if not p: return
        ks = parse_keys(Path(p).read_text(encoding="utf-8", errors="ignore"))
        if not ks: return messagebox.showwarning("Trống", "File TXT không có key nào.")
        state["accounts"] = [{**k, "label": f"Acc {i+1}", "remaining": "—"} for i, k in enumerate(ks)]
        refresh_tree(); say(f"Đã import {len(ks)} key từ {Path(p).name}.")
    ctk.CTkButton(left, text="+  Thêm tài khoản", fg_color=ACCENT, hover_color="#8b5cf6", height=38, corner_radius=10, command=lambda: add_account()).pack(fill="x", padx=18, pady=(12, 8))
    r = ctk.CTkFrame(left, fg_color="transparent"); r.pack(fill="x", padx=18, pady=4)
    key_entry = ctk.CTkEntry(r, placeholder_text="API key…", show="*"); key_entry.pack(side="left", fill="x", expand=True)
    ctk.CTkButton(r, text="+ Thêm", fg_color=ACCENT, width=80, command=lambda: add_account(key_entry.get() or None)).pack(side="left", padx=(8, 0))
    ctk.CTkButton(left, text="📄  Import keys.txt  (1 dòng 1 key)", fg_color="#232b4d", hover_color="#2c365c", height=38, corner_radius=10, command=import_keys).pack(fill="x", padx=18, pady=(8, 10))
    ctk.CTkLabel(left, text="ℹ  Mỗi tài khoản cần 1 API key + 1 Voice ID riêng.\nDạng nâng cao: key|VoiceID", text_color=DIM, justify="left", font=ctk.CTkFont(size=11)).pack(anchor="w", padx=18)
    ctk.CTkLabel(left, text="Voice ID của Acc 1:", anchor="w").pack(fill="x", padx=18, pady=(14, 4))
    voice_entry = ctk.CTkEntry(left, placeholder_text="Nhập Voice ID…"); voice_entry.pack(fill="x", padx=18)

    right = ctk.CTkFrame(cols, corner_radius=16, fg_color=CARD); right.pack(side="left", fill="both", expand=True)
    ctk.CTkLabel(right, text="📄  FILE & CÀI ĐẶT", font=ctk.CTkFont(size=13, weight="bold")).pack(anchor="w", padx=18, pady=(16, 10))
    r1 = ctk.CTkFrame(right, fg_color="transparent"); r1.pack(fill="x", padx=18, pady=4)
    ctk.CTkLabel(r1, text="SRT:").pack(side="left")
    srt_var = ctk.StringVar(value="Chưa chọn file"); ctk.CTkLabel(r1, textvariable=srt_var, text_color=DIM).pack(side="left", padx=10)
    def pick():
        p = filedialog.askopenfilename(filetypes=[("SRT", "*.srt")])
        if not p: return
        try:
            state["cues"] = parse_srt(Path(p).read_text(encoding="utf-8-sig")); state["srt"] = p
            srt_var.set(Path(p).name + f"  ({len(state['cues'])} câu)"); say(f"Đã đọc {len(state['cues'])} câu.")
        except Exception as e: messagebox.showerror("SRT lỗi", str(e))
    ctk.CTkButton(r1, text="📁  Chọn file…", fg_color="#232b4d", width=120, command=pick).pack(side="right")
    r2 = ctk.CTkFrame(right, fg_color="transparent"); r2.pack(fill="x", padx=18, pady=(8, 12))
    ctk.CTkLabel(r2, text="Model:").pack(side="left")
    model_var = ctk.StringVar(value="eleven_multilingual_v2")
    ctk.CTkOptionMenu(r2, variable=model_var, values=["eleven_multilingual_v2", "eleven_turbo_v2_5"], width=210).pack(side="left", padx=8)
    ctk.CTkLabel(r2, text="Giữ an toàn:").pack(side="left", padx=(12, 0))
    reserve_var = ctk.StringVar(value="200"); ctk.CTkEntry(r2, textvariable=reserve_var, width=60).pack(side="left", padx=6)
    ctk.CTkLabel(r2, text="credit").pack(side="left")
    auto_var = ctk.BooleanVar(value=True)
    ctk.CTkCheckBox(r2, text="Tự ghép 1 MP3", variable=auto_var).pack(side="right")

    plan_box = ctk.CTkTextbox(right, height=90, corner_radius=10, fg_color="#121830", font=ctk.CTkFont(family="Consolas", size=12))
    plan_box.pack(fill="x", padx=18, pady=(0, 12)); plan_box.insert("1.0", 'ℹ  Chưa có kế hoạch. Chọn SRT rồi bấm "Lập kế hoạch phân chia".')
    btns = ctk.CTkFrame(right, fg_color="transparent"); btns.pack(fill="x", padx=18)
    def green(text, cmd): return ctk.CTkButton(btns, text=text, fg_color=GREEN, hover_color="#86efac", text_color="#0b120d", height=38, corner_radius=10, font=ctk.CTkFont(size=12, weight="bold"), command=cmd)
    prog = ctk.CTkProgressBar(right, height=8, corner_radius=4, progress_color=GREEN); prog.pack(fill="x", padx=18, pady=(12, 8)); prog.set(0)
    log = ctk.CTkTextbox(right, corner_radius=10, fg_color="#121830", font=ctk.CTkFont(family="Consolas", size=11))
    log.pack(fill="both", expand=True, padx=18, pady=(4, 16)); log.insert("1.0", "🎵  Chưa có hoạt động nào\nCác thông báo xử lý sẽ hiện tại đây")

    def say(t): root.after(0, lambda: (log.insert("end", t + "\n"), log.see("end")))
    def parts_dir(): return BASE / "parts"
    def save_part(i, cue, blob, a):
        d = parts_dir(); d.mkdir(exist_ok=True)
        (d / f"{i+1:03d}.mp3").write_bytes(blob)
        (d / f"{i+1:03d}.json").write_text(json.dumps({"a": cue["a"], "z": cue["z"], "text": cue["text"], "voice": a["voice"], "model": model_var.get(), "hash": cue_hash(cue, a["voice"], model_var.get())}), encoding="utf-8")
    def cached(i, cue, a):
        d = parts_dir(); mp, js = d / f"{i+1:03d}.mp3", d / f"{i+1:03d}.json"
        if mp.exists() and js.exists():
            try: return json.loads(js.read_text(encoding="utf-8"))["hash"] == cue_hash(cue, a["voice"], model_var.get())
            except Exception: return False
        return False
    def do_plan():
        if not state["cues"]: return messagebox.showwarning("Thiếu file", "Chọn file SRT trước.")
        if not state["accounts"]: return messagebox.showwarning("Thiếu tài khoản", "Thêm hoặc import key trước.")
        def work():
            try:
                for a in state["accounts"]:
                    fetch_remaining(a)
                    try:
                        api(a["key"], f"v1/voices/{a['voice']}")  # 404 = Voice ID sai acc
                    except RuntimeError as e:
                        if "404" in str(e): say(f"⚠ {a.get('label')}: Voice ID {a['voice']} không thuộc tài khoản này!")
                        else: raise
                plan = plan_cues(state["cues"], state["accounts"], int(reserve_var.get() or 0), model_var.get())
                lines = ["KẾ HOẠCH (ngắt theo từng câu, không ngắt giữa câu):"]
                for ai, a in enumerate(state["accounts"]):
                    part = [p for p in plan if p["ai"] == ai]
                    lines.append(f"• {a.get('label') or f'Acc {ai+1}'}: câu {part[0]['i']+1 if part else '—'}→{part[-1]['i']+1 if part else '—'} ({len(part)} câu) • {sum(p['cost'] for p in part):,} credit" + ("  ⚠ VƯỢT NGÂN SÁCH!" if any(p['over'] for p in part) else ""))
                root.after(0, lambda: (plan_box.delete("1.0", "end"), plan_box.insert("1.0", "\n".join(lines))))
                say("Đã lập kế hoạch.")
            except Exception as e: say("Lỗi plan: " + str(e))
        threading.Thread(target=work, daemon=True).start()
    def do_merge():
        if not state["cues"]: return messagebox.showwarning("Thiếu file", "Chọn file SRT trước.")
        def work():
            try:
                out = BASE / (Path(state["srt"]).stem + ".mp3"); merge(parts_dir(), state["cues"], out)
                say(f"Đã ghép: {out}")
                if sys.platform == "win32": os.startfile(out)
            except Exception as e: say("Lỗi ghép: " + str(e))
        threading.Thread(target=work, daemon=True).start()
    def do_run():
        if not state["cues"] or not state["accounts"]: return messagebox.showwarning("Thiếu", "Cần SRT + ít nhất 1 tài khoản.")
        for a in state["accounts"]: a["voice"] = a.get("voice") or voice_entry.get().strip()
        if any(not a["voice"] for a in state["accounts"]): return messagebox.showwarning("Thiếu Voice ID", "Mỗi tài khoản cần 1 Voice ID (hoặc nhập Voice ID của Acc 1).")
        state["stop"] = False
        def work():
            ai = 0
            try:
                for i, cue in enumerate(state["cues"]):
                    if state["stop"]: return say("Đã dừng. Parts đã xong vẫn giữ.")
                    if ai < len(state["accounts"]) and cached(i, cue, state["accounts"][ai]):
                        say(f"Câu {i+1}/{len(state['cues'])} — đã có trong parts, bỏ qua API."); continue
                    while True:
                        if ai >= len(state["accounts"]): raise RuntimeError(f"Hết tài khoản. Đã lưu {i} câu, chạy lại để tiếp tục.")
                        try:
                            blob = synth(state["accounts"][ai], cue, model_var.get()); save_part(i, cue, blob, state["accounts"][ai]); break
                        except RuntimeError as e:
                            if "402" in str(e) or "429" in str(e): ai += 1; say(f"Câu {i+1} hết quota, chuyển acc {ai+1}.")
                            else: raise
                    root.after(0, lambda v=(i + 1) / len(state["cues"]): prog.set(v))
                    say(f"Câu {i+1}/{len(state['cues'])} xong (acc {ai+1}).")
                say(f"Xong {len(state['cues'])} câu.")
                if auto_var.get(): do_merge()
            except Exception as e: say("Lỗi: " + str(e))
        threading.Thread(target=work, daemon=True).start()
    green("🗂  Lập kế hoạch phân chia", do_plan).pack(side="left", padx=(0, 8), expand=True, fill="x")
    green("▶  Tạo âm thanh", do_run).pack(side="left", padx=(0, 8), expand=True, fill="x")
    green("📚  Ghép MP3 từ parts", do_merge).pack(side="left", padx=(0, 8), expand=True, fill="x")
    ctk.CTkButton(btns, text="⏹  Dừng", fg_color="#2a3348", width=90, height=38, corner_radius=10, command=lambda: state.__setitem__("stop", True)).pack(side="left")
    root.mainloop()

if __name__ == "__main__":
    main()
