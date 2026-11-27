import hashlib
import json
import os
import queue
import shutil
import threading
import tkinter as tk
import uuid
from pathlib import Path
from tkinter import colorchooser, filedialog, messagebox, ttk
from types import SimpleNamespace

from PIL import Image, ImageDraw, ImageTk
import pystray

import engine
from auto_calibration import locate, remember_layout
from auto_palette import MAX_AUTO_COLORS, infer_palette, verify_plain_pen

TEMPLATES = Path(__file__).parent / "templates"
USER_TEMPLATES = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "MCPaintPrinter" / "Layouts"


def user_layout(size):
    return USER_TEMPLATES / f"{size[0]}x{size[1]}"


class Printer:
    def __init__(self, root):
        self.root = root
        root.title("MCPaint Printer")
        root.geometry("1220x800")
        root.minsize(890, 650)
        self.config = tk.StringVar(value=str(Path(os.environ["APPDATA"]) /
            "PrismLauncher/instances/1222212/minecraft/config/mcpfabric.config.json"))
        self.width = tk.StringVar(value="160")
        self.height = tk.StringVar(value="240")
        self.focal = tk.StringVar()
        self.status = tk.StringVar(value="Создай или открой задание.")
        self.job_name = tk.StringVar(value="Задание не открыто")
        self.job = None
        self.auto_colors = tk.StringVar(value=str(MAX_AUTO_COLORS))
        self.corners = []
        self.colors = []
        self.mode = None
        self.points = []
        self.pending_color = None
        self.busy = False
        self.stop = threading.Event()
        self.events = queue.Queue()
        self.images = {}
        self.tray = None

        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TFrame", background="#eef2f7")
        style.configure("TLabel", background="#eef2f7", foreground="#1a2940")
        style.configure("TButton", padding=(9, 6))
        style.configure("Accent.TButton", background="#265bd8", foreground="white")
        style.map("Accent.TButton", background=[("active", "#1948b9")])
        style.configure("TNotebook.Tab", padding=(10, 7))

        frame = ttk.Frame(root, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="MCPaint Printer", font=("Segoe UI", 21, "bold")).pack(anchor="w", pady=(0, 12))
        toolbar = ttk.Frame(frame)
        toolbar.pack(fill="x")
        for caption, command in (
            ("Быстрый старт", self.quick_start), ("Новое задание", self.new_job), ("Открыть задание", self.open_job),
            ("Подключение", self.pick_config), ("Снимок Minecraft", self.capture),
        ):
            ttk.Button(toolbar, text=caption, command=command).pack(side="left", padx=(0, 6))
        ttk.Label(toolbar, textvariable=self.job_name).pack(side="left", padx=8)

        split = ttk.Panedwindow(frame, orient="horizontal")
        split.pack(fill="both", expand=True, pady=12)
        views = ttk.Notebook(split)
        split.add(views, weight=4)
        self.live = tk.Canvas(views, bg="#17191c", highlightthickness=0)
        self.preview = tk.Canvas(views, bg="#17191c", highlightthickness=0)
        views.add(self.live, text="Minecraft")
        views.add(self.preview, text="Предпросмотр")
        self.views = views
        for canvas in (self.live, self.preview):
            canvas.bind("<Configure>", lambda event, c=canvas: self.draw_image(c))
        self.live.bind("<Button-1>", self.mark)

        sidebar = ttk.Frame(split, padding=(10, 0))
        split.add(sidebar, weight=1)
        actions = ttk.Frame(sidebar)
        actions.pack(side="bottom", fill="x", pady=(12, 0))
        ttk.Button(actions, text="Печать / продолжить", style="Accent.TButton",
                   command=lambda: self.print_job(525000)).pack(fill="x")
        row = ttk.Frame(actions)
        row.pack(fill="x", pady=(6, 0))
        ttk.Button(row, text="Тест 12 кликов", command=lambda: self.print_job(12)).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Пауза", command=self.pause).pack(side="left", fill="x", expand=True, padx=(6, 0))
        ttk.Button(actions, text="Свернуть в трей", command=self.hide_in_tray).pack(fill="x", pady=(6, 0))

        settings = ttk.Notebook(sidebar)
        settings.pack(fill="both", expand=True)
        controls = ttk.Frame(settings, padding=12)
        canvas_page = ttk.Frame(settings, padding=12)
        settings.add(controls, text="Палитра")
        settings.add(canvas_page, text="Холст")
        grid = ttk.Frame(canvas_page)
        grid.pack(fill="x", pady=(0, 12))
        for i, (label, value) in enumerate((("Ширина, px", self.width), ("Высота, px", self.height),
                                             ("Фокус, px", self.focal))):
            ttk.Label(grid, text=label).grid(row=i, column=0, sticky="w", pady=3)
            ttk.Entry(grid, width=10, textvariable=value).grid(row=i, column=1, padx=8)
        ttk.Button(canvas_page, text="Автокалибровка", command=lambda: self.capture(automatic=True)).pack(fill="x")
        ttk.Button(canvas_page, text="Отметить углы и проверить", command=self.mark_corners).pack(fill="x", pady=6)
        ttk.Button(canvas_page, text="Запомнить раскладку холста", command=self.save_layout).pack(fill="x")

        ttk.Button(controls, text="Открыть PNG или JPG", command=self.pick_source).pack(fill="x")
        palette_options = ttk.Frame(controls)
        palette_options.pack(fill="x", pady=8)
        ttk.Label(palette_options, text="Оттенков").pack(side="left")
        ttk.Spinbox(palette_options, from_=2, to=MAX_AUTO_COLORS, textvariable=self.auto_colors, width=4).pack(side="left", padx=6)
        ttk.Button(palette_options, text="Автопалитра", command=self.make_auto_palette).pack(side="left")
        palette_box = ttk.Frame(controls)
        palette_box.pack(fill="both", expand=True, pady=(0, 8))
        self.palette_list = tk.Listbox(palette_box, height=6, exportselection=False,
                                       font=("Consolas", 11), relief="flat", highlightthickness=0)
        scrollbar = ttk.Scrollbar(palette_box, orient="vertical", command=self.palette_list.yview)
        self.palette_list.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.palette_list.pack(side="left", fill="both", expand=True)
        ttk.Button(controls, text="Добавить цвет из ячейки", command=lambda: self.add_color(1)).pack(fill="x")
        ttk.Button(controls, text="Добавить цвет с круга HSV", command=lambda: self.add_color(2)).pack(fill="x", pady=4)
        ttk.Button(controls, text="Убрать выбранный цвет", command=self.remove_color).pack(fill="x")
        ttk.Button(controls, text="Посмотреть будущую картину", command=self.open_preview).pack(fill="x", pady=(8, 0))
        ttk.Label(frame, textvariable=self.status, wraplength=950).pack(anchor="w")
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(80, self.poll)

    def ready(self, job=True):
        if self.busy:
            self.status.set("Дождись окончания операции или нажми «Пауза».")
            return False
        if job and self.job is None:
            self.status.set("Сначала создай или открой задание.")
            return False
        return True

    def launch(self, operation, done):
        self.busy = True
        self.stop.clear()

        def worker():
            try:
                self.events.put(("done", (done, operation())))
            except Exception as exc:
                self.events.put(("error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def hide_in_tray(self):
        if self.tray is not None:
            self.root.withdraw()
            return
        image = Image.new("RGBA", (64, 64))
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((3, 3, 61, 61), 13, fill="#265bd8")
        draw.rectangle((17, 17, 46, 46), outline="white", width=4)
        draw.rectangle((29, 29, 35, 35), fill="white")

        def post(action):
            return lambda *_: self.events.put((action, None))

        icon = pystray.Icon("mcpaint_printer", image, "MCPaint Printer", pystray.Menu(
            pystray.MenuItem("Открыть", post("tray-open"), default=True),
            pystray.MenuItem("Пауза печати", post("tray-pause")),
            pystray.MenuItem("Выход", post("tray-exit")),
        ))
        self.tray = icon

        def setup(tray):
            try:
                tray.visible = True
                self.events.put(("tray-ready", None))
            except Exception as exc:
                self.events.put(("tray-error", str(exc)))
                tray.stop()

        def run():
            try:
                icon.run(setup)
            except Exception as exc:
                self.events.put(("tray-error", str(exc)))

        threading.Thread(target=run, daemon=True).start()

    def show_from_tray(self):
        self.root.deiconify()
        self.root.lift()

    def poll(self):
        while not self.events.empty():
            kind, payload = self.events.get_nowait()
            if kind.startswith("tray-"):
                if kind == "tray-open":
                    self.show_from_tray()
                elif kind == "tray-ready":
                    self.root.withdraw()
                elif kind == "tray-pause":
                    self.pause()
                elif kind == "tray-exit":
                    if not self.busy:
                        self.close()
                        return
                    self.pause()
                    self.show_from_tray()
                elif kind == "tray-error":
                    self.tray = None
                    self.status.set(f"Не удалось открыть значок в трее. {payload}")
                continue
            if kind == "progress":
                if not self.stop.is_set():
                    self.status.set(payload)
                continue
            self.busy = False
            if kind == "error":
                self.status.set(payload)
                if self.root.state() == "withdrawn" and self.tray is not None:
                    if self.tray.HAS_NOTIFICATION:
                        self.tray.notify(payload, "Печать остановлена")
                else:
                    messagebox.showerror("Операция остановлена", payload)
            else:
                callback, result = payload
                callback(result)
        self.root.after(80, self.poll)

    def close(self):
        if self.busy:
            self.pause()
            self.status.set("Пауза запрошена. Закрой окно после остановки.")
        else:
            if self.tray is not None:
                self.tray.stop()
                self.tray = None
            self.root.destroy()

    def pause(self):
        if self.busy:
            self.stop.set()
            self.status.set("Остановка после текущего клика…")

    def store_settings(self):
        engine.save(self.job / "printer.json", {
            "width": self.width.get(), "height": self.height.get(),
            "focal": self.focal.get(), "colors": self.colors,
        })

    def new_job(self):
        if not self.ready(False):
            return
        folder = filedialog.askdirectory(title="Папка для нового задания")
        if folder:
            target = Path(folder) / ("MCPaint-" + uuid.uuid4().hex[:8])
            target.mkdir()
            self.use_job(target)

    def open_job(self):
        if not self.ready(False):
            return
        folder = filedialog.askdirectory(title="Папка задания MCPaint")
        if folder:
            self.use_job(Path(folder))

    def use_job(self, folder):
        self.job = folder
        self.mode = None
        self.corners = []
        self.colors = []
        self.job_name.set(folder.name)
        self.images.clear()
        path = folder / "printer.json"
        if path.exists():
            saved = engine.load(path)
            for item, variable in (("width", self.width), ("height", self.height), ("focal", self.focal)):
                variable.set(saved[item])
            self.colors = saved["colors"]
        else:
            self.width.set("160")
            self.height.set("240")
            self.focal.set("")
        self.update_colors()
        self.show(self.live, folder / "capture.png")
        self.show(self.preview, folder / "preview.png")
        self.status.set("Задание открыто. Для нового холста сделай снимок Minecraft.")

    def pick_config(self):
        if self.ready(False):
            path = filedialog.askopenfilename(filetypes=[("MCP Fabric config", "*.json")])
            if path:
                self.config.set(path)
                self.status.set("Конфигурация MCP Fabric выбрана.")

    def show(self, canvas, path):
        if path.exists():
            with Image.open(path) as image:
                self.images[canvas] = image.convert("RGB")
        self.draw_image(canvas)

    def draw_image(self, canvas):
        canvas.delete("all")
        source = self.images.get(canvas)
        if source is None:
            return
        width, height = max(2, canvas.winfo_width()), max(2, canvas.winfo_height())
        scale = min(width / source.width, height / source.height)
        size = (max(1, round(source.width * scale)), max(1, round(source.height * scale)))
        left, top = (width - size[0]) / 2, (height - size[1]) / 2
        canvas.image = ImageTk.PhotoImage(source.resize(size, Image.Resampling.NEAREST))
        canvas.dimensions = (left, top, size[0] / source.width, size[1] / source.height)
        canvas.create_image(left, top, image=canvas.image, anchor="nw")
        if canvas == self.live:
            for i, (x, y) in enumerate(self.points if self.mode else self.corners):
                cx, cy = left + x * canvas.dimensions[2], top + y * canvas.dimensions[3]
                canvas.create_oval(cx-4, cy-4, cx+4, cy+4, fill="#ffa23b", outline="")
                canvas.create_text(cx+10, cy-10, text=str(i+1), fill="#ffffff")

    def capture(self, automatic=False, after=None):
        if not self.ready():
            return
        path, job = self.config.get(), self.job
        self.status.set("Получаю снимок Minecraft…")

        def operation():
            bridge = engine.Bridge(path)
            state = engine.play_state(bridge)
            if state.get("screen") == "pause":
                raise RuntimeError(engine.FOCUS_PAUSE)
            if not state.get("inWorld") or state.get("screen") != "none" or state.get("paused"):
                raise RuntimeError("Открой холст и закрой чат или другое открытое окно Minecraft.")
            pose = bridge.scene()
            frame = bridge.shot()
            old_path = job / "capture.json"
            old = engine.load(old_path) if old_path.exists() else {}
            size = list(frame.shape[:2][::-1])
            unchanged = old.get("pose") == pose and old.get("frame") == size
            ident = old["id"] if unchanged else uuid.uuid4().hex
            engine.write_image(job / "capture.png", frame)
            engine.save(old_path, {"pose": pose, "frame": size, "id": ident})
            return size, unchanged

        def done(result):
            size, unchanged = result
            self.mode = None
            self.corners = []
            if not self.focal.get():
                self.focal.set(str(round(447.8 * size[1] / 991, 2)))
            self.show(self.live, job / "capture.png")
            self.views.select(self.live)
            self.status.set("Снимок готов. Отметь углы холста. При смене ракурса заново отметь цвета.")
            if automatic:
                self.auto_calibrate(after)


        self.launch(operation, done)

    def auto_calibrate(self, after=None):
        job, config = self.job, self.config.get()
        try:
            size = [int(self.width.get()), int(self.height.get())]
            focal = float(self.focal.get().replace(",", "."))
        except ValueError:
            self.status.set("Введи размер и фокус числами.")
            return
        self.status.set("Ищу панели MCPaint и проверяю наведение…")

        def operation():
            frame = engine.read_image(job / "capture.png")
            local = user_layout(size)
            candidates = [TEMPLATES, local] if size == [160, 240] else [local]
            error = "Сначала откалибруй этот размер вручную и запомни раскладку."
            for folder in candidates:
                if not (folder / "layout.json").exists():
                    continue
                try:
                    corners, _ = locate(frame, folder, size)
                    break
                except (RuntimeError, ValueError) as exc:
                    error = str(exc)
            else:
                raise RuntimeError(error)
            args = SimpleNamespace(job=job, size=size, focal=focal,
                                   corners=[v for point in corners for v in point])
            engine.calibrate(engine.Bridge(config), args)
            return corners

        def done(corners):
            self.corners = corners
            self.store_settings()
            self.draw_image(self.live)
            self.status.set("Автокалибровка прошла. Проверены пять точек. "
                            "При смене ракурса заново отметь цвета.")
            if after:
                after()

        self.launch(operation, done)

    def mark_corners(self):
        if not self.ready() or self.live not in self.images:
            return
        self.mode = "corners"
        self.points = []
        self.views.select(self.live)
        self.draw_image(self.live)
        self.status.set("Кликни по внутренним углам: верхний левый, верхний правый, нижний правый, нижний левый.")

    def save_layout(self):
        if not self.ready() or self.live not in self.images:
            return
        try:
            cal = engine.load(self.job / "calibration.json")
            shot = engine.load(self.job / "capture.json")
            if cal["capture_id"] != shot["id"] or cal["canvas"] != [int(self.width.get()), int(self.height.get())]:
                raise ValueError("Сначала откалибруй текущий снимок и размер.")
        except (OSError, ValueError, KeyError) as exc:
            self.status.set(str(exc))
            return
        self.mode = "panels"
        self.points = []
        self.views.select(self.live)
        self.draw_image(self.live)
        self.status.set("Отметь верхний левый и нижний правый углы левой панели, затем правой.")

    def add_color(self, clicks):
        if not self.ready() or self.live not in self.images:
            return
        _, color = colorchooser.askcolor(title="Выбери цвет для предпросмотра")
        if color:
            self.pending_color = color
            self.mode = clicks
            self.points = []
            self.views.select(self.live)
            self.status.set("Отметь ячейку цвета." if clicks == 1 else
                            "Отметь оттенок на кольце, затем точку яркости и насыщенности внутри квадрата.")

    def mark(self, event):
        if self.busy or self.mode is None:
            return
        left, top, sx, sy = self.live.dimensions
        x, y = round((event.x-left)/sx), round((event.y-top)/sy)
        source = self.images[self.live]
        if not (0 <= x < source.width and 0 <= y < source.height):
            return
        self.points.append([x, y])
        self.draw_image(self.live)
        if self.mode == "corners" and len(self.points) == 4:
            self.corners = self.points.copy()
            self.mode = None
            self.calibrate()
        elif self.mode == "panels" and len(self.points) == 4:
            self.mode = None
            cal = engine.load(self.job / "calibration.json")
            try:
                remember_layout(engine.read_image(self.job / "capture.png"), cal,
                                self.points, user_layout(cal["canvas"]))
                self.status.set("Раскладка сохранена. Для этого размера доступна автокалибровка.")
            except (ValueError, OSError) as exc:
                self.status.set(str(exc))
            self.draw_image(self.live)
        elif isinstance(self.mode, int) and len(self.points) == self.mode:
            rgb = [int(self.pending_color[i:i+2], 16) for i in (1, 3, 5)]
            entry = {"name": self.pending_color.upper(), "rgb": rgb, "clicks": self.points.copy(),
                     "capture_id": engine.load(self.job / "capture.json")["id"]}
            self.colors = [item for item in self.colors if item["name"] != entry["name"]]
            self.colors.append(entry)
            self.mode = None
            self.store_settings()
            self.update_colors()
            self.draw_image(self.live)
            self.status.set("Цвет добавлен. Добавь следующий или построй предпросмотр.")

    def calibrate(self):
        try:
            args = SimpleNamespace(job=self.job, size=[int(self.width.get()), int(self.height.get())],
                                   focal=float(self.focal.get().replace(",", ".")),
                                   corners=[v for point in self.corners for v in point])
        except ValueError:
            self.status.set("Введи размеры холста и фокус числами.")
            return
        config = self.config.get()
        self.store_settings()
        self.status.set("Проверяю наведение в пяти точках…")
        self.launch(lambda: engine.calibrate(engine.Bridge(config), args),
                    lambda _: self.status.set("Калибровка прошла. Проверь в игре режим «Ручка 1px»."))

    def update_colors(self):
        self.palette_list.delete(0, "end")
        for entry in self.colors:
            self.palette_list.insert("end", entry["name"])
            self.palette_list.itemconfig("end", foreground=entry["name"], background="#242424")

    def remove_color(self):
        if not self.ready():
            return
        selected = self.palette_list.curselection()
        if selected:
            self.colors.pop(selected[0])
            self.store_settings()
            self.update_colors()

    def quick_start(self):
        if not self.ready(False):
            return
        source = filedialog.askopenfilename(filetypes=[("Изображение", "*.png *.jpg *.jpeg")])
        if not source:
            return
        jobs = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "MCPaintPrinter" / "Jobs"
        folder = jobs / ("MCPaint-" + uuid.uuid4().hex[:8])
        folder.mkdir(parents=True)
        width, height = self.width.get(), self.height.get()
        self.use_job(folder)
        self.width.set(width)
        self.height.set(height)
        self.store_settings()
        shutil.copyfile(source, folder / "source-image")
        self.capture(automatic=True, after=self.make_auto_palette if (width, height) == ("160", "240") else None)

    def make_auto_palette(self):
        if not self.ready():
            return
        job = self.job
        try:
            capture = engine.load(job / "capture.json")
            size = [int(self.width.get()), int(self.height.get())]
            count = int(self.auto_colors.get())
            if not 2 <= count <= MAX_AUTO_COLORS:
                raise ValueError(f"Укажи от 2 до {MAX_AUTO_COLORS} оттенков.")
            if not (job / "source-image").exists():
                raise ValueError("Сначала открой изображение.")
        except (OSError, ValueError) as exc:
            self.status.set(f"Для автопалитры нужны снимок и картинка. {exc}")
            return
        self.status.set("Подбираю палитру и строю предпросмотр…")

        def operation():
            frame = engine.read_image(job / "capture.png")
            source = engine.read_image(job / "source-image")
            return infer_palette(frame, source, TEMPLATES, size, capture["id"], count)

        def done(colors):
            self.colors = colors
            self.store_settings()
            self.update_colors()
            self.plan()

        self.launch(operation, done)

    def pick_source(self):
        if self.ready():
            path = filedialog.askopenfilename(filetypes=[("Изображение", "*.png *.jpg *.jpeg")])
            if path:
                shutil.copyfile(path, self.job / "source-image")
                self.images.pop(self.preview, None)
                self.draw_image(self.preview)
                self.status.set("Изображение добавлено. Построй предпросмотр.")

    def open_preview(self):
        if not self.ready():
            return
        self.plan(measured=True)

    def plan(self, measured=False):
        if not self.ready():
            return
        source = self.job / "source-image"
        if not self.colors or not source.exists():
            self.status.set("Нужны изображение и хотя бы один цвет.")
            return
        try:
            size = [int(self.width.get()), int(self.height.get())]
        except ValueError:
            self.status.set("Введи размеры холста целыми числами.")
            return
        self.store_settings()
        palette = self.job / "palette.json"
        engine.save(palette, self.colors)
        args = SimpleNamespace(job=self.job, image=source, palette=palette, size=size)
        self.status.set("Строю предпросмотр…")

        def operation():
            plan_path = args.job / "plan.json"
            previous = engine.load(plan_path) if plan_path.exists() else None
            engine.make_plan(args)
            current = engine.load(plan_path)
            if previous and previous["size"] == current["size"]:
                old = {c["name"]: c for c in previous["colors"]}
                for entry in current["colors"]:
                    prior = old.get(entry["name"], {})
                    if prior.get("observed_rgb") is not None and all(
                        entry.get(key) == prior.get(key) for key in ("rgb", "clicks", "capture_id")
                    ) and entry.get("capture_id"):
                        entry["observed_rgb"] = prior["observed_rgb"]
                engine.save(plan_path, current)
            if measured:
                engine.render_preview(args.job / "preview.png", current, measured=True)
            return measured and any("observed_rgb" in c for c in current["colors"])

        def done(has_measurements):
            self.show(self.preview, self.job / "preview.png")
            self.views.select(self.preview)
            info = ("Использованы измеренные оттенки, где они есть."
                    if has_measurements else "Оттенки рассчитаны по палитре. Освещение в игре может их изменить.")
            self.status.set(f"Предпросмотр готов. {info}")

        self.launch(operation, done)

    def print_job(self, limit):
        if not self.ready():
            return
        if not (self.job / "calibration.json").exists():
            self.status.set("Холст не откалиброван. Наведи камеру на холст Minecraft и нажми «Холст → Автокалибровка».")
            return
        try:
            capture = engine.load(self.job / "capture.json")
            cal = engine.load(self.job / "calibration.json")
            plan_path = self.job / "plan.json"
            plan = engine.load(plan_path)
            if (self.job / "source-image").stat().st_mtime_ns > plan_path.stat().st_mtime_ns:
                raise ValueError("Изображение изменилось. Построй предпросмотр заново.")
            if plan["size"] != [int(self.width.get()), int(self.height.get())]:
                raise ValueError("Размер изменился. Заново откалибруй холст и построй предпросмотр.")
            if cal["capture_id"] != capture["id"] or any(
                c.get("capture_id") != capture["id"] for c in plan["colors"]
            ):
                raise ValueError("Новый ракурс. Проверь калибровку и заново отметь цвета.")
            if [{k: v for k, v in c.items() if k != "observed_rgb"} for c in plan["colors"]] != self.colors:
                raise ValueError("Палитра изменилась. Построй предпросмотр заново.")
        except (OSError, ValueError, KeyError) as exc:
            self.status.set(f"Подготовь калибровку и предпросмотр. {exc}")
            return
        test = limit == 12
        pilot_path = self.job / "pilot.json"
        fingerprint = hashlib.sha256(json.dumps(
            [capture["id"], plan["size"], self.colors, plan["indices"]],
            sort_keys=True).encode()).hexdigest()
        if not test and (not pilot_path.exists() or
                         engine.load(pilot_path).get("fingerprint") != fingerprint):
            self.status.set("Сначала запусти «Тест 12 кликов» для этого задания.")
            return
        message = "Открой холст, проверь режим «Ручка 1px» без модификаторов и оставь камеру неподвижной. Начать печать?"
        if not messagebox.askyesno("Проверка кисти", message):
            return
        config = self.config.get()
        args = SimpleNamespace(job=self.job, color=None, limit=limit, tolerance=9,
                               cancelled=self.stop.is_set,
                               progress=lambda count, color: self.events.put(
                                   ("progress", f"Цвет {color} · {count} кликов за этот запуск")),
                               status=lambda message: self.events.put(("progress", message)))
        if cal["canvas"] == [160, 240]:
            args.frame_check = lambda frame: verify_plain_pen(frame, TEMPLATES, cal["canvas"])
        self.status.set("Подключаюсь к Minecraft…")

        def done(result):
            if test and result["verified"]:
                engine.save(pilot_path, {"fingerprint": fingerprint})
            self.show(self.live, self.job / "latest.png")
            self.views.select(self.live)
            label = "Пауза" if result["paused"] else ("Тест завершён" if limit == 12 else "Проход завершён")
            residuals = ", ".join(f"{key} {value}" for key, value in result["residuals"].items() if value)
            detail = f" Остались по цветам: {residuals}." if residuals else ""
            if test and not pilot_path.exists():
                detail += " Тест пока не подтвердил новый цвет, полная печать не открыта."
            self.status.set(f"{label}. Кликов: {result['clicks']}. Под прицелом: "
                            f"{result['under_crosshair']} клеток для ручной проверки.{detail}")

        def operation():
            bridge = engine.Bridge(config)
            return engine.paint(bridge, args)

        self.launch(operation, done)


if __name__ == "__main__":
    root = tk.Tk()
    Printer(root)
    root.mainloop()
