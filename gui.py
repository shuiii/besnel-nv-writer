"""Tkinter GUI replicating QMSL_IMEI&SN Writer V1.4 layout (622x590).

Uses the raw DIAG protocol implementation instead of QMSL_MSVC10R.dll.
Adds an explicit COM port selector and a Raw NV row for arbitrary NV access.
"""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Optional

from diag_protocol import DiagError, DiagPort, list_all_ports, open_serial
from nv_codec import CodecError
from writer import OpResult, Writer, WritePlan


def parse_hex_bytes(text: str) -> bytes:
    """Parse hex input leniently: ignore spaces/commas/colons and 0x, pad odd nibble count.

    Examples: '1' -> b'\\x01', '0A ff,7e' -> b'\\x0a\\xff\\x7e'.
    Raises ValueError with a user-friendly Chinese message on invalid characters.
    """
    s = text.strip().replace("0x", "").replace("0X", "")
    for sep in (" ", ",", ":", "-", "\t"):
        s = s.replace(sep, "")
    if not s:
        raise ValueError("Data (hex) 不能为空，例如填 01、1 或 08FF")
    if len(s) % 2 == 1:
        s = "0" + s
    try:
        return bytes.fromhex(s)
    except ValueError:
        raise ValueError(
            f"Data (hex) 格式不正确: {text!r}\n"
            "只能包含十六进制字符 0-9 / a-f（可带空格或逗号），例如: 01 或 1A2B"
        ) from None

APP_TITLE = "BESNEL IMEI & SN Writer"
APP_VERSION = "v1.2.0"
APP_BUILD = "2026-12-31"
APP_AUTHOR = "fly.fu@besnel.com"
APP_COMPANY = "BESNEL"
APP_COPYRIGHT = "Copyright (c) 2026 BESNEL. All rights reserved."
CHANGELOG = [
    ("v1.2.0", "2026-12-31", "新增关于对话框；界面布局优化"),
    ("v1.1.0", "2026-12-30", "新增 BSN 读写 (NV 6860)；Cal Flag 读 NV 2499；读号结果自动回填显示框；修复自定义 NV 写入与帧格式"),
    ("v1.0.0", "2026-12-29", "首个版本：纯 DIAG 协议实现 SN/IMEI/BT/WiFi 读写，无需 QMSL dll"),
]

DEFAULTS = {
    "write_sn": "12345678901234",
    "write_bsn": "12345678901234",
    "write_imei1": "123456789012345",
    "write_imei2": "123456789012345",
    "write_bt": "de1234567890",
    "write_mac": "1234567890ab",
    "read_sn": "12345678901234",
    "read_bsn": "12345678901234",
    "read_imei1": "123456789012345",
    "read_imei2": "123456789012345",
    "read_bt": "de1234567890",
    "read_mac": "1234567890ab",
}


class App:
    def __init__(self, root: tk.Tk, *, diag_port_factory=None, simulate: bool = False):
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("940x855")
        self.root.resizable(True, False)
        self.simulate = simulate
        self.diag_port_factory = diag_port_factory
        self._msg_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._running = False

        self._build_ui()
        self.root.after(60, self._poll)

    def _build_ui(self) -> None:
        top = ttk.Frame(self.root, padding=(12, 8))
        top.pack(fill="x")
        ttk.Label(top, text=APP_TITLE, font=("Arial", 16, "bold")).pack(side="left", padx=(0, 20))
        # 右上角按钮组：About 必须先 pack(side="right") 才能位于最右侧
        ttk.Button(top, text="关于 / About", width=12, command=self._show_about).pack(side="right", padx=(12, 0))
        self.port_var = tk.StringVar()
        ports = list_all_ports()
        self.port_var.set(ports[0] if ports else "COM")
        ttk.Button(top, text="Refresh", command=self._refresh_ports, width=7).pack(side="right", padx=(0, 4))
        self.port_combo = ttk.Combobox(top, textvariable=self.port_var, values=ports, width=12)
        self.port_combo.pack(side="right")
        self.port_combo.bind("<<ComboboxSelected>>", lambda _e: self._update_port_desc())
        ttk.Label(top, text="DIAG COM:").pack(side="right", padx=(12, 2))

        self.port_desc_var = tk.StringVar()
        port_desc = ttk.Label(self.root, textvariable=self.port_desc_var, foreground="#555555", padding=(12, 0))
        port_desc.pack(fill="x")
        self._update_port_desc()

        conn = ttk.Frame(self.root, padding=(12, 4))
        conn.pack(fill="x")
        ttk.Label(conn, text="Baud:").pack(side="left")
        self.baud_var = tk.StringVar(value="115200")
        ttk.Entry(conn, textvariable=self.baud_var, width=7).pack(side="left", padx=(2, 10))
        ttk.Label(conn, text="SPC (默认000000):").pack(side="left")
        self.spc_var = tk.StringVar(value="000000")
        ttk.Entry(conn, textvariable=self.spc_var, width=8).pack(side="left", padx=(2, 10))
        self.commit_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(conn, text="写完后写NV453并复位手机(可选)", variable=self.commit_var).pack(side="left", padx=(4, 0))

        body = ttk.Frame(self.root, padding=(12, 4))
        body.pack(fill="x")

        self.write_vars: dict[str, tk.BooleanVar] = {}
        self.write_entries: dict[str, tk.Entry] = {}
        self.write_states: dict[str, tk.Label] = {}
        self.read_vars: dict[str, tk.BooleanVar] = {}
        self.read_entries: dict[str, tk.Entry] = {}
        self.read_states: dict[str, tk.Label] = {}

        items = [
            ("sn", "SN:", 14),
            ("bsn", "BSN:", 32),
            ("imei1", "IMEI_1:", 15),
            ("imei2", "IMEI_2:", 15),
            ("bt", "BT:", 12),
            ("mac", "WIFI:", 12),
        ]

        body.columnconfigure(0, weight=1, uniform="item")
        body.columnconfigure(1, weight=1, uniform="item")

        wbox = ttk.LabelFrame(body, text="Write Item", padding=8)
        wbox.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        rbox = ttk.LabelFrame(body, text="Read Item", padding=8)
        rbox.grid(row=0, column=1, sticky="nsew")

        for idx, (key, label, _maxlen) in enumerate(items):
            wv = tk.BooleanVar(value=False)
            self.write_vars[key] = wv
            ttk.Checkbutton(wbox, text=label, variable=wv, width=8).grid(row=idx, column=0, sticky="w", pady=3)
            we = tk.Entry(wbox, width=20)
            we.insert(0, DEFAULTS["write_" + key])
            we.grid(row=idx, column=1, padx=4, pady=3)
            self.write_entries[key] = we
            ws = tk.Label(wbox, text="skip", width=5, fg="grey")
            ws.grid(row=idx, column=2, pady=3)
            self.write_states[key] = ws

            rv = tk.BooleanVar(value=False)
            self.read_vars[key] = rv
            ttk.Checkbutton(rbox, text=label.rstrip(":"), variable=rv, width=8).grid(row=idx, column=0, sticky="w", pady=3)
            re_ = tk.Entry(rbox, width=20)
            re_.insert(0, DEFAULTS["read_" + key])
            re_.grid(row=idx, column=1, padx=4, pady=3)
            self.read_entries[key] = re_
            rs = tk.Label(rbox, text="skip", width=5, fg="grey")
            rs.grid(row=idx, column=2, pady=3)
            self.read_states[key] = rs

        self.read_other_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(rbox, text="Other (SW/CK/Cal)", variable=self.read_other_var).grid(
            row=len(items), column=0, columnspan=3, sticky="w", pady=(6, 0)
        )
        self.read_states["other"] = tk.Label(rbox, text="skip", width=5, fg="grey")
        self.read_states["other"].grid(row=len(items), column=2, pady=(6, 0))

        raw = ttk.LabelFrame(self.root, text="Raw NV (custom DIAG item)", padding=8)
        raw.pack(fill="x", padx=12, pady=(6, 0))
        raw.columnconfigure(3, weight=1)

        ttk.Label(raw, text="NV ID:").grid(row=0, column=0, sticky="w")
        self.nv_id = ttk.Entry(raw, width=8)
        self.nv_id.insert(0, "550")
        self.nv_id.grid(row=0, column=1, padx=(2, 8), sticky="w")

        ttk.Label(raw, text="Data(hex):").grid(row=0, column=2, sticky="w")
        self.nv_data = ttk.Entry(raw)
        self.nv_data.grid(row=0, column=3, padx=(2, 8), sticky="ew")

        self.nv_ext = tk.BooleanVar(value=False)
        ttk.Checkbutton(raw, text="EXT", variable=self.nv_ext).grid(row=0, column=4, padx=(0, 4))
        ttk.Label(raw, text="Ctx:").grid(row=0, column=5, sticky="e")
        self.nv_ctx = ttk.Entry(raw, width=4)
        self.nv_ctx.insert(0, "0")
        self.nv_ctx.grid(row=0, column=6, padx=(2, 8))

        self.read_nv_btn = ttk.Button(raw, text="Read NV", width=10, command=lambda: self._raw_nv(False))
        self.read_nv_btn.grid(row=0, column=7, padx=(0, 4), sticky="e")
        self.write_nv_btn = ttk.Button(raw, text="Write NV", width=10, command=lambda: self._raw_nv(True))
        self.write_nv_btn.grid(row=0, column=8, sticky="e")

        ttk.Label(
            raw,
            text="提示: hex 可只填数字（如 1 自动按 01 写入，数据不足部分补 00）；status=5 表示该项尚未写入，写入后自动激活。NV 550 请勾 EXT (Ctx 0/1 = 卡1/卡2)。",
            foreground="#666666",
            wraplength=840,
            justify="left",
        ).grid(row=1, column=0, columnspan=9, sticky="w", pady=(6, 0))

        msg = ttk.Frame(self.root, padding=(12, 6))
        msg.pack(fill="x")
        self.message_label = tk.Label(msg, text="Message:", anchor="w", justify="left", wraplength=890, font=("Arial", 10))
        self.message_label.pack(side="left")

        log_frame = ttk.Frame(self.root, padding=(12, 0))
        log_frame.pack(fill="both", expand=True)
        self.memo = tk.Text(log_frame, width=60, height=12, state="disabled")
        self.memo.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(log_frame, orient="vertical", command=self.memo.yview)
        self.memo.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="left", fill="y")
        btns = ttk.Frame(log_frame, padding=(8, 0))
        btns.pack(side="right", fill="y")
        self.start_btn = ttk.Button(btns, text="START", width=12, command=self._start)
        self.start_btn.pack(pady=(4, 6))
        ttk.Button(btns, text="Exit", width=12, command=self.root.destroy).pack()
        ttk.Button(btns, text="Save Log", width=12, command=self._save_log).pack(pady=(6, 0))

    def _port_description(self, port_name: str) -> str:
        try:
            import serial.tools.list_ports
            for info in serial.tools.list_ports.comports():
                if info.device == port_name:
                    return info.description or ""
        except Exception:  # noqa: BLE001
            pass
        return ""

    def _update_port_desc(self) -> None:
        desc = self._port_description(self.port_var.get().strip())
        self.port_desc_var.set(f"当前端口: {desc}" if desc else "")

    def _refresh_ports(self) -> None:
        ports = list_all_ports()
        self.port_combo["values"] = ports
        if ports:
            self.port_var.set(ports[0])
        self._update_port_desc()

    def _append_log(self, text: str) -> None:
        self._msg_queue.put(("log", text))

    def _set_state(self, key: str, state: str) -> None:
        self._msg_queue.put(("state", (key, state)))

    def _set_message(self, text: str) -> None:
        self._msg_queue.put(("message", text))

    def _poll(self) -> None:
        while True:
            try:
                kind, payload = self._msg_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self.memo.configure(state="normal")
                self.memo.insert("end", str(payload) + "\n")
                self.memo.see("end")
                self.memo.configure(state="disabled")
            elif kind == "state":
                key, state = payload  # type: ignore[misc]
                color = {"run": "blue", "pass": "green", "fail": "red", "skip": "grey"}.get(state, "black")
                lbl = None
                if key.startswith("write_"):
                    lbl = self.write_states.get(key[6:])
                elif key.startswith("read_"):
                    short = key[5:]
                    lbl = self.read_states.get(short)
                    if lbl is None and short in ("sw_ver", "ck_ver", "cal_flag"):
                        lbl = self.read_states.get("other")
                if lbl is not None:
                    lbl.configure(text=state, fg=color)
            elif kind == "message":
                self.message_label.configure(text=str(payload))
            elif kind == "entry":
                key, value = payload  # type: ignore[misc]
                # Writer keys are 'read_sn'/'read_imei1'/...; read_entries keys are 'sn'/'imei1'/...
                if key.startswith("read_") and key[5:] in self.read_entries:
                    entry = self.read_entries[key[5:]]
                    entry.delete(0, "end")
                    entry.insert(0, str(value))
            elif kind == "popup":
                level, title, text = payload  # type: ignore[misc]
                {"info": messagebox.showinfo, "warning": messagebox.showwarning, "error": messagebox.showerror}[level](
                    title, text
                )
        self.root.after(60, self._poll)

    def _open_port(self, *, port_name: str, baud: int, spc: str) -> DiagPort:
        if self.diag_port_factory is not None:
            port = self.diag_port_factory()
        elif self.simulate:
            from simulator import DiagSimulator
            self._sim = DiagSimulator(inject_async=True)
            port = self._sim.start()
        else:
            if not port_name or port_name == "COM":
                raise RuntimeError("请先选择 DIAG 串口（例如 Qualcomm HS-USB Diagnostics 901D / 9006）")
            port = open_serial(port_name, baudrate=baud)
        if spc:
            port.spc_unlock(spc)
            self._append_log("SPC unlock OK")
        return port

    def _conn_params(self) -> tuple[str, int, str]:
        port_name = self.port_var.get().strip()
        try:
            baud = int(self.baud_var.get().strip() or "115200")
        except ValueError:
            baud = 115200
        return port_name, baud, self.spc_var.get().strip()

    def _start(self) -> None:
        if self._running:
            return
        # Snapshot all Tk variables/widgets on the main thread before starting worker thread.
        plan = WritePlan()
        for key in ("sn", "bsn", "imei1", "imei2", "bt", "mac"):
            if self.write_vars[key].get():
                setattr(plan, "write_" + key, self.write_entries[key].get().strip())
            if self.read_vars[key].get():
                setattr(plan, "read_" + key, True)
        plan.read_other = self.read_other_var.get()
        plan.commit = self.commit_var.get() and any(
            getattr(plan, "write_" + k) for k in ("sn", "bsn", "imei1", "imei2", "bt", "mac")
        )
        conn = self._conn_params()

        self._running = True
        self.start_btn.configure(state="disabled")
        for lbl in list(self.write_states.values()) + list(self.read_states.values()):
            lbl.configure(text="skip", fg="grey")
        thread = threading.Thread(target=self._worker, args=(plan, conn), daemon=True)
        thread.start()

    def _worker(self, plan: WritePlan, conn: tuple[str, int, str]) -> None:
        port: Optional[DiagPort] = None
        try:
            self._set_message("Init Phone...")
            port = self._open_port(port_name=conn[0], baud=conn[1], spc=conn[2])
            self._set_message("Connect... OK")
            writer = Writer(port, log_fn=self._append_log, state_fn=self._set_state, result_log="result.log")
            results = writer.execute(plan)
            failed = [r for r in results if not r.ok]
            self._set_message("Fail" if failed else "OK")
            read_vals: list[str] = []
            for r in results:
                if r.value is not None:
                    self._msg_queue.put(("entry", (r.key, r.value)))
                    if r.key.startswith("read_"):
                        read_vals.append(f"{r.key[5:]}={r.value}")
                if not r.ok:
                    self._append_log(f"{r.key}: {r.message}")
            if read_vals and not failed:
                self._set_message("OK | " + ", ".join(read_vals))
        except Exception as exc:  # noqa: BLE001
            self._set_message("Fail")
            self._append_log(f"Error: {exc}")
        finally:
            if port is not None:
                port.close()
            if getattr(self, "_sim", None) is not None:
                self._sim.stop()
                self._sim = None
            self._running = False
            self.root.after(0, lambda: self.start_btn.configure(state="normal"))

    def _raw_nv(self, write: bool) -> None:
        if self._running:
            return
        try:
            nv_id = int(self.nv_id.get().strip(), 0)
            ext = self.nv_ext.get()
            ctx = int(self.nv_ctx.get().strip() or "0", 0)
            data = parse_hex_bytes(self.nv_data.get()) if write else None
        except ValueError as exc:
            messagebox.showerror("输入格式错误 / Input error", str(exc))
            return

        conn = self._conn_params()

        def task():
            port = None
            try:
                port = self._open_port(port_name=conn[0], baud=conn[1], spc=conn[2])
                if write:
                    payload_data = data or b""
                    r = port.nv_write(nv_id, payload_data, ext=ext, context=ctx)
                    self._append_log(f"NV Write 0x{nv_id:04x} status: {r.status} data: {payload_data.hex().upper()}")
                    # Read back to confirm activation and show what is actually stored
                    rb = port.nv_read(nv_id, ext=ext, context=ctx)
                    show_n = max(len(payload_data), 16)
                    show_n = min(show_n, 64, len(rb.data))
                    self._append_log(f"NV Read back 0x{nv_id:04x} status: {rb.status} data[:{show_n}]: {rb.data[:show_n].hex().upper()}")
                    self._set_message(f"NV {nv_id} 写入成功并已激活")
                    self._msg_queue.put(("popup", ("info", "Write NV 成功", f"NV {nv_id} (0x{nv_id:04x}) 写入成功并已激活。\n\n写入数据: {payload_data.hex().upper()}\n回读前 {show_n} 字节: {rb.data[:show_n].hex().upper()}")))
                else:
                    r = port.nv_read(nv_id, ext=ext, context=ctx)
                    data_hex = r.data.hex().upper()
                    self._append_log(f"NV Read 0x{nv_id:04x} status: {r.status} data: {data_hex}")
                    self._set_message(f"NV {nv_id} 读取成功 status=0")
                    self._msg_queue.put(("popup", ("info", "Read NV 结果", f"NV {nv_id} (0x{nv_id:04x}) EXT={ext} Ctx={ctx}\nstatus = {r.status} (OK)\n\n前 64 字节 hex:\n{r.data[:64].hex(' ').upper()}\n\n(完整回包 item_data 共 {len(r.data)} 字节，详见日志)")))
            except DiagError as exc:
                if exc.nv_status == 5 and not write:
                    msg = (
                        f"NV {nv_id} (0x{nv_id:04x}) status=5 (NV_NOTACTIVE_S)\n"
                        "含义：该项在基带里还没有创建（从未写过值），不是通信故障。\n"
                        "处理方法：直接在上方 Data(hex) 输入要写的数据（如 01），点击 Write NV 写入后即自动激活。"
                    )
                    self._append_log(msg.replace("\n", " "))
                    self._set_message(f"NV {nv_id} 尚未写入 (status=5)，写入即可激活")
                    self._msg_queue.put(("popup", ("warning", "NV 尚未激活 (status=5)", msg)))
                else:
                    self._append_log(f"NV error: {exc}")
                    self._set_message(f"NV {nv_id} 操作失败")
                    self._msg_queue.put(("popup", ("error", "NV 操作失败", str(exc))))
            except Exception as exc:  # noqa: BLE001
                self._append_log(f"NV error: {exc}")
                self._set_message(f"NV {nv_id} 操作异常")
                self._msg_queue.put(("popup", ("error", "NV 操作异常", str(exc))))
            finally:
                if port is not None:
                    port.close()
                if getattr(self, "_sim", None) is not None:
                    self._sim.stop()
                    self._sim = None
                self._running = False
                self.root.after(0, lambda: self.start_btn.configure(state="normal"))

        self._running = True
        self.start_btn.configure(state="disabled")
        self.read_nv_btn.configure(state="disabled")
        self.write_nv_btn.configure(state="disabled")

        def wrapped():
            try:
                task()
            finally:
                self.root.after(0, lambda: (
                    self.read_nv_btn.configure(state="normal"),
                    self.write_nv_btn.configure(state="normal"),
                ))

        threading.Thread(target=wrapped, daemon=True).start()

    def _show_about(self) -> None:
        """Modal about dialog: author / version / changelog."""
        win = tk.Toplevel(self.root)
        win.title("关于 / About")
        win.resizable(False, False)
        win.transient(self.root)
        win.configure(padx=4, pady=4)

        frm = ttk.Frame(win, padding=(28, 20))
        frm.pack(fill="both", expand=True)

        ttk.Label(frm, text="BESNEL", font=("Arial", 22, "bold"), foreground="#1a3f7a").pack()
        ttk.Label(frm, text="IMEI & SN Writer", font=("Arial", 13)).pack(pady=(0, 12))

        info = ttk.Frame(frm)
        info.pack()
        rows = [
            ("版本 / Version:", f"{APP_VERSION} (Build {APP_BUILD})"),
            ("作者 / Author:", APP_AUTHOR),
            ("公司 / Company:", APP_COMPANY),
        ]
        for idx, (k, v) in enumerate(rows):
            ttk.Label(info, text=k, font=("Arial", 10, "bold")).grid(row=idx, column=0, sticky="w", padx=(0, 8), pady=2)
            ttk.Label(info, text=v, font=("Arial", 10)).grid(row=idx, column=1, sticky="w", pady=2)

        clog = ttk.LabelFrame(frm, text="更新记录 / Changelog", padding=8)
        clog.pack(fill="x", pady=(14, 0))
        for ver, date, desc in CHANGELOG:
            ttk.Label(clog, text=f"{ver} ({date})", font=("Arial", 9, "bold"), foreground="#555555").pack(anchor="w")
            ttk.Label(clog, text=f"    {desc}", font=("Arial", 9), wraplength=380, justify="left").pack(anchor="w")

        ttk.Label(frm, text=APP_COPYRIGHT, font=("Arial", 8), foreground="#888888").pack(pady=(10, 0))
        ttk.Button(frm, text="确定 / OK", width=12, command=win.destroy).pack(pady=(10, 0))

        # 模态 + 居中于主窗口
        win.grab_set()
        win.update_idletasks()
        w, h = win.winfo_reqwidth(), win.winfo_reqheight()
        x = self.root.winfo_x() + (self.root.winfo_width() - w) // 2
        y = self.root.winfo_y() + (self.root.winfo_height() - h) // 2
        win.geometry(f"+{max(x, 0)}+{max(y, 0)}")

    def _save_log(self) -> None:
        path = filedialog.asksaveasfilename(defaultextension=".log", initialfile="result.log")
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(self.memo.get("1.0", "end"))


def main(*, simulate: bool = False) -> None:
    root = tk.Tk()
    App(root, simulate=simulate)
    root.mainloop()


if __name__ == "__main__":
    main()
