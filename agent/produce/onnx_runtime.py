"""安装和校验可选 CPU 推理组件，独立解释器持有推理会话。"""

import sys
import json
import math
import atexit
import shutil
import zipfile
import tempfile
import threading
import subprocess
import urllib.request
from pathlib import Path

POLICY_REV = "1fc50378753bd35fb239bebb77cb315c019915ff"
MASTER_REV = "928da0de728506cac1e90deeffd4e0f9aa56fa27"
RELEASE = f"{POLICY_REV}-{MASTER_REV}-ort1.32.0-v1"
ARCHIVE_HASH = "6f3cba8a5dff1f5663e7d1a6fa493061326b7875cb6eb5b95575c9dd72a2452a"
TABLES = {
    "ProduceCard": "efaee4152d7b4d4539db6b8b78fbdc9dedbd95af38f5cd31b51fbeadfc062b9d",
    "ProduceCardCustomize": "a8196a9b074197d77d6ec02f61f465592ff714660129a1da3e11a66f83ebb206",
    "ProduceCardGrowEffect": "ee0e4a9849178664f48d661f321626089dbc1926c7396ad40d60b86a3bbbbdf0",
    "ProduceCardSearch": "f780124a0a6aa04ce1c601a80ddae4b5d35a8deecfa0a8af055e7186a62dae95",
    "ProduceExamEffect": "6a6d1538d1483f22d52c832402ab86253a5ee844674576239c52d9c24acc751c",
    "ProduceExamTrigger": "37d972fe5d63d17e8339921324c51fc42d98772fb4e55c27923ba6373ca50f31",
    "ProduceExamStatusEnchant": "131f67a3953894a70bd3a14c75850d54848c5d6479b7cef4ff8b8f64fd864fef",
    "ProduceDrink": "61f3cb7f6e41e629411e8616301507ca8cdbbe79a5d19392d7b096e8d952b614",
    "ProduceDrinkEffect": "3622a995792bc4e182093c7fe3c58a26137ab38d5ef82bac20c2fb8850d6e589",
}
INSTALL_HINT = "请前往「一键培育 → 培育资源管理」，勾选「安装／更新 ONNX 推理（CPU）」并运行。"
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_worker = None


def report_failure(context, exc, log):
    message = f"培育失败：{exc}。{INSTALL_HINT}"
    log(message)
    context.run_action("ProduceResourceWarning", pipeline_override={"ProduceResourceWarning": {"focus": {
        "Node.ActionNode.Succeeded": {"content": message, "display": ["modal"]},
    }}})
    return False


def download(path, url, expected, check_stop):
    from .resources import file_hash

    with urllib.request.urlopen(url, timeout=60) as source, path.open("wb") as dest:
        while chunk := source.read(1024 * 1024):
            check_stop()
            dest.write(chunk)
    if file_hash(path) != expected:
        raise ValueError(f"下载文件校验失败：{path.name}")


def active_bundle(root, *, require_current=False):
    from .resources import file_hash

    pointer = root / "active.json"
    if not pointer.is_file():
        raise FileNotFoundError("尚未安装 ONNX 推理（CPU）")
    name = json.loads(pointer.read_bytes())
    if not isinstance(name, str) or not name.startswith("bundle-") or Path(name).name != name:
        raise ValueError("ONNX 安装记录无效")
    bundle = root / name
    manifest = json.loads((bundle / "manifest.json").read_bytes())
    if manifest.get("protocol", 1) != 1:
        raise ValueError("ONNX 组件与客户端不兼容")
    if require_current and manifest["release"] != RELEASE:
        raise ValueError("有新版 ONNX 组件")
    for name, expected in manifest["files"].items():
        path = bundle / name
        if not path.is_file() or file_hash(path) != expected:
            raise ValueError(f"ONNX 组件缺失或损坏：{name}")
    return bundle


def close_worker():
    global _worker
    if _worker is not None:
        _worker.kill()
        _worker.wait()
        _worker.stdin.close()
        _worker.stdout.close()
        _worker = None


atexit.register(close_worker)


def reply(process, timeout):
    # 管道在 Windows 上无法 select；超时终止子进程以释放阻塞的读取。
    timer = threading.Timer(timeout, process.kill)
    timer.daemon = True
    timer.start()
    try:
        line = process.stdout.readline()
    finally:
        timer.cancel()
    if not line:
        raise RuntimeError("ONNX 推理进程已退出")
    result = json.loads(line)
    if "error" in result:
        raise RuntimeError(result["error"])
    return result


def start_worker(bundle):
    process = subprocess.Popen([sys.executable, "-B", "-X", "utf8", __file__, "serve", str(bundle)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8", creationflags=FLAGS)
    try:
        reply(process, 120)
        return process
    except BaseException:
        process.kill()
        process.wait()
        process.stdin.close()
        process.stdout.close()
        raise


def prepare(root, *, require_current=False):
    global _worker
    close_worker()
    _worker = start_worker(active_bundle(root, require_current=require_current))


def decide(obs):
    if _worker is None:
        raise RuntimeError("ONNX 推理进程未就绪")
    _worker.stdin.write(json.dumps(obs) + "\n")
    _worker.stdin.flush()
    return reply(_worker, 15)


def run_install_step(command, check_stop):
    with subprocess.Popen(command, creationflags=FLAGS) as process:
        try:
            while process.poll() is None:
                check_stop()
                try:
                    process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    continue
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, command)
        except BaseException:
            process.kill()
            raise


def install(root, check_stop, log):
    from .resources import file_hash, atomic_json

    root.mkdir(parents=True, exist_ok=True)
    try:
        prepare(root, require_current=True)
    except Exception as exc:
        log(f"准备安装 ONNX 推理组件：{exc}")
    else:
        close_worker()
        log("ONNX 推理组件已通过自检")
        return
    bundle = Path(tempfile.mkdtemp(prefix="bundle-", dir=root))
    try:
        packages = bundle / "packages"
        check_stop()
        log("安装 CPU 推理库及依赖")
        run_install_step([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--only-binary=:all:",
                        "--target", str(packages), "onnxruntime==1.32.0", "PyYAML==6.0.3"], check_stop)
        archive = bundle / "policy.zip"
        download(archive, f"https://codeload.github.com/yuzeis/GKMSUINet/zip/{POLICY_REV}", ARCHIVE_HASH, check_stop)
        with zipfile.ZipFile(archive) as source:
            for item in source.infolist():
                rel = item.filename.removeprefix(f"GKMSUINet-{POLICY_REV}/")
                if item.is_dir() or not (rel.startswith("gkms_uinet/") or rel in {"model/gkms_uinet.onnx", "examples/obs.v2.json", "LICENSE"}):
                    continue
                dest = bundle / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                with source.open(item) as src, dest.open("wb") as out:
                    shutil.copyfileobj(src, out)
        archive.unlink()
        master = bundle / "master"
        master.mkdir()
        for table, expected in TABLES.items():
            log(f"安装 ONNX 游戏数据表 {table}")
            download(master / (table + ".yaml"), f"https://raw.githubusercontent.com/vertesan/gakumasu-diff/{MASTER_REV}/{table}.yaml",
                     expected, check_stop)
        run_install_step([sys.executable, "-B", __file__, "convert", str(bundle)], check_stop)
        process = start_worker(bundle)
        process.stdin.close()
        process.wait()
        process.stdout.close()
        check_stop()
        files = {p.relative_to(bundle).as_posix(): file_hash(p) for p in bundle.rglob("*") if p.is_file() and p.suffix != ".pyc"}
        atomic_json(bundle / "manifest.json", {"protocol": 1, "release": RELEASE, "files": files})
        atomic_json(root / "active.json", bundle.name)
    except BaseException:
        shutil.rmtree(bundle, ignore_errors=True)
        raise
    log("ONNX 推理（CPU）安装完成，离线推理自检通过")


def worker_main(mode, bundle):
    sys.path[:0] = [str(bundle), str(bundle / "packages")]
    if mode == "convert":
        import yaml
        from gkms_uinet.master import _plain

        # 按顶层记录转换，避免在客户端一次展开数十 MB 的 YAML 节点树。
        for table in TABLES:
            path = bundle / "master" / (table + ".yaml")
            with path.open(encoding="utf-8") as src, path.with_suffix(".jsonl").open("w", encoding="utf-8") as out:
                lines = []
                for line in src:
                    if line.startswith("- ") and lines:
                        row = yaml.load("".join(lines), Loader=yaml.CSafeLoader)[0]
                        out.write(json.dumps({"decoded": _plain(row)}, ensure_ascii=False) + "\n")
                        lines.clear()
                    lines.append(line)
                if lines:
                    row = yaml.load("".join(lines), Loader=yaml.CSafeLoader)[0]
                    out.write(json.dumps({"decoded": _plain(row)}, ensure_ascii=False) + "\n")
            path.unlink()
        return
    from gkms_uinet import Policy

    policy = Policy(bundle / "model/gkms_uinet.onnx", bundle / "master", threads=2)

    def predict(obs):
        result = policy.decide(obs)
        if result["action"] not in obs["legal"] or not all(map(math.isfinite, result["probs"])):
            raise ValueError("ONNX 返回无效动作或概率")
        return result

    predict(json.loads((bundle / "examples/obs.v2.json").read_bytes()))
    print("{}", flush=True)
    for line in sys.stdin:
        print(json.dumps(predict(json.loads(line))), flush=True)


if __name__ == "__main__":
    try:
        worker_main(sys.argv[1], Path(sys.argv[2]))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), flush=True)
        raise
