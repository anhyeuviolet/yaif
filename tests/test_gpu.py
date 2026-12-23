"""Card đồ hoạ: dù máy có phần cứng gì, index vẫn phải chạy xong bằng CPU. Không cần card hay onnxruntime."""

import json
import subprocess
import sys
import time

import numpy as np
import pytest

from imagefinder import indexer
from imagefinder.gpu import accel, client, worker

RTX = {"index": 0, "name": "RTX", "vendor": 1, "device": 1, "vram": 16 << 30, "driver": "1.0", "software": False, "remote": False}
UHD = {**RTX, "index": 1, "name": "UHD", "vram": 128 << 20}

# Tiến trình con giả: y = x.sum theo từng ảnh, nói đúng giao thức thật.
FAKE = r'''
import json, os, sys, time
import numpy as np
from multiprocessing.shared_memory import SharedMemory
cfg = json.loads(os.environ["FAKE_GPU"])
def say(d):
    sys.stdout.write("@G " + json.dumps(d) + "\n"); sys.stdout.flush()
a = sys.argv[1:]
if "--list" in a:
    if cfg.get("list") == "hang": time.sleep(60)
    if cfg.get("list") == "crash": os._exit(5)
    say({"adapters": cfg["adapters"]}); sys.exit()
dev = int(a[a.index("--device") + 1])
mode = cfg["mode"].get(str(dev), "ok")
print("dòng rác không thuộc giao thức")
if mode == "crash_load": os._exit(3)
if mode == "hang_load": time.sleep(60)
if mode == "refuse": say({"error": "không hỗ trợ"}); sys.exit()
i, o = SharedMemory(name=a[a.index("--shm-in") + 1]), SharedMemory(name=a[a.index("--shm-out") + 1])
say({"ready": True})
n = 0
for line in sys.stdin.buffer:
    q = json.loads(line); n += 1
    x = np.ndarray(q["shape"], dtype="float32", buffer=i.buf)
    y = x.reshape(len(x), -1).sum(1, keepdims=True).repeat(4, 1).astype("float32")
    if n > cfg.get("after", 0):
        if mode == "crash": os._exit(9)
        if mode == "hang": time.sleep(60)
        if mode == "wrong": y = y + 5
        if mode == "error": say({"error": "hết bộ nhớ card"}); continue
        if mode == "shape": say({"shape": [len(x) + 1, 4]}); continue
        if mode == "junk": say({"x": 1}); continue
        if mode == "big": say({"error": "to", "too_big": True}); continue
    if mode == "slow": time.sleep(0.05)
    np.ndarray(y.shape, dtype="float32", buffer=o.buf)[...] = y
    say({"shape": list(y.shape), "ms": 1})
os._exit(0)
'''


class Model:
    accel, accel_name, accel_batch = None, "m", 4
    cpu_time = 0.02

    def __init__(self):
        self.exports = 0

    def accel_key(self):
        return ["v1"]

    def accel_shape(self, n):
        return n, 3, 4, 4

    def accel_sample(self):
        return np.random.default_rng(7).random(self.accel_shape(2), dtype=np.float32)

    def run_cpu(self, x):
        time.sleep(self.cpu_time * len(x))
        return x.reshape(len(x), -1).sum(1, keepdims=True).repeat(4, 1)

    @staticmethod
    def accel_same(a, b):
        return bool(np.abs(a - b).max() < 1e-3)

    def export_onnx(self, path):
        self.exports += 1
        with open(path, "wb") as f:
            f.write(b"x")


@pytest.fixture
def gpu(tmp_path, monkeypatch):
    script = tmp_path / "fake.py"
    script.write_text(FAKE, encoding="utf-8")
    monkeypatch.setattr(accel, "runtime_available", lambda: True)
    procs = []

    class G:
        logs = []

        def setup(self, mode="ok", adapters=(RTX,), model=None, load=3.0, run=1.0, **cfg):
            self.logs = []
            m = mode if isinstance(mode, dict) else {"0": mode}
            monkeypatch.setenv("FAKE_GPU", json.dumps({"adapters": list(adapters), "mode": m, **cfg}))

            def spawn(args):
                p = subprocess.Popen([sys.executable, "-X", "utf8", str(script), *args], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                procs.append((p, args))
                return p

            self.model = model or Model()
            self.spawned = procs
            return accel.setup([self.model], self.logs.append, spawn_fn=spawn, load_timeout=load, run_timeout=run)

        def loads(self):
            return [a for _p, a in procs if "--device" in a]

    yield G()
    time.sleep(0.1)
    assert all(p.poll() is not None for p, _ in procs), "còn tiến trình con sót lại"


X = np.arange(2 * 48, dtype=np.float32).reshape(2, 3, 4, 4)


def test_good_card_is_used_and_remembered(gpu):
    a = gpu.setup()
    assert a.alive and "RTX" in gpu.logs[-1]
    assert np.allclose(a.run("m", X), Model().run_cpu(X))
    a.close()
    assert a.run("m", X) is None  # đã đóng thì bên gọi tự làm bằng CPU
    b = gpu.setup()
    assert b.alive and gpu.model.exports == 0  # lần sau không phải xuất lại
    b.close()


@pytest.mark.parametrize("adapters", [[], [UHD], [{**RTX, "software": True}], [{**RTX, "remote": True}]])
def test_no_suitable_card(gpu, adapters):
    assert gpu.setup(adapters=adapters) is None
    assert gpu.loads() == [] and gpu.model.exports == 0  # không đụng tới card, không tốn công xuất model


def test_listing_crash(gpu):
    assert gpu.setup(list="crash") is None


def test_listing_hang(gpu, monkeypatch):
    monkeypatch.setattr(accel, "list_adapters", lambda spawn_fn: client.list_adapters(1.0, spawn_fn))
    assert gpu.setup(list="hang") is None


@pytest.mark.parametrize("mode", ["crash_load", "hang_load", "refuse", "crash", "hang", "wrong", "error", "shape", "junk", "big"])
def test_bad_card_falls_back_and_is_not_retried(gpu, mode):
    t = time.time()
    assert gpu.setup(mode) is None
    assert time.time() - t < 45 and "Dùng CPU" in gpu.logs[-1]
    n = len(gpu.loads())
    assert gpu.setup(mode) is None
    assert len(gpu.loads()) == n  # đã biết là hỏng thì không thử lại
    new_driver = gpu.setup("ok", adapters=[{**RTX, "driver": "2.0"}])
    assert new_driver.alive  # đổi driver thì được thử lại
    new_driver.close()
    accel.forget()  # người dùng bấm "Thử lại card"
    again = gpu.setup("ok")
    assert again.alive
    again.close()


def test_slower_than_cpu_is_rejected(gpu):
    m = Model()
    m.cpu_time = 0.001
    assert gpu.setup("slow", model=m) is None
    assert any("không nhanh hơn" in x for x in gpu.logs)


def test_second_card_used_when_first_fails(gpu):
    a = gpu.setup({"0": "crash", "1": "ok"}, adapters=[RTX, {**RTX, "index": 1, "name": "RTX B", "vram": 8 << 30}])
    assert a.alive and a.name == "RTX B"
    a.close()


def test_same_card_listed_twice_is_tried_once(gpu):
    assert gpu.setup({"0": "crash", "2": "crash"}, adapters=[RTX, {**RTX, "index": 2}]) is None
    assert len(gpu.loads()) == 1


@pytest.mark.parametrize("mode", ["crash", "hang", "error"])
def test_failure_in_the_middle_of_a_run(gpu, mode, monkeypatch):
    a = gpu.setup(mode, after=6)  # qua kiểm tra rồi mới hỏng
    assert a.alive
    got = [a.run("m", X) for _ in range(6)]
    assert got[-1] is None and not a.alive  # từ đây bên gọi dùng CPU
    assert all(np.allclose(y, Model().run_cpu(X)) for y in got if y is not None)
    assert any("Chuyển sang CPU" in x for x in gpu.logs)
    for _ in range(3):  # sự cố lẻ tẻ, giữa chừng vẫn có lượt tốt: không bao giờ bị cấm
        b = gpu.setup("ok")
        assert b.alive
        b.close()
        c = gpu.setup(mode, after=6)
        while c.run("m", X) is not None:
            pass
    c = gpu.setup(mode, after=6)
    while c.run("m", X) is not None:
        pass
    assert gpu.setup("ok") is None  # hai lần liền thì nghỉ một ngày
    now = time.time()
    monkeypatch.setattr(accel.time, "time", lambda: now + accel.DAY + 5)
    d = gpu.setup("ok")
    assert d.alive
    d.close()


def test_too_big_batch_keeps_the_card(gpu):
    a = gpu.setup()
    assert a.run("m", np.zeros((1, client.IN_BYTES // 4 + 1), dtype=np.float32)) is None
    x = np.random.default_rng(1).random((5, client.IN_BYTES // 8), dtype=np.float32)  # chia làm 3 phần
    assert np.allclose(a.run("m", x), Model().run_cpu(x), rtol=1e-3)
    assert a.alive and a.run("m", X) is not None
    a.close()


def test_missing_library_or_export_error(gpu, monkeypatch):
    class Bad(Model):
        def export_onnx(self, path):
            raise RuntimeError("phép tính không hỗ trợ")

    assert gpu.setup(model=Bad()) is None and "CPU" in gpu.logs[-1]
    assert not list(accel.onnx_dir().iterdir())
    monkeypatch.setattr(accel, "runtime_available", lambda: False)
    assert gpu.setup() is None


def test_switch_skips_small_jobs_and_other_devices(monkeypatch):
    calls = []
    monkeypatch.setattr(accel, "setup", lambda *a, **k: calls.append(1))

    class E:
        device = "cpu"
        accel = None
        accel_supported = True

    sw = indexer._GpuSwitch(False, print)
    sw(10, E(), None)
    e = E()
    e.device = "cuda"
    sw(1000, e, None)
    assert not calls
    sw(1000, E(), None)
    sw(1000, E(), None)
    assert calls == [1]  # không dùng được thì không hỏi lại trong cùng lượt


def test_damaged_files_are_rebuilt(gpu):
    a = gpu.setup()
    a.close()
    onnx, npz = next(accel.onnx_dir().glob("*.onnx")), next(accel.onnx_dir().glob("*.npz"))
    good = npz.read_bytes()
    for f, data in ((npz, good[:50]), (onnx, b""), (npz, b"")):
        f.write_bytes(data)
        a = gpu.setup()
        assert a.alive and gpu.model.exports == 1
        a.close()
    assert not list(accel.onnx_dir().glob("*.tmp*"))


def test_reboot_while_using_the_card(gpu, monkeypatch):
    """Card làm treo cả máy: lần sau không được thử lại ngay."""
    a = gpu.setup("ok")
    a._shut()  # mất điện giữa chừng: không kịp ghi gì
    b = gpu.setup("ok")
    assert b.alive  # chỉ app bị tắt ngang, máy không khởi động lại
    b._shut()
    monkeypatch.setattr(accel, "_boot_time", lambda: time.time() + 60)
    assert gpu.setup("ok") is None


@pytest.mark.parametrize("junk", ["[]", "{", '{"a": 5}', "null"])
def test_junk_book(gpu, junk):
    accel._book_path().write_text(junk, encoding="utf-8")
    a = gpu.setup("crash", after=6)
    assert a.alive
    accel._book_path().write_text(junk, encoding="utf-8")
    while a.run("m", X) is not None:
        pass
    assert not a.alive


def test_top_output_is_checked():
    rng = np.random.default_rng(0)
    ref = rng.random((2, 4 + 6, 3000), dtype=np.float32)
    ref[:, :4] *= 600
    ref[:, 4:] *= 0.02
    ref[0, 7, [5, 900]] = 0.9
    same = lambda a, b: bool(np.abs(a[:, :4] - b[:, :4]).max() < 1 and np.abs(a[:, 4:] - b[:, 4:]).max() < 0.01)  # noqa: E731
    ix = np.sort(np.argsort(-ref[:, 4:].max(1), axis=1)[:, :worker.TOP], axis=1)
    top = np.take_along_axis(ref, ix[:, None, :], axis=2)
    assert accel._check_top(top, ref, same)
    assert not accel._check_top(np.zeros_like(top), ref, same)
    lost = top.copy()
    lost[0, :, np.flatnonzero(ix[0] == 900)[0]] = 0
    assert not accel._check_top(lost, ref, same)
    moved = top.copy()
    moved[:, :4] = moved[:, :4, ::-1]  # điểm đúng nhưng gắn nhầm hộp
    assert not accel._check_top(moved, ref, same)


def test_child_env_drops_the_variable_ultralytics_sets(monkeypatch):
    from imagefinder import winutil
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")
    monkeypatch.setattr(winutil, "CUDA_VISIBLE_AT_START", None)
    assert "CUDA_VISIBLE_DEVICES" not in winutil.child_env("index")
    monkeypatch.setattr(winutil, "CUDA_VISIBLE_AT_START", "1")
    assert winutil.child_env("index")["CUDA_VISIBLE_DEVICES"] == "1" and "CUDA_VISIBLE_DEVICES" not in winutil.child_env("gpu")


def test_pack_boxes():
    y = np.zeros((2, 4 + 3, 50), dtype=np.float32)
    y[0, 5, [3, 7, 20]] = 0.9
    y[1, 4, 8] = 0.5
    y[:, 0] = np.arange(50)
    p = worker.pack_boxes(y, 0.25)
    assert p.shape == (2, 7, worker.MIN_CELLS) and p[0, 0, :3].tolist() == [3, 7, 20] and p[1, 0, 0] == 8
    assert not p[0, :, 3:].any()
    y[0, 5, :6] = 0.9
    assert worker.pack_boxes(y, 0.25).shape[2] != 6  # ultralytics hiểu nhầm mảng 6 cột
    full = np.ones((1, 7, worker.TOP), dtype=np.float32)
    assert worker.pack_boxes(full, 0.25) is None


def test_worker_module_never_imports_torch():
    code = "import sys; import imagefinder.gpu.worker, imagefinder.__main__; sys.exit('torch' in sys.modules or 'ultralytics' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], cwd=str(indexer.paths.bundle_dir())).returncode == 0
