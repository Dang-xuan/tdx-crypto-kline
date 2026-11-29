from __future__ import annotations

import ctypes
import datetime as dt
import json
import os
import shutil
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from core import TdxError, TdxExternalManager, infer_base_quote
from providers import ProviderError, fetch_daily, normalize_symbol

APP_TITLE = "通达信加密行情工具"
if getattr(sys, "frozen", False):
    # PyInstaller onefile 运行时 __file__ 在临时解压目录，
    # 配置、备份、导出的 TXT 必须放在 exe 同目录。
    DATA_ROOT = Path(sys.executable).resolve().parent
else:
    DATA_ROOT = Path(__file__).resolve().parent
CONFIG_FILE = DATA_ROOT / "config.json"

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    pass


def find_tdx_root() -> str:
    candidates = [
        r"F:\TDX64",
        r"C:\new_tdx",
        r"D:\new_tdx",
        r"E:\new_tdx",
        r"C:\tdx",
        r"D:\tdx",
        r"E:\tdx",
    ]
    for c in candidates:
        if (Path(c) / "TdxW.exe").exists():
            return c
    try:
        import winreg

        roots = [
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        ]
        for hive, path in roots:
            try:
                key = winreg.OpenKey(hive, path)
            except OSError:
                continue
            for i in range(winreg.QueryInfoKey(key)[0]):
                try:
                    sub = winreg.EnumKey(key, i)
                    sk = winreg.OpenKey(key, sub)
                    name = str(winreg.QueryValueEx(sk, "DisplayName")[0])
                    if "通达信" not in name and "TDX" not in name.upper():
                        continue
                    loc = ""
                    for value in ("InstallLocation", "DisplayIcon"):
                        try:
                            loc = str(winreg.QueryValueEx(sk, value)[0]).strip('"')
                            break
                        except OSError:
                            pass
                    if not loc:
                        continue
                    p = Path(loc)
                    if p.suffix.lower() == ".exe":
                        p = p.parent
                    if (p / "TdxW.exe").exists():
                        return str(p)
                except OSError:
                    continue
    except Exception:
        pass
    return ""


def load_config() -> dict:
    cfg = {
        "tdx_root": "",
        "proxy": "",
        "keep_backups": 30,
    }
    if CONFIG_FILE.exists():
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    if not cfg.get("tdx_root") or not (Path(cfg["tdx_root"]) / "TdxW.exe").exists():
        cfg["tdx_root"] = find_tdx_root()
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def fmt_size(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / 1024 / 1024:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1060x680")
        self.minsize(920, 560)
        self.configure(bg="#f3f4f6")

        self.cfg = load_config()
        self.manager: TdxExternalManager | None = None
        self.busy = False
        self._make_manager()

        self._build_style()
        self._build_ui()
        self.refresh()

    # ---------- 基础 ----------

    def _make_manager(self) -> None:
        if not self.cfg.get("tdx_root"):
            self.manager = None
            return
        self.manager = TdxExternalManager(
            self.cfg["tdx_root"],
            DATA_ROOT,
            keep_backups=int(self.cfg.get("keep_backups", 30)),
        )

    def _build_style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TButton", font=("Microsoft YaHei", 10), padding=(10, 5))
        style.configure("TLabel", font=("Microsoft YaHei", 10), background="#f3f4f6")
        style.configure("Treeview", font=("Microsoft YaHei", 10), rowheight=26)
        style.configure("Treeview.Heading", font=("Microsoft YaHei", 10, "bold"))
        style.configure("TLabelframe", background="#f3f4f6")
        style.configure("TLabelframe.Label", font=("Microsoft YaHei", 10, "bold"))

    def _build_ui(self) -> None:
        top = ttk.Frame(self, padding=(14, 12, 14, 6))
        top.pack(fill="x")
        ttk.Label(top, text="通达信目录：").pack(side="left")
        self.tdx_var = tk.StringVar(value=self.cfg.get("tdx_root", ""))
        ttk.Entry(top, textvariable=self.tdx_var, width=52).pack(side="left", padx=(4, 6))
        ttk.Button(top, text="浏览...", command=self.on_browse).pack(side="left")
        ttk.Button(top, text="应用", command=self.on_apply).pack(side="left", padx=6)
        self.run_var = tk.StringVar(value="")
        self.run_label = tk.Label(
            top, textvariable=self.run_var, font=("Microsoft YaHei", 10, "bold"),
            bg="#f3f4f6", fg="#6b7280",
        )
        self.run_label.pack(side="right")

        bar = ttk.Frame(self, padding=(14, 4, 14, 8))
        bar.pack(fill="x")
        self.btn_add = ttk.Button(bar, text="添加品种", command=self.on_add)
        self.btn_update = ttk.Button(bar, text="更新选中", command=self.on_update)
        self.btn_delete = ttk.Button(bar, text="删除选中", command=self.on_delete)
        self.btn_restore = ttk.Button(bar, text="还原备份", command=self.on_restore)
        self.btn_refresh = ttk.Button(bar, text="刷新列表", command=self.refresh)
        self.btn_open = ttk.Button(bar, text="打开数据目录", command=self.on_open_data)
        for b in (self.btn_add, self.btn_update, self.btn_delete, self.btn_restore,
                  self.btn_refresh, self.btn_open):
            b.pack(side="left", padx=(0, 8))

        box = ttk.Frame(self, padding=(14, 0, 14, 0))
        box.pack(fill="both", expand=True)
        columns = ("code", "name", "provider", "bars", "first", "last", "size")
        self.tree = ttk.Treeview(box, columns=columns, show="headings", selectmode="browse")
        headings = {
            "code": ("代码", 90),
            "name": ("简称", 130),
            "provider": ("数据源", 110),
            "bars": ("K线数", 90),
            "first": ("起始", 110),
            "last": ("最新", 110),
            "size": ("文件", 100),
        }
        for col, (text, width) in headings.items():
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor="center" if col != "name" else "w")
        vsb = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda e: self.show_info())

        bottom = ttk.Frame(self, padding=(14, 8, 14, 10))
        bottom.pack(fill="x")
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(bottom, textvariable=self.status_var).pack(side="left")
        ttk.Label(
            bottom,
            text="日线来源：Bitfinex / KuCoin / Kraken / MEXC（自动选历史最长）    修改前请先关闭通达信",
            foreground="#6b7280",
        ).pack(side="right")

    # ---------- 状态 ----------

    def set_status(self, text: str) -> None:
        self.status_var.set(text)
        self.update_idletasks()

    def set_busy(self, busy: bool, text: str = "") -> None:
        self.busy = busy
        state = "disabled" if busy else "normal"
        for b in (self.btn_add, self.btn_update, self.btn_delete, self.btn_restore, self.btn_refresh):
            b.configure(state=state)
        if text:
            self.set_status(text)

    def refresh(self) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        if not self.manager:
            self.run_var.set("未找到通达信")
            self.run_label.configure(fg="#dc2626")
            self.set_status("请先选择通达信安装目录，然后点“应用”。")
            return
        try:
            self.manager.validate()
            instruments = self.manager.read_instruments()
            meta = self.manager.load_meta()
        except Exception as exc:
            messagebox.showerror("读取失败", str(exc), parent=self)
            self.set_status(str(exc))
            return
        for inst in instruments:
            info = meta.get(inst.code, {})
            provider = info.get("provider", "")
            self.tree.insert(
                "",
                "end",
                iid=inst.code,
                values=(
                    inst.code,
                    inst.name,
                    provider,
                    inst.bars,
                    inst.first_date,
                    inst.last_date,
                    fmt_size(inst.size),
                ),
            )
        if instruments:
            self.tree.selection_set(instruments[0].code)
        self.update_run_status()
        self.set_status(f"共 {len(instruments)} 个外部品种。")

    def update_run_status(self) -> None:
        if not self.manager:
            return
        if self.manager.tdx_running():
            self.run_var.set("通达信运行中（修改前请关闭）")
            self.run_label.configure(fg="#dc2626")
        else:
            self.run_var.set("通达信已关闭")
            self.run_label.configure(fg="#059669")

    def selected_code(self) -> str | None:
        sel = self.tree.selection()
        return sel[0] if sel else None

    def show_info(self) -> None:
        code = self.selected_code()
        if not code:
            return
        values = self.tree.item(code, "values")
        messagebox.showinfo(
            "品种信息",
            f"代码：{values[0]}\n简称：{values[1]}\n数据源：{values[2] or '未知'}\n"
            f"K线：{values[3]} 根\n区间：{values[4]} ~ {values[5]}\n"
            f"在通达信中输入 {values[0]} 即可打开。",
            parent=self,
        )

    # ---------- 按钮 ----------

    def on_browse(self) -> None:
        path = filedialog.askdirectory(parent=self, title="选择通达信安装目录")
        if path:
            self.tdx_var.set(path)

    def on_apply(self) -> None:
        path = self.tdx_var.get().strip().strip('"')
        if not path:
            messagebox.showwarning("提示", "请先选择通达信安装目录。", parent=self)
            return
        if not (Path(path) / "TdxW.exe").exists():
            messagebox.showerror("目录不对", f"{path}\n下面没有找到 TdxW.exe。", parent=self)
            return
        self.cfg["tdx_root"] = path
        save_config(self.cfg)
        self._make_manager()
        self.refresh()

    def on_add(self) -> None:
        if self.busy:
            return
        if not self.manager:
            messagebox.showwarning("提示", "请先设置通达信目录。", parent=self)
            return
        AddDialog(self)

    def on_update(self) -> None:
        if self.busy or not self.manager:
            return
        code = self.selected_code()
        if not code:
            messagebox.showinfo("提示", "请先在列表中选择一个品种。", parent=self)
            return
        try:
            self.manager.ensure_closed()
        except Exception as exc:
            messagebox.showerror("无法更新", str(exc), parent=self)
            return
        values = self.tree.item(code, "values")
        name = values[1]
        meta = self.manager.load_meta().get(code, {})
        base = meta.get("base") or infer_base_quote(name)[0]
        quote = meta.get("quote") or infer_base_quote(name)[1]
        if quote == "AUTO":
            quote = "AUTO"
        if not messagebox.askyesno(
            "确认更新",
            f"更新 {code} {name} 的日线数据？\n数据源会自动选择 {base} 的最长历史。",
            parent=self,
        ):
            return
        self.set_busy(True, f"正在获取 {base} 日线...")
        threading.Thread(target=self._update_worker, args=(code, base, quote), daemon=True).start()

    def _update_worker(self, code: str, base: str, quote: str) -> None:
        try:
            res = fetch_daily(base, quote, proxy=self.cfg.get("proxy", ""))
            self.manager.update_instrument(code, res.bars)  # type: ignore[union-attr]
            meta = self.manager.load_meta()  # type: ignore[union-attr]
            info = meta.get(code, {})
            info.update({
                "base": base,
                "quote": res.quote,
                "provider": res.provider,
                "pair": res.pair,
                "updated": dt.datetime.now().isoformat(timespec="seconds"),
            })
            meta[code] = info
            self.manager.save_meta(meta)  # type: ignore[union-attr]
            self.after(0, lambda: self._update_done(code, res))
        except Exception as exc:
            self.after(0, lambda e=exc: self._update_error(e))

    def _update_done(self, code: str, res) -> None:
        self.set_busy(False)
        self.refresh()
        self.set_status(f"{code} 已更新：{len(res.bars)} 根（{res.provider} {res.pair}）")
        messagebox.showinfo(
            "更新完成",
            f"{code} 已更新。\n数据源：{res.provider} {res.pair}\n"
            f"K线：{len(res.bars)} 根\n最新：{res.bars[-1].date}",
            parent=self,
        )

    def _update_error(self, exc: Exception) -> None:
        self.set_busy(False)
        self.refresh()
        messagebox.showerror("更新失败", str(exc), parent=self)

    def on_delete(self) -> None:
        if self.busy or not self.manager:
            return
        code = self.selected_code()
        if not code:
            messagebox.showinfo("提示", "请先在列表中选择一个品种。", parent=self)
            return
        values = self.tree.item(code, "values")
        name = values[1]
        try:
            self.manager.ensure_closed()
        except Exception as exc:
            messagebox.showerror("无法删除", str(exc), parent=self)
            return
        if not messagebox.askyesno(
            "确认删除",
            f"删除 {code} {name}？\n\n会先自动备份，之后可以在“还原备份”里恢复。",
            parent=self,
        ):
            return
        try:
            self.manager.delete_instrument(code)
            self.manager.log(f"delete {code} {name}")
            self.refresh()
            self.set_status(f"已删除 {code} {name}，备份已保留。")
        except Exception as exc:
            messagebox.showerror("删除失败", str(exc), parent=self)

    def on_restore(self) -> None:
        if self.busy or not self.manager:
            return
        RestoreDialog(self)

    def on_open_data(self) -> None:
        os.startfile(str(DATA_ROOT))  # type: ignore[attr-defined]


class AddDialog(tk.Toplevel):
    def __init__(self, app: App):
        super().__init__(app)
        self.app = app
        self.title("添加加密货币")
        self.geometry("620x400")
        self.resizable(False, False)
        self.transient(app)
        self.grab_set()
        self.result = None
        self.busy = False
        self._build()

    def _build(self) -> None:
        pad = {"padx": 14, "pady": 6}
        frm = ttk.Frame(self, padding=(14, 12))
        frm.pack(fill="both", expand=True)

        ttk.Label(frm, text="币种代码").grid(row=0, column=0, sticky="w", **pad)
        self.symbol_var = tk.StringVar()
        e = ttk.Entry(frm, textvariable=self.symbol_var, width=28)
        e.grid(row=0, column=1, sticky="w", **pad)
        e.focus_set()
        ttk.Label(frm, text="例如 XMR、BTC、ETH/USDT").grid(row=0, column=2, sticky="w", **pad)

        ttk.Label(frm, text="计价货币").grid(row=1, column=0, sticky="w", **pad)
        self.quote_var = tk.StringVar(value="AUTO")
        ttk.Combobox(
            frm, textvariable=self.quote_var, values=["AUTO", "USD", "USDT"],
            width=10, state="readonly",
        ).grid(row=1, column=1, sticky="w", **pad)

        ttk.Label(frm, text="品种简称").grid(row=2, column=0, sticky="w", **pad)
        self.name_var = tk.StringVar()
        ttk.Entry(frm, textvariable=self.name_var, width=28).grid(row=2, column=1, sticky="w", **pad)
        ttk.Label(frm, text="最多 8 个英文字符").grid(row=2, column=2, sticky="w", **pad)

        self.preview = tk.Text(frm, height=6, width=70, font=("Consolas", 9), wrap="word")
        self.preview.grid(row=3, column=0, columnspan=3, sticky="we", padx=14, pady=(10, 4))
        self.preview.insert("1.0", "先点“获取数据”，程序会同时查询各平台，自动选历史最长的一家。")
        self.preview.configure(state="disabled")

        bar = ttk.Frame(frm)
        bar.grid(row=4, column=0, columnspan=3, sticky="we", padx=14, pady=(8, 4))
        self.btn_fetch = ttk.Button(bar, text="获取数据", command=self.fetch)
        self.btn_fetch.pack(side="left")
        self.btn_add = ttk.Button(bar, text="添加", command=self.add, state="disabled")
        self.btn_add.pack(side="left", padx=8)
        ttk.Button(bar, text="取消", command=self.destroy).pack(side="right")
        self.progress = ttk.Progressbar(frm, mode="indeterminate")
        self.progress.grid(row=5, column=0, columnspan=3, sticky="we", padx=14, pady=(6, 2))

        self.symbol_var.trace_add("write", lambda *a: self._on_symbol_change())
        self.bind("<Return>", lambda e: self.fetch())

    def _on_symbol_change(self) -> None:
        text = self.symbol_var.get().strip()
        if text:
            try:
                base, quote = normalize_symbol(text)
                self.name_var.set((base + ("" if quote == "AUTO" else quote))[:8])
            except Exception:
                pass

    def _set_preview(self, text: str) -> None:
        self.preview.configure(state="normal")
        self.preview.delete("1.0", "end")
        self.preview.insert("1.0", text)
        self.preview.configure(state="disabled")

    def fetch(self) -> None:
        if self.busy:
            return
        text = self.symbol_var.get().strip()
        if not text:
            messagebox.showwarning("提示", "请输入币种代码，例如 XMR。", parent=self)
            return
        self.busy = True
        self.btn_fetch.configure(state="disabled")
        self.btn_add.configure(state="disabled")
        self.progress.start(12)
        self._set_preview("正在同时查询各平台，自动选历史最长（最长约 30 秒）...")
        threading.Thread(target=self._fetch_worker, args=(text, self.quote_var.get()), daemon=True).start()

    def _fetch_worker(self, text: str, quote: str) -> None:
        try:
            res = fetch_daily(text, quote, proxy=self.app.cfg.get("proxy", ""))
            self.after(0, lambda: self._fetch_done(res))
        except Exception as exc:
            self.after(0, lambda e=exc: self._fetch_error(e))

    def _fetch_done(self, res) -> None:
        self.busy = False
        self.progress.stop()
        self.btn_fetch.configure(state="normal")
        self.result = res
        base, _ = normalize_symbol(self.symbol_var.get())
        self.name_var.set((base + res.quote)[:8] if res.quote in ("USD", "USDT") else base[:8])
        text = (
            f"数据源：{res.provider}    {res.pair}    计价：{res.quote}\n"
            f"区间：{res.bars[0].date} ~ {res.bars[-1].date}    共 {len(res.bars)} 根日线\n"
            f"最新收盘：{res.bars[-1].close:g}\n"
            f"将写入：代码自动分配（397xxx），简称 {self.name_var.get()}"
        )
        self._set_preview(text)
        self.btn_add.configure(state="normal")

    def _fetch_error(self, exc: Exception) -> None:
        self.busy = False
        self.progress.stop()
        self.btn_fetch.configure(state="normal")
        self._set_preview(f"获取失败：\n{exc}")
        messagebox.showerror("获取失败", str(exc), parent=self)

    def add(self) -> None:
        if self.busy or not self.result:
            return
        name = self.name_var.get().strip().upper()
        if not name:
            messagebox.showwarning("提示", "请填写品种简称。", parent=self)
            return
        base, _ = normalize_symbol(self.symbol_var.get())
        try:
            self.app.manager.ensure_closed()  # type: ignore[union-attr]
        except Exception as exc:
            messagebox.showerror("无法添加", str(exc), parent=self)
            return
        try:
            inst = self.app.manager.add_instrument(  # type: ignore[union-attr]
                name, self.result.bars, base, self.result.quote,
                self.result.provider, self.result.pair,
            )
            self.app.manager.log(f"add {inst.code} {inst.name} {self.result.provider} {self.result.pair}")  # type: ignore[union-attr]
        except Exception as exc:
            messagebox.showerror("添加失败", str(exc), parent=self)
            return
        self.app.refresh()
        messagebox.showinfo(
            "添加成功",
            f"品种代码：{inst.code}\n简称：{inst.name}\nK线：{inst.bars} 根\n\n"
            f"启动通达信后，输入 {inst.code} 回车即可打开 K 线。",
            parent=self,
        )
        self.destroy()


class RestoreDialog(tk.Toplevel):
    def __init__(self, app: App):
        super().__init__(app)
        self.app = app
        self.title("还原备份")
        self.geometry("820x480")
        self.transient(app)
        self.grab_set()
        self._build()

    def _build(self) -> None:
        top = ttk.Frame(self, padding=(12, 10, 12, 4))
        top.pack(fill="x")
        ttk.Label(
            top,
            text="选择一个备份还原。还原会恢复到备份时的品种集合，之后新增的品种会被移除（还原前会自动再备份一次）。",
            foreground="#374151",
        ).pack(side="left")

        box = ttk.Frame(self, padding=(12, 4, 12, 4))
        box.pack(fill="both", expand=True)
        columns = ("time", "action", "codes", "files")
        self.tree = ttk.Treeview(box, columns=columns, show="headings", selectmode="browse")
        for col, text, width in (
            ("time", "时间", 170),
            ("action", "操作", 260),
            ("codes", "品种代码", 220),
            ("files", "文件数", 80),
        ):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor="center" if col != "action" else "w")
        vsb = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        bar = ttk.Frame(self, padding=(12, 6, 12, 12))
        bar.pack(fill="x")
        ttk.Button(bar, text="还原", command=self.restore).pack(side="left")
        ttk.Button(bar, text="打开备份目录", command=self.open_dir).pack(side="left", padx=8)
        ttk.Button(bar, text="取消", command=self.destroy).pack(side="right")

        self.items = self.app.manager.list_backups()  # type: ignore[union-attr]
        for b in self.items:
            codes = ", ".join(b["codes"])
            action = b["action"] or "(手动备份)"
            self.tree.insert("", "end", iid=str(b["path"]), values=(b["time"], action, codes, len(b["files"])))
        if self.items:
            self.tree.selection_set(str(self.items[0]["path"]))

    def open_dir(self) -> None:
        os.startfile(str(self.app.manager.backup_root))  # type: ignore[union-attr, attr-defined]

    def restore(self) -> None:
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先选择一个备份。", parent=self)
            return
        path = Path(sel[0])
        if not messagebox.askyesno(
            "确认还原",
            f"将恢复到：\n{path.name}\n\n之后新增的品种会被移除。是否继续？",
            parent=self,
        ):
            return
        try:
            self.app.manager.ensure_closed()  # type: ignore[union-attr]
            count = self.app.manager.restore_backup(path)  # type: ignore[union-attr]
        except Exception as exc:
            messagebox.showerror("还原失败", str(exc), parent=self)
            return
        self.app.refresh()
        messagebox.showinfo("还原完成", f"已还原 {count} 个日线文件。", parent=self)
        self.destroy()


def main() -> None:
    app = App()
    if not app.cfg.get("tdx_root"):
        messagebox.showwarning(
            "未找到通达信",
            "没有自动找到通达信安装目录。\n请在顶部选择包含 TdxW.exe 的文件夹，然后点“应用”。",
            parent=app,
        )
    app.mainloop()


if __name__ == "__main__":
    main()
