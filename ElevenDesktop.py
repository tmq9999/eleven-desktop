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
        raise RuntimeError(f"HTTP {e.code} {msg}".strip())

def fetch_remaining(a):
    j = api(a["key"], "v1/user/subscription")
    a["remaining"] = max(0, j["character_limit"] - j["character_count"])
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
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox, scrolledtext

    BG, PANEL, ACCENT, FG, DIM = "#0f141b", "#171e28", "#4ade80", "#e6edf3", "#8b98a9"
    root = tk.Tk(); root.title("Eleven Desktop"); root.geometry("960x680"); root.minsize(820, 560)
    root.configure(bg=BG)
    style = ttk.Style(root); style.theme_use("clam")
    style.configure("TFrame", background=BG); style.configure("Panel.TFrame", background=PANEL)
    style.configure("TLabel", background=BG, foreground=FG, font=("Segoe UI", 10))
    style.configure("Dim.TLabel", background=BG, foreground=DIM, font=("Segoe UI", 9))
    style.configure("Panel.TLabel", background=PANEL, foreground=FG, font=("Segoe UI", 10))
    style.configure("Title.TLabel", background=BG, foreground=FG, font=("Segoe UI", 18, "bold"))
    style.configure("Accent.TButton", background=ACCENT, foreground="#0b120d", font=("Segoe UI", 10, "bold"), borderwidth=0, padding=(14, 8))
    style.map("Accent.TButton", background=[("active", "#6ee7a0"), ("disabled", "#2a3a30")])
    style.configure("TButton", background="#232d3b", foreground=FG, borderwidth=0, padding=(10, 7))
    style.configure("TEntry", fieldbackground="#232d3b", foreground=FG, borderwidth=0, padding=7)
    style.configure("TCombobox", fieldbackground="#232d3b", foreground=FG, borderwidth=0, padding=6)
    style.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor="#232d3b", borderwidth=0)

    state = {"cues": [], "srt": "", "accounts": [], "stop": False}

    top = ttk.Frame(root); top.pack(fill="x", padx=22, pady=(18, 6))
    ttk.Label(top, text="Eleven Desktop", style="Title.TLabel").pack(side="left")
    ttk.Label(top, text="SRT → MP3  •  đa tài khoản  •  resume", style="Dim.TLabel").pack(side="left", padx=12, pady=(6, 0))

    body = ttk.Frame(root); body.pack(fill="both", expand=True, padx=22, pady=8)

    left = ttk.Frame(body, style="Panel.TFrame", width=330); left.pack(side="left", fill="y", padx=(0, 14))
    left.pack_propagate(False)
    ttk.Label(left, text="TÀI KHOẢN", style="Panel.TLabel", font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=16, pady=(14, 8))
    cols = ("#", "Tên", "Credit còn lại")
    tree = ttk.Treeview(left, columns=cols, show="headings", height=8, selectmode="browse")
    for c, w in zip(cols, (34, 150, 110)):
        tree.heading(c, text=c); tree.column(c, width=w, anchor="center")
    tree.pack(fill="x", padx=16)
    row = ttk.Frame(left, style="Panel.TFrame"); row.pack(fill="x", padx=16, pady=10)
    ttk.Entry(row, width=14).pack(side="left", fill="x", expand=True)
    ttk.Button(row, text="＋ Thêm").pack(side="left", padx=(8, 0))
    ttk.Button(left, text="Import keys.txt  (1 dòng 1 key)").pack(fill="x", padx=16)
    ttk.Label(left, text="Mỗi tài khoản cần 1 API key + 1 Voice ID riêng.\nDạng nâng cao: key|VoiceID", style="Panel.TLabel", foreground=DIM, font=("Segoe UI", 9)).pack(anchor="w", padx=16, pady=(8, 0))
    ttk.Label(left, text="Voice ID của Acc 1:", style="Panel.TLabel").pack(anchor="w", padx=16, pady=(14, 4))
    voice_var = tk.StringVar(); ttk.Entry(left, textvariable=voice_var).pack(fill="x", padx=16)

    right = ttk.Frame(body); right.pack(side="left", fill="both", expand=True)
    f1 = ttk.Frame(right, style="Panel.TFrame"); f1.pack(fill="x", pady=(0, 12))
    ttk.Label(f1, text="FILE & CÀI ĐẶT", style="Panel.TLabel", font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=16, pady=(12, 8))
    r1 = ttk.Frame(f1, style="Panel.TFrame"); r1.pack(fill="x", padx=16, pady=4)
    ttk.Label(r1, text="SRT:", style="Panel.TLabel").pack(side="left")
    srt_var = tk.StringVar(value="Chưa chọn file"); ttk.Label(r1, textvariable=srt_var, style="Panel.TLabel").pack(side="left", padx=8)
    ttk.Button(r1, text="Chọn file…").pack(side="right")
    r2 = ttk.Frame(f1, style="Panel.TFrame"); r2.pack(fill="x", padx=16, pady=(4, 12))
    ttk.Label(r2, text="Model:", style="Panel.TLabel").pack(side="left")
    model_var = tk.StringVar(value="eleven_multilingual_v2")
    ttk.Combobox(r2, textvariable=model_var, state="readonly", width=30,
                 values=["eleven_multilingual_v2", "eleven_turbo_v2_5"]).pack(side="left", padx=8)
    ttk.Label(r2, text="Giữ an toàn:", style="Panel.TLabel").pack(side="left", padx=(12, 0))
    reserve_var = tk.StringVar(value="200"); ttk.Entry(r2, textvariable=reserve_var, width=6).pack(side="left", padx=6)
    ttk.Label(r2, text="credit", style="Panel.TLabel").pack(side="left")
    auto_var = tk.BooleanVar(value=True)
    ttk.Checkbutton(r2, text="Tự ghép 1 MP3 khi xong", variable=auto_var).pack(side="right")

    plan_box = scrolledtext.ScrolledText(right, height=5, bg=PANEL, fg=FG, insertbackground=FG,
                                         relief="flat", font=("Consolas", 10), padx=12, pady=10)
    plan_box.pack(fill="x", pady=(0, 12)); plan_box.insert("1.0", "Chưa có kế hoạch. Chọn SRT rồi bấm “Lập kế hoạch phân chia”.")
    btns = ttk.Frame(right); btns.pack(fill="x")
    ttk.Button(btns, text="Lập kế hoạch phân chia", style="Accent.TButton").pack(side="left", padx=(0, 8))
    ttk.Button(btns, text="▶  Tạo âm thanh", style="Accent.TButton").pack(side="left", padx=(0, 8))
    ttk.Button(btns, text="Ghép MP3 từ parts", style="Accent.TButton").pack(side="left", padx=(0, 8))
    ttk.Button(btns, text="Dừng").pack(side="left")
    ttk.Label(btns, text="Nghe thử câu đầu", style="Dim.TLabel").pack(side="right")
    ttk.Progressbar(right, mode="determinate").pack(fill="x", pady=(12, 6))
    log = scrolledtext.ScrolledText(right, height=8, bg=PANEL, fg=FG, relief="flat", font=("Consolas", 9), padx=12, pady=10)
    log.pack(fill="both", expand=True, pady=(6, 0))

    def say(t):
        root.after(0, lambda: (log.insert("end", t + "\n"), log.see("end")))
    def refresh_tree():
        for i in tree.get_children(): tree.delete(i)
        for i, a in enumerate(state["accounts"], 1):
            tree.insert("", "end", values=(i, a.get("label") or f"Acc {i}", a.get("remaining", "—")))
    def parts_dir():
        return BASE / "parts"
    def save_part(i, cue, blob, a):
        d = parts_dir(); d.mkdir(exist_ok=True)
        (d / f"{i+1:03d}.mp3").write_bytes(blob)
        (d / f"{i+1:03d}.json").write_text(json.dumps(
            {"a": cue["a"], "z": cue["z"], "text": cue["text"], "voice": a["voice"],
             "model": model_var.get(), "hash": cue_hash(cue, a["voice"], model_var.get())}), encoding="utf-8")
    def cached(i, cue, a):
        d = parts_dir(); mp, js = d / f"{i+1:03d}.mp3", d / f"{i+1:03d}.json"
        if mp.exists() and js.exists():
            try: return json.loads(js.read_text(encoding="utf-8"))["hash"] == cue_hash(cue, a["voice"], model_var.get())
            except Exception: return False
        return False

    # --- actions (wired below in GUI section) ---
    def do_plan():
        if not state["cues"]: return messagebox.showwarning("Thiếu file", "Chọn file SRT trước.")
        if not state["accounts"]: return messagebox.showwarning("Thiếu tài khoản", "Thêm hoặc import key trước.")
        def work():
            try:
                for a in state["accounts"]: fetch_remaining(a)
                refresh_tree()
                plan = plan_cues(state["cues"], state["accounts"], int(reserve_var.get() or 0), model_var.get())
                lines = ["KẾ HOẠCH (ngắt theo từng câu, không ngắt giữa câu):"]
                for ai, a in enumerate(state["accounts"]):
                    part = [p for p in plan if p["ai"] == ai]
                    lines.append(f"• {a.get('label') or f'Acc {ai+1}'}: câu {part[0]['i']+1 if part else '—'}→{part[-1]['i']+1 if part else '—'} ({len(part)} câu) • {sum(p['cost'] for p in part):,} credit"
                                 + ("  ⚠ VƯỢT NGÂN SÁCH!" if any(p['over'] for p in part) else ""))
                root.after(0, lambda: (plan_box.delete("1.0", "end"), plan_box.insert("1.0", "\n".join(lines))))
                say("Đã lập kế hoạch.")
            except Exception as e: say("Lỗi plan: " + str(e))
        threading.Thread(target=work, daemon=True).start()

    def do_run():
        if not state["cues"] or not state["accounts"]: return messagebox.showwarning("Thiếu", "Cần SRT + ít nhất 1 tài khoản.")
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
                            blob = synth(state["accounts"][ai], cue, model_var.get())
                            save_part(i, cue, blob, state["accounts"][ai]); break
                        except RuntimeError as e:
                            if "402" in str(e) or "429" in str(e): ai += 1; say(f"Câu {i+1} hết quota, chuyển acc {ai+1}.")
                            else: raise
                    root.after(0, lambda v=(i + 1) / len(state["cues"]) * 100: prog.configure(value=v))
                    say(f"Câu {i+1}/{len(state['cues'])} xong (acc {ai+1}).")
                say(f"Xong {len(state['cues'])} câu.")
                if auto_var.get(): do_merge()
            except Exception as e: say("Lỗi: " + str(e))
        threading.Thread(target=work, daemon=True).start()

    def do_merge():
        if not state["cues"]: return messagebox.showwarning("Thiếu file", "Chọn file SRT trước.")
        def work():
            try:
                out = BASE / (Path(state["srt"]).stem + ".mp3")
                merge(parts_dir(), state["cues"], out)
                say(f"Đã ghép: {out}")
                if sys.platform == "win32": os.startfile(out)
            except Exception as e: say("Lỗi ghép: " + str(e))
        threading.Thread(target=work, daemon=True).start()

    prog = right.winfo_children()[-2]  # progressbar (created above)
    # wire buttons by order
    for b in btns.winfo_children():
        if isinstance(b, ttk.Button):
            if "Lập kế hoạch" in b.cget("text"): b.configure(command=do_plan)
            elif "Tạo âm thanh" in b.cget("text"): b.configure(command=do_run)
            elif "Ghép MPX" in b.cget("text") or "Ghép MP3" in b.cget("text"): b.configure(command=do_merge)
            elif b.cget("text") == "Dừng": b.configure(command=lambda: state.__setitem__("stop", True))
    # --- left wiring ---
    from tkinter import simpledialog
    def add_account(key=None, voice=None):
        if key is None:
            key = simpledialog.askstring("Thêm tài khoản", "API key:", parent=root)
            if not key: return
            voice = simpledialog.askstring("Thêm tài khoản", "Voice ID:", parent=root) or ""
        state["accounts"].append({"label": f"Acc {len(state['accounts'])+1}", "key": key.strip(), "voice": (voice or "").strip(), "remaining": "—"})
        refresh_tree(); say(f"Đã thêm {state['accounts'][-1]['label']}.")
    def import_keys():
        p = filedialog.askopenfilename(filetypes=[("Text", "*.txt")])
        if not p: return
        ks = parse_keys(Path(p).read_text(encoding="utf-8", errors="ignore"))
        if not ks: return messagebox.showwarning("Trống", "File TXT không có key nào.")
        state["accounts"] = [{**k, "label": f"Acc {i+1}", "remaining": "—"} for i, k in enumerate(ks)]
        refresh_tree(); say(f"Đã import {len(ks)} key từ {Path(p).name}.")
    for w in left.winfo_children():
        if isinstance(w, ttk.Button) and "Import" in w.cget("text"): w.configure(command=import_keys)
    for w in row.winfo_children():
        if isinstance(w, ttk.Button): w.configure(command=add_account)
    # chọn SRT
    for w in r1.winfo_children():
        if isinstance(w, ttk.Button):
            def pick():
                p = filedialog.askopenfilename(filetypes=[("SRT", "*.srt")])
                if not p: return
                try:
                    state["cues"] = parse_srt(Path(p).read_text(encoding="utf-8-sig")); state["srt"] = p
                    srt_var.set(Path(p).name + f"  ({len(state['cues'])} câu)")
                    say(f"Đã đọc {len(state['cues'])} câu.")
                except Exception as e: messagebox.showerror("SRT lỗi", str(e))
            w.configure(command=pick)
    # voice mặc định cho acc chưa có voice
    _run, _plan = do_run, do_plan
    def do_run2():
        for a in state["accounts"]: a["voice"] = a.get("voice") or voice_var.get().strip()
        _run()
    for b in btns.winfo_children():
        if isinstance(b, ttk.Button) and "Tạo âm thanh" in b.cget("text"): b.configure(command=do_run2)
    root.mainloop()

if __name__ == "__main__":
    main()
