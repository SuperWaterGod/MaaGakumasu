"""安装和校验可选 CPU 推理组件，独立解释器持有推理会话。"""

import sys
import json
import math
import atexit
import shutil
import tempfile
import threading
import subprocess
from pathlib import Path

POLICY_REV = "1fc50378753bd35fb239bebb77cb315c019915ff"
MASTER_REV = "928da0de728506cac1e90deeffd4e0f9aa56fa27"
RELEASE = f"{POLICY_REV}-{MASTER_REV}-ort1.32.0-v1"
MODEL = Path("resource/base/model/gkms_uinet.onnx")
POLICY_DATA = Path("data/gkmsuinet-policy")
MANIFEST_SHA256 = "b574410f7af3d3380b92ce28732aa09f81f8e19ccea1a6b8c69a3054101dc1bf"
INSTALL_HINT = "请前往「一键培育 → 培育资源管理」，勾选「安装／更新 ONNX 推理（CPU）」并运行。"
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_worker = None


def policy_assets(root):
    """校验固定版本的发布清单，并返回各文件的安装位置和来源。"""
    from .resources import file_hash

    manifest = root / POLICY_DATA / "files.json"
    if not manifest.is_file() or file_hash(manifest) != MANIFEST_SHA256:
        raise ValueError("GKMSUINet 资源清单缺失或版本不符")
    for name, expected in json.loads(manifest.read_bytes()).items():
        path = root / MODEL if name == "model/gkms_uinet.onnx" else root / POLICY_DATA / name
        if not path.is_file() or file_hash(path) != expected:
            raise ValueError(f"GKMSUINet 资源缺失或损坏：{path}")
        yield name, path


def report_failure(context, exc, log):
    message = f"培育失败：{exc}。{INSTALL_HINT}"
    log(message)
    context.run_action("ProduceResourceWarning", pipeline_override={"ProduceResourceWarning": {"focus": {
        "Node.ActionNode.Succeeded": {"content": message, "display": ["modal"]},
    }}})
    return False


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
    process = subprocess.Popen([sys.executable, "-B", "-X", "utf8", __file__, str(bundle)],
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
        log("正在校验内置模型和游戏数据")
        for name, path in policy_assets(root.parent.parent):
            check_stop()
            target = bundle / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        log("安装 CPU 推理库及依赖")
        run_install_step([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--only-binary=:all:",
                          "--target", str(packages), "onnxruntime==1.32.0"], check_stop)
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


def worker_main(bundle):
    sys.path[:0] = [str(bundle), str(bundle / "packages")]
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
        worker_main(Path(sys.argv[1]))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), flush=True)
        raise
