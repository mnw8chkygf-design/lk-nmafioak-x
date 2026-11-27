import argparse
import base64
import json
import math
import time
import uuid
from pathlib import Path


import cv2 as cv
import numpy as np
import requests


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def save(path, data):
    path = Path(path)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
    temporary.replace(path)


def read_image(path):
    image = cv.imdecode(np.fromfile(str(path), dtype=np.uint8), cv.IMREAD_COLOR)
    if image is None:
        raise ValueError("Could not decode image")
    return image


def write_image(path, image):
    ok, content = cv.imencode(".png", image)
    if not ok:
        raise ValueError("Could not encode screenshot")
    content.tofile(str(path))


class Bridge:
    def __init__(self, config):
        settings = load(config)
        host = settings.get("host", "127.0.0.1")
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Use an MCP Fabric bridge bound to loopback")
        endpoint_host = "[::1]" if host == "::1" else host
        self.url = f"http://{endpoint_host}:{int(settings['port'])}/rpc"
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers["Authorization"] = "Bearer " + settings["token"]

    def call(self, method, **params):
        try:
            response = self.session.post(
                self.url, json={"method": method, "params": params},
                timeout=8, allow_redirects=False,
            )
        except requests.ConnectionError as exc:
            raise RuntimeError("MCP Fabric не отвечает. Открой Minecraft в нужном инстансе PrismLauncher.") from exc
        if response.status_code != 200:
            raise RuntimeError(f"{method}: HTTP {response.status_code}")
        message = response.json()
        if not message.get("ok"):
            raise RuntimeError(f"{method}: {message.get('error', {}).get('code', 'RPC failed')}")
        return message["result"]

    def scene(self):
        scene = self.call("vision.describeScene")
        return {key: scene[key] for key in ("eye", "yaw", "pitch")}

    def shot(self):
        frame = self.call("vision.screenshot")
        image = cv.imdecode(np.frombuffer(base64.b64decode(frame["base64"]), np.uint8), cv.IMREAD_COLOR)
        if image is None:
            raise RuntimeError("The bridge returned an invalid screenshot")
        return image

    def aim(self, yaw, pitch):
        self.call("control.look", yaw=float(yaw), pitch=float(pitch))

    def restore(self, pose):
        try:
            self.call("control.stopUsing")
        finally:
            try:
                self.aim(pose["yaw"], pose["pitch"])
            finally:
                self.call("control.stop")


def calibrated_frame(frame, cal):
    width, height = cal["frame"]
    current_height, current_width = frame.shape[:2]
    if (current_width, current_height) == (width, height):
        return frame
    if abs(current_width - width) <= 2 and abs(current_height - height) <= 2:
        return cv.resize(frame, (width, height), interpolation=cv.INTER_NEAREST)
    raise RuntimeError("Размер окна Minecraft изменился. Сделай новый снимок и проверь калибровку.")


FOCUS_PAUSE = ("Minecraft снова открыл меню паузы. В игре закрой меню и нажми F3 + P, "
               "чтобы отключить паузу при потере фокуса.")


def play_state(bridge, *, close_pause=True):
    state = bridge.call("screen.get")
    if close_pause and state.get("inWorld") and state.get("screen") == "pause":
        bridge.call("screen.close")
        time.sleep(.25)
        state = bridge.call("screen.get")
    return state


class PrintPaused(Exception):
    pass


class PaintLocationChanged(RuntimeError):
    pass


class PaintInput:
    def __init__(self, bridge, cal, cancelled, status, park_between_clicks=False):
        self.bridge = bridge
        self.cal = cal
        self.cancelled = cancelled
        self.status = status
        self.world_id = None
        self.origin = None
        self.dimension = None
        self.location_changed = False
        self.park_between_clicks = park_between_clicks
        self.previous_cell = None
        self.brush_slot = None
        self.empty_slot = None
        self.parked = False

    def arm_location(self):
        player = self.bridge.call("player.getState")
        self.origin = tuple(player[axis] for axis in "xyz")
        self.dimension = player["dimension"]

    def abort_location(self):
        self.location_changed = True
        message = "Печать остановлена: игрок сменил позицию или локацию."
        try:
            self.bridge.call("control.stopUsing")
        except (RuntimeError, requests.RequestException):
            pass
        try:
            self.bridge.call("chat.send", message="harussomm скоро подойдёт")
        except (RuntimeError, requests.RequestException):
            message += " Сообщение в чат отправить не удалось."
        raise PaintLocationChanged(message)

    def check_location(self):
        if self.origin is None:
            return
        player = self.bridge.call("player.getState")
        position = tuple(player[axis] for axis in "xyz")
        if player["dimension"] != self.dimension or math.dist(self.origin, position) > .05:
            self.abort_location()

    def wait_for_play(self):
        waiting = False
        previous_screen = None
        while not self.cancelled():
            state = play_state(self.bridge, close_pause=previous_screen != "pause")
            if not state.get("inWorld"):
                raise RuntimeError("Minecraft вышел из мира. Открой холст, чтобы продолжить.")
            world_id = state.get("lastWorldId")
            if self.world_id is None:
                self.world_id = world_id
            elif world_id != self.world_id:
                if self.origin is not None:
                    self.abort_location()
                raise RuntimeError("Мир Minecraft сменился. Проверь холст и калибровку.")
            self.check_location()
            if state.get("screen") == "none" and not state.get("paused"):
                if waiting:
                    check_eye(self.bridge, self.cal)
                    self.status("Холст доступен. Продолжаю печать.")
                return waiting
            screen = state.get("screen")
            if not waiting or screen != previous_screen:
                self.status(FOCUS_PAUSE if screen == "pause" else
                            "Печать ждёт: закрой чат или другое окно Minecraft.")
            previous_screen = screen
            waiting = True
            time.sleep(.4)
        raise PrintPaused

    def prepare(self):
        self.wait_for_play()
        inventory = self.bridge.call("player.getInventory")
        self.brush_slot = inventory["selectedSlot"]
        occupied = {item["slot"] for item in inventory["hotbar"]}
        if self.brush_slot not in occupied:
            raise RuntimeError("Возьми кисть MCPaint в основную руку.")
        self.empty_slot = next((slot for slot in range(9) if slot not in occupied), None)
        if self.empty_slot is None:
            raise RuntimeError("Освободи одну ячейку панели быстрого доступа для перевода прицела.")

    def park(self):
        self.previous_cell = None
        if not self.parked:
            self.bridge.call("inventory.selectHotbar", slot=self.empty_slot)
            self.parked = True

    def click(self, point, *, canvas, cell=None):
        adjacent = (cell is not None and self.previous_cell is not None
                    and sum(abs(a - b) for a, b in zip(cell, self.previous_cell)) == 1)
        hybrid = self.park_between_clicks == "adjacent"
        slow = bool(self.park_between_clicks) and not (hybrid and adjacent)
        if slow:
            self.park()
        while True:
            self.wait_for_play()
            self.bridge.aim(*screen_angle(self.cal, point))
            time.sleep(.30 if slow else .13 if hybrid else .24)
            if self.wait_for_play():
                continue
            if self.parked:
                self.bridge.call("inventory.selectHotbar", slot=self.brush_slot)
                self.parked = False
                time.sleep(.27)
                if self.wait_for_play():
                    continue
            if canvas:
                try:
                    self.bridge.call("control.startUsing")
                    time.sleep(.17 if hybrid and adjacent else .23)
                finally:
                    self.bridge.call("control.stopUsing")
                time.sleep(.80 if slow else .30 if hybrid else .65)
            else:
                self.bridge.call("interact.useItem")
                time.sleep(.45)
            if slow and not hybrid:
                self.park()
                time.sleep(.36)
            else:
                self.previous_cell = cell
            return

    def restore(self):
        if self.location_changed or self.brush_slot is None:
            return
        self.bridge.call("control.stopUsing")
        state = self.bridge.call("screen.get")
        if not state.get("inWorld"):
            return
        if state.get("lastWorldId") != self.world_id and self.origin is not None:
            self.abort_location()
        self.check_location()
        try:
            self.park()
            if state.get("screen") == "none":
                check_eye(self.bridge, self.cal)
                self.bridge.restore(self.cal["pose"])
        finally:
            if self.parked:
                self.bridge.call("inventory.selectHotbar", slot=self.brush_slot)
                self.parked = False


def canvas_transform(cal):
    width, height = cal["canvas"]
    domain = np.float32([[0, 0], [width, 0], [width, height], [0, height]])
    return cv.getPerspectiveTransform(domain, np.float32(cal["corners"]))


def project(points, transform):
    return cv.perspectiveTransform(np.float32(points).reshape(-1, 1, 2), transform).reshape(-1, 2)


def screen_angle(cal, point):
    x, y = point
    width, height = cal["frame"]
    pitch = math.radians(cal["pose"]["pitch"])
    focal = cal["focal"]
    right, up = (x - width / 2) / focal, (height / 2 - y) / focal
    forward = math.cos(pitch) + up * math.sin(pitch)
    vertical = -math.sin(pitch) + up * math.cos(pitch)
    return (
        cal["pose"]["yaw"] + math.degrees(math.atan2(right, forward)),
        -math.degrees(math.atan2(vertical, math.hypot(right, forward))),
    )


def reproject_view(cal, points, yaw, pitch):
    rays = np.radians([screen_angle(cal, point) for point in points]).reshape(-1, 2)
    azimuth = rays[:, 0] - math.radians(yaw)
    elevation = -rays[:, 1]
    pitch = math.radians(pitch)
    horizontal = np.cos(elevation) * np.cos(azimuth)
    vertical = np.sin(elevation)
    forward = horizontal * math.cos(pitch) - vertical * math.sin(pitch)
    right = np.cos(elevation) * np.sin(azimuth)
    up = horizontal * math.sin(pitch) + vertical * math.cos(pitch)
    width, height = cal["frame"]
    return np.column_stack((width / 2 + cal["focal"] * right / forward,
                            height / 2 - cal["focal"] * up / forward))


def check_eye(bridge, cal):
    now = bridge.scene()
    if math.dist(tuple(now["eye"][axis] for axis in "xyz"),
                 tuple(cal["pose"]["eye"][axis] for axis in "xyz")) > 0.012:
        raise RuntimeError("Player moved. Capture and recalibrate before painting")


def check_base(bridge, cal):
    check_eye(bridge, cal)
    now = bridge.scene()
    yaw_error = (now["yaw"] - cal["pose"]["yaw"] + 180) % 360 - 180
    if abs(yaw_error) > .12 or abs(now["pitch"] - cal["pose"]["pitch"]) > .12:
        raise RuntimeError("Camera angle changed. Capture and recalibrate at the current view")
    return calibrated_frame(bridge.shot(), cal)


def calibrate(bridge, args):
    state = play_state(bridge)
    if state.get("screen") == "pause":
        raise RuntimeError(FOCUS_PAUSE)
    if not state.get("inWorld") or state.get("screen") != "none" or state.get("paused"):
        raise RuntimeError("Открой холст в Minecraft и закрой чат или другое окно перед калибровкой.")
    job = args.job
    capture = load(job / "capture.json")
    corners = np.float32(args.corners).reshape(4, 2)
    if not cv.isContourConvex(corners) or cv.contourArea(corners, oriented=True) < 100:
        raise ValueError("Give four canvas corners in clockwise order TL TR BR BL")
    if np.any(corners < 0) or np.any(corners >= capture["frame"]):
        raise ValueError("Canvas corners must be inside the screenshot")
    cal = {
        "pose": capture["pose"], "frame": capture["frame"],
        "canvas": args.size, "corners": corners.tolist(), "focal": args.focal,
        "capture_id": capture["id"],
    }
    if min(args.size) < 8 or max(args.size) > 512 or not math.isfinite(args.focal) or args.focal <= 0:
        raise ValueError("Use a positive focal length and 8–512 cells per axis")
    baseline = check_base(bridge, cal)
    detector = cv.SIFT_create(5000)
    frame_height, frame_width = baseline.shape[:2]
    mask = np.zeros(baseline.shape[:2], dtype=np.uint8)
    mask[int(frame_height * .035):int(frame_height * .74),
         int(frame_width * .21):int(frame_width * .77)] = 255
    mask[int(frame_height * .49):, int(frame_width * .60):] = 0
    reference_keys, reference_features = detector.detectAndCompute(baseline, mask)
    width, height = cal["canvas"]
    points = [(3, 3), (width - 4, 3), (width - 4, height - 4),
              (3, height - 4), (width // 2, height // 2)]
    transform = canvas_transform(cal)
    errors = []
    try:
        for x, y in points:
            expected = (x + .5, y + .5)
            bridge.aim(*screen_angle(cal, project([expected], transform)[0]))
            time.sleep(.4)
            sample = bridge.shot()
            keys, features = detector.detectAndCompute(sample, mask)
            if features is None or reference_features is None:
                raise RuntimeError("Too few visual features around the canvas")
            pairs = cv.BFMatcher().knnMatch(reference_features, features, k=2)
            good = [pair[0] for pair in pairs if len(pair) == 2 and pair[0].distance < .72 * pair[1].distance]
            if len(good) < 12:
                raise RuntimeError("Insufficient matches near a calibration target")
            homography, inliers = cv.findHomography(
                np.float32([keys[m.trainIdx].pt for m in good]),
                np.float32([reference_keys[m.queryIdx].pt for m in good]),
                cv.RANSAC, 2.0,
            )
            if homography is None or np.count_nonzero(inliers) < 12:
                raise RuntimeError("Could not register a calibration screenshot")
            center = np.array(cal["frame"]) / 2
            hit = project([center], np.linalg.inv(transform) @ homography)[0]
            error = float(np.max(np.abs(hit - expected)))
            errors.append(error)
            print(f"Target ({x}, {y}): maximum axis error {error:.2f} cells", flush=True)
    finally:
        bridge.restore(cal["pose"])
    if max(errors) >= .49:
        raise RuntimeError("Calibration exceeds half a cell. Check corners and adjust focal length")
    cal["max_error_cells"] = max(errors)
    save(job / "calibration.json", cal)

def palette_entries(path):
    entries = load(path)
    if not isinstance(entries, list) or not 1 <= len(entries) <= 256:
        raise ValueError("Palette needs 2Р В Р вЂ Р В РІР‚С™Р Р†Р вЂљРЎС™256 entries")
    names = set()
    for entry in entries:
        name = entry["name"]
        rgb = entry["rgb"]
        clicks = entry["clicks"]
        if not isinstance(name, str) or not name or name in names:
            raise ValueError("Give each color a unique nonempty name")
        if len(rgb) != 3 or any(not isinstance(v, int) or not 0 <= v <= 255 for v in rgb):
            raise ValueError(f"{name}: rgb must be three integers between 0 and 255")
        if not 1 <= len(clicks) <= 2 or any(
            len(point) != 2 or any(not math.isfinite(v) or v < 0 for v in point)
            for point in clicks
        ):
            raise ValueError(f"{name}: give one swatch click or two color-wheel clicks")
        names.add(name)
    return entries


def render_preview(path, plan, measured=False):
    width, height = plan["size"]
    colors = plan["colors"]
    palette = np.array([entry.get("observed_rgb", entry["rgb"]) if measured else entry["rgb"]
                        for entry in colors])
    palette = np.clip(np.rint(palette), 0, 255).astype(np.uint8)
    image = palette[np.asarray(plan["indices"], dtype=int), ::-1]
    zoom = min(6, 1440 // max(width, height))
    write_image(path, cv.resize(image, (width * zoom, height * zoom), interpolation=cv.INTER_NEAREST))


def make_plan(args):
    image = read_image(args.image)
    colors = palette_entries(args.palette)
    width, height = args.size
    if not 8 <= width <= 512 or not 8 <= height <= 512:
        raise ValueError("Use a canvas size between 8 and 512 on each axis")
    src_h, src_w = image.shape[:2]
    crop_w = min(src_w, max(1, round(src_h * width / height)))
    crop_h = min(src_h, max(1, round(src_w * height / width)))
    x, y = (src_w - crop_w) // 2, (src_h - crop_h) // 2
    scaled = cv.resize(image[y:y + crop_h, x:x + crop_w], (width, height),
                       interpolation=cv.INTER_AREA)
    palette = np.uint8([entry["rgb"][::-1] for entry in colors])
    lab = cv.cvtColor(scaled, cv.COLOR_BGR2LAB).astype(np.float32)
    palette_lab = cv.cvtColor(palette[None], cv.COLOR_BGR2LAB)[0].astype(np.float32)
    indices = np.vstack([
        np.sum((rows[:, :, None] - palette_lab) ** 2, axis=3).argmin(axis=2)
        for rows in np.array_split(lab, max(1, height // 16))
    ])
    save(args.job / "plan.json", {"size": args.size, "colors": colors, "indices": indices.tolist()})
    scale = min(6, 1440 // max(width, height))
    write_image(args.job / "preview.png",
                cv.resize(palette[indices], (width * scale, height * scale), interpolation=cv.INTER_NEAREST))
    for i, entry in enumerate(colors):
        print(f"{entry['name']}: {np.count_nonzero(indices == i)} cells")


def sample_grid(image, centers):
    x = np.clip(np.rint(centers[:, :, 0]).astype(int), 0, image.shape[1] - 1)
    y = np.clip(np.rint(centers[:, :, 1]).astype(int), 0, image.shape[0] - 1)
    return image[y, x, ::-1].astype(float)


def color_distance(image, rgb):
    return np.linalg.norm(image.astype(float) - rgb, axis=2)


def calibrate_dots(bridge, args):
    """Opt-in live single-dot diagnostic; records only image-confirmed changes."""
    cal = load(args.job / "calibration.json")
    if cal["capture_id"] != load(args.job / "capture.json")["id"]:
        raise RuntimeError("Capture changed. Run capture and calibrate before calibrate-dots")
    baseline = check_base(bridge, cal)
    width, height = cal["canvas"]
    transform = canvas_transform(cal)
    centers = project([(x + .5, y + .5) for y in range(height) for x in range(width)], transform)
    centers = centers.reshape(height, width, 2)
    cells = list(zip(args.cells[::2], args.cells[1::2]))
    if not cells or any(x < 0 or y < 0 or x >= width or y >= height for x, y in cells):
        raise ValueError("calibrate-dots cells must be valid x y pairs inside the canvas")
    if args.color_at:
        px, py = args.color_at
        if cv.pointPolygonTest(np.float32(cal["corners"]), (px, py), False) >= 0:
            raise ValueError("color-at must be outside the drawable canvas")
        bridge.aim(*screen_angle(cal, (px, py)))
        time.sleep(.18)
        bridge.call("interact.useItem")
        time.sleep(.48)
    results = []
    try:
        for x, y in cells:
            requested = [x, y]
            check_eye(bridge, cal)
            bridge.aim(cal["pose"]["yaw"], cal["pose"]["pitch"])
            time.sleep(.55)
            before = bridge.shot()
            target = centers[y, x]
            yaw, pitch = screen_angle(cal, target)
            bridge.aim(yaw, pitch)
            started = time.monotonic()
            time.sleep(.18)
            clicked = time.monotonic()
            bridge.call("interact.useItem")
            time.sleep(.48)
            bridge.aim(cal["pose"]["yaw"], cal["pose"]["pitch"])
            time.sleep(args.settle)
            after = bridge.shot()
            diff = np.linalg.norm(after.astype(float) - before.astype(float), axis=2)
            ys, xs = np.where(diff > args.threshold)
            # Restrict detections to a 20px neighborhood around the projected target.
            near = [(int(px), int(py)) for py, px in zip(ys, xs)
                    if abs(px - target[0]) <= 20 and abs(py - target[1]) <= 20]
            area = abs(cv.contourArea(project(
                [(x, y), (x + 1, y), (x + 1, y + 1), (x, y + 1)], transform)))
            changed = 1 <= len(near) <= max(12, round(3 * area))
            observed = time.monotonic()
            actual = None
            before_rgb = after_rgb = None
            if changed:
                ax, ay = min(near, key=lambda p: (p[0] - target[0]) ** 2 + (p[1] - target[1]) ** 2)
                yy, xx = np.unravel_index(
                    np.linalg.norm(centers - np.float32([ax, ay]), axis=2).argmin(),
                    (height, width))
                actual = [int(xx), int(yy)]
                before_rgb = before[ay, ax, ::-1].tolist()
                after_rgb = after[ay, ax, ::-1].tolist()
            results.append({"requested_cell": requested, "confirmed": actual == requested,
                            "actual_pixel": [ax, ay] if changed else None,
                            "actual_cell": actual, "uncertainty_px": 1 if changed else None,
                            "rgb_before": before_rgb, "rgb_after": after_rgb,
                            "yaw": yaw, "pitch": pitch,
                            "status": ("hit" if actual == requested else "wrong_cell") if changed else
                                      ("ambiguous_change" if near else "no_visible_change"),
                            "timings_ms": {"aim_to_click": round((clicked - started) * 1000),
                                           "click_to_observe": round((observed - clicked) * 1000)},
                            "changed_pixel_count_near": len(near)})
            print(f"dot {x},{y}: {'CONFIRMED' if actual == requested else 'not confirmed'}", flush=True)
    finally:
        bridge.restore(cal["pose"])
    save(args.job / "calibrate-dots.json", {"canvas": [width, height], "threshold": args.threshold,
        "settle_seconds": args.settle, "results": results})


def paint(bridge, args):
    cal = load(args.job / "calibration.json")
    if cal["capture_id"] != load(args.job / "capture.json")["id"]:
        raise RuntimeError("Capture changed. Run calibrate before painting")
    plan = load(args.job / "plan.json")
    if plan["size"] != cal["canvas"]:
        raise ValueError("The plan and calibration use different canvas sizes")
    cancelled = getattr(args, "cancelled", lambda: False)
    status = getattr(args, "status", lambda message: print(message, flush=True))
    controls = PaintInput(bridge, cal, cancelled, status,
                          park_between_clicks=getattr(args, "park_between_clicks", False))
    transform = canvas_transform(cal)
    width, height = cal["canvas"]
    indices = np.array(plan["indices"], dtype=int)
    centers = project([(x + .5, y + .5) for y in range(height) for x in range(width)], transform)
    centers = centers.reshape(height, width, 2)
    cursor = np.all(np.abs(centers - np.array(cal["frame"]) / 2) < 15, axis=2)
    covered = cursor.copy()
    view = cal["pose"]
    alternate_yaw = view["yaw"] + 6
    alternate_points = reproject_view(cal, centers[covered], alternate_yaw, view["pitch"])
    safe = np.all((alternate_points >= 2) & (alternate_points < np.array(cal["frame"]) - 2), axis=1)
    safe &= np.any(np.abs(alternate_points - np.array(cal["frame"]) / 2) >= 15, axis=1)
    alternate_cells = np.zeros_like(covered)
    alternate_cells[covered] = safe
    cursor &= ~alternate_cells
    alternate_points = alternate_points[safe].reshape(-1, 1, 2)
    palette = plan["colors"]
    id_map = {entry["name"]: i for i, entry in enumerate(palette)}
    if args.color and args.color not in id_map:
        raise ValueError("Unknown palette color")
    selection = [id_map[args.color]] if args.color else list(range(len(palette)))
    for i in selection:
        for point in palette[i]["clicks"]:
            px, py = point
            if not (0 <= px < cal["frame"][0] and 0 <= py < cal["frame"][1]):
                raise ValueError("Palette click is outside the current screenshot")
            if cv.pointPolygonTest(np.float32(cal["corners"]), (float(px), float(py)), False) >= 0:
                raise ValueError("Palette click falls inside the drawable canvas")
    if args.limit < 1:
        raise ValueError("Click limit must be positive")
    if not 0 < args.tolerance <= 100:
        raise ValueError("Color tolerance must be between 0 and 100")
    used = 0
    report = {}
    progress = getattr(args, "progress", lambda *_: None)

    def sample_canvas(frame):
        sampled = sample_grid(frame, centers)
        if alternate_cells.any():
            controls.park()
            while True:
                controls.wait_for_play()
                bridge.aim(alternate_yaw, view["pitch"])
                time.sleep(.72)
                if controls.wait_for_play():
                    continue
                extra = calibrated_frame(bridge.shot(), cal)
                if not controls.wait_for_play():
                    break
            sampled[alternate_cells] = sample_grid(extra, alternate_points)[:, 0]
        return sampled

    def observe():
        controls.park()
        frames = []
        while len(frames) < 3:
            if controls.wait_for_play() or not frames:
                frames.clear()
                bridge.aim(cal["pose"]["yaw"], cal["pose"]["pitch"])
                time.sleep(2.5)
                controls.check_location()
                check_eye(bridge, cal)
                if controls.wait_for_play():
                    continue
            else:
                time.sleep(.75)
                if controls.wait_for_play():
                    frames.clear()
                    continue
            frame = calibrated_frame(bridge.shot(), cal)
            if controls.wait_for_play():
                frames.clear()
                continue
            frames.append(frame)
        frame = np.median(frames, axis=0).astype(np.uint8)
        write_image(args.job / "latest.png", frame)
        return sample_canvas(frame)

    def paint_cells(cells):
        nonlocal used
        for x, y in cells:
            if used >= args.limit or cancelled():
                return
            if used % 16 == 0:
                controls.check_location()
                check_eye(bridge, cal)
            controls.click(centers[y, x], canvas=True, cell=(x, y))
            used += 1
            if used % 16 == 0:
                progress(used, active_color)

    verified = []
    try:
        controls.prepare()
        baseline = check_base(bridge, cal)
        controls.arm_location()
        frame_check = getattr(args, "frame_check", None)
        if frame_check is not None:
            frame_check(baseline)
        before = sample_canvas(baseline)
        write_image(args.job / "latest.png", baseline)
        for i in selection:
            if used >= args.limit or cancelled():
                break
            entry = palette[i]
            active_color = entry["name"]
            progress(used, active_color)
            controls.check_location()
            check_eye(bridge, cal)
            target = indices == i
            if not target.any():
                continue
            print(f"{entry['name']}: {target.sum()} target cells", flush=True)
            for point in entry["clicks"]:
                controls.click(point, canvas=False)
            rgb = entry.get("observed_rgb")
            if rgb is None:
                ys, xs = np.nonzero(target & ~cursor)
                if len(xs) == 0:
                    raise RuntimeError("Cannot sample this color beneath the crosshair")
                sample = [(int(xs[j]), int(ys[j])) for j in np.linspace(
                    0, len(xs) - 1, min(3, len(xs)), dtype=int)]
                paint_cells(sample)
                image = observe()
                if cancelled():
                    break
                measured = [image[y, x] for x, y in sample
                            if np.linalg.norm(image[y, x] - before[y, x]) > 9]
                changed = color_distance(image, before) > 20
                probe_cells = np.zeros_like(target)
                for px, py in sample:
                    probe_cells[py, px] = True
                vicinity = cv.dilate(probe_cells.astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)
                if (np.count_nonzero(changed & vicinity & ~probe_cells & ~cursor) > 5
                        or np.count_nonzero(changed & ~probe_cells & ~cursor) > max(80, target.size * .007)):
                    raise RuntimeError("Pilot changed cells outside the color mask. Check brush mode")
                if not measured and used + 2 * len(sample) <= args.limit:
                    local = np.median([image[y, x] for x, y in sample], axis=0)
                    options = [other for other in palette if other is not entry and
                               other.get("observed_rgb") is not None]
                    if options:
                        contrast = max(options, key=lambda other: np.linalg.norm(
                            local - other["observed_rgb"]))
                        if np.linalg.norm(local - contrast["observed_rgb"]) > 12:
                            for point in contrast["clicks"]:
                                controls.click(point, canvas=False)
                            paint_cells(sample)
                            contrasting = observe()
                            if cancelled():
                                break
                            for point in entry["clicks"]:
                                controls.click(point, canvas=False)
                            paint_cells(sample)
                            image = observe()
                            measured = [image[y, x] for x, y in sample
                                        if np.linalg.norm(image[y, x] - contrasting[y, x]) > 9
                                        and np.linalg.norm(contrasting[y, x] -
                                                           contrast["observed_rgb"]) <= 13]
                if cancelled():
                    break
                if not measured:
                    raise RuntimeError(
                        f"No visible pilot change for {entry['name']}. "
                        "Verify the brush and palette, or supply a measured observed_rgb"
                    )
                rgb = np.median(measured, axis=0).tolist()
                verified.append(active_color)
                entry["observed_rgb"] = rgb
                save(args.job / "plan.json", plan)
                before = image
            for attempt in range(2):
                need = target & (color_distance(before, rgb) > args.tolerance)
                if attempt:
                    need &= ~cursor
                ys, xs = np.nonzero(need)
                for start in range(0, len(xs), 32):
                    if used >= args.limit or cancelled():
                        break
                    end = start + 32
                    paint_cells(zip(xs[start:end], ys[start:end]))
                    before = observe()
                remaining = int(np.count_nonzero(target & ~cursor &
                                                  (color_distance(before, rgb) > args.tolerance)))
                print(f"{entry['name']}: {remaining} cells outside tolerance away from cursor",
                      flush=True)
                report[active_color] = remaining
                if remaining == 0 or used >= args.limit or cancelled():
                    break
        if used and not cancelled():
            for i in selection:
                entry = palette[i]
                rgb = entry.get("observed_rgb")
                if rgb is not None:
                    report[entry["name"]] = int(np.count_nonzero(
                        (indices == i) & ~cursor & (color_distance(before, rgb) > args.tolerance)))
    except PrintPaused:
        pass
    finally:
        controls.restore()
    print(f"Applied {used} canvas clicks in this batch", flush=True)
    return {"clicks": used, "residuals": report, "paused": cancelled(),
            "under_crosshair": int(cursor.sum()), "verified": verified}


def cli():
    parser = argparse.ArgumentParser(description="Calibrate and paint a local MCPaint canvas")
    parser.add_argument("--job", type=Path, required=True, help="Working directory for this canvas")
    parser.add_argument("--config", type=Path, help="MCP Fabric config JSON")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("capture", help="Read the live screen without changing the game")
    t = sub.add_parser("tool", help="Click one verified control outside the canvas")
    t.add_argument("--at", type=float, nargs=2, required=True)
    c = sub.add_parser("calibrate", help="Verify five aim points without painting")
    c.add_argument("--size", type=int, nargs=2, required=True)
    c.add_argument("--corners", type=float, nargs=8, required=True)
    c.add_argument("--focal", type=float, required=True)
    p = sub.add_parser("plan", help="Generate a preview without opening the game")
    p.add_argument("--image", type=Path, required=True)
    p.add_argument("--palette", type=Path, required=True)
    p.add_argument("--size", type=int, nargs=2, required=True)
    r = sub.add_parser("paint", help="Run a bounded batch of canvas clicks")
    r.add_argument("--color", help="One named group; default is all groups")
    r.add_argument("--limit", type=int, default=24, help="Maximum canvas clicks this batch")
    r.add_argument("--tolerance", type=float, default=12)
    d = sub.add_parser("calibrate-dots", help="Opt-in live isolated-dot calibration")
    d.add_argument("--cells", type=int, nargs="+", required=True, help="x y pairs")
    d.add_argument("--color-at", type=float, nargs=2, help="Optional palette/color control screen point")
    d.add_argument("--settle", type=float, default=2.0)
    d.add_argument("--threshold", type=float, default=20.0)
    args = parser.parse_args()
    args.job.mkdir(parents=True, exist_ok=True)
    if args.action == "plan":
        make_plan(args)
        return
    if args.config is None:
        parser.error("--config is required for live commands")
    bridge = Bridge(args.config)
    if args.action == "capture":
        pose = bridge.scene()
        frame = bridge.shot()
        write_image(args.job / "capture.png", frame)
        frame_size = list(frame.shape[:2][::-1])
        save(args.job / "capture.json", {"pose": pose, "frame": frame_size, "id": uuid.uuid4().hex})
        print(f"Captured {frame_size[0]}x{frame_size[1]}")
    elif args.action == "calibrate":
        calibrate(bridge, args)
    elif args.action == "tool":
        cal = load(args.job / "calibration.json")
        if cal["capture_id"] != load(args.job / "capture.json")["id"]:
            raise RuntimeError("Capture changed. Run calibrate before clicking tools")
        check_base(bridge, cal)
        x, y = args.at
        if not (0 <= x < cal["frame"][0] and 0 <= y < cal["frame"][1]):
            raise ValueError("Tool coordinates are outside the screenshot")
        if cv.pointPolygonTest(np.float32(cal["corners"]), (x, y), True) > -12:
            raise ValueError("Tool click is on or too close to the canvas")
        try:
            bridge.aim(*screen_angle(cal, args.at))
            time.sleep(.27)
            bridge.call("interact.useItem")
            time.sleep(.6)
        finally:
            bridge.restore(cal["pose"])
        time.sleep(.55)
        write_image(args.job / "latest.png", bridge.shot())
    elif args.action == "calibrate-dots":
        if len(args.cells) % 2:
            parser.error("--cells needs an even number of integers")
        calibrate_dots(bridge, args)
    else:
        paint(bridge, args)


if __name__ == "__main__":
    try:
        cli()
    except requests.ConnectionError:
        raise SystemExit("Local MCP Fabric bridge unavailable. Check that the requested Minecraft instance is running.") from None
    except (ValueError, RuntimeError, OSError, KeyError, requests.RequestException) as error:
        raise SystemExit(str(error)) from None
