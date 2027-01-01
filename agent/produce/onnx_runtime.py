"""安装和校验可选 CPU 推理组件，独立解释器持有推理会话。"""

import re
import sys
import json
import math
import atexit
import shutil
import platform
import tempfile
import threading
import subprocess
from pathlib import Path

VERSION = json.loads(Path(__file__).with_name("onnx_version.json").read_bytes())
POLICY_REV = VERSION["policy_revision"]
POLICY_MODEL = VERSION["model_file"]
MASTER_REV = VERSION["master_revision"]
# Intel Mac 的 CPython 3.12 只能使用较早的官方二进制包，构建与安装共用同一选择。
RUNTIME_VERSION = (
    VERSION["onnxruntime_macos_x86_64"] if sys.platform == "darwin" and platform.machine() == "x86_64" else VERSION["onnxruntime_version"]
)
RELEASE_BASE = f"{POLICY_REV}-{MASTER_REV}-ort{RUNTIME_VERSION}"
RELEASE = f"{RELEASE_BASE}-v{VERSION['bundle_version']}"
COMPATIBLE_RUNTIME = {f"{RELEASE_BASE}-v{version}" for version in VERSION["compatible_bundle_versions"]}
MODEL = Path("resource/base/model/gkms_uinet.onnx")
HIF_MODEL = VERSION["hif_model_file"]
MODEL_PATHS = {POLICY_MODEL: MODEL, HIF_MODEL: MODEL.with_name("gkms_uinet_hif.onnx")}
POLICY_DATA = Path("data/gkmsuinet-policy")
INSTALL_HINT = "请前往「一键培育 → 培育资源管理」，勾选「安装／更新 ONNX 推理（CPU）」并运行。"
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_worker = None


def policy_assets(root):
    """校验固定版本的发布清单，并返回各文件的安装位置和来源。"""
    from .resources import file_hash

    manifest = root / POLICY_DATA / "files.json"
    if not manifest.is_file() or file_hash(manifest) != VERSION["manifest_sha256"]:
        raise ValueError("GKMSUINet 资源清单缺失或版本不符")
    for name, expected in json.loads(manifest.read_bytes()).items():
        path = root / MODEL_PATHS.get(name, POLICY_DATA / name)
        if not path.is_file() or file_hash(path) != expected:
            raise ValueError(f"GKMSUINet 资源缺失或损坏：{path}")
        yield name, path


def report_failure(context, exc, log, *, install_hint=True):
    message = f"培育失败：{exc}。"
    if install_hint:
        message += INSTALL_HINT
    log(message)
    context.run_action("ProduceResourceWarning", pipeline_override={"ProduceResourceWarning": {"focus": {
        "Node.ActionNode.Succeeded": {"content": message, "display": ["modal"]},
    }}})
    return False


def bundle_directory(root):
    pointer = root / "active.json"
    if not pointer.is_file():
        raise FileNotFoundError("尚未安装 ONNX 推理（CPU）")
    name = json.loads(pointer.read_bytes())
    if not isinstance(name, str) or not name.startswith("bundle-") or Path(name).name != name:
        raise ValueError("ONNX 安装记录无效")
    return root / name


def cli_directory(data):
    from .onnx_distribution import KEY_FILE

    if KEY_FILE.is_file():
        return bundle_directory(data / "gkmsuinet") / "gkms-cli"
    return data / "gkms-cli"


def active_bundle(root, *, require_current=False):
    from .resources import file_hash
    from .onnx_distribution import KEY_FILE, verify

    bundle = bundle_directory(root)
    manifest = json.loads((bundle / "manifest.json").read_bytes())
    if KEY_FILE.is_file():
        record = json.loads((bundle / "distribution.json").read_bytes())
        signed = verify(record["raw"].encode(), record["signature"], KEY_FILE.read_text(encoding="ascii").strip())
        if manifest["files"] != {row["path"]: row["sha256"] for row in signed["files"]}:
            raise ValueError("ONNX 组件与签名清单不符")
    if manifest.get("release") == RELEASE:
        if not set(MODEL_PATHS).issubset(manifest["files"]):
            raise ValueError("ONNX 缺少初、NIA 或 HIF 权重")
    if manifest.get("protocol", 1) != 1:
        raise ValueError("ONNX 组件与客户端不兼容")
    if require_current and manifest["release"] != RELEASE:
        raise ValueError("有新版 ONNX 组件")
    for name, expected in manifest["files"].items():
        relative = Path(name)
        if relative.is_absolute() or relative.drive or ".." in relative.parts:
            raise ValueError(f"ONNX 组件清单路径无效：{name}")
        path = bundle / relative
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
    global _worker, _criteria, _master_directory
    close_worker()
    bundle = active_bundle(root, require_current=require_current)
    installed = json.loads((bundle / "manifest.json").read_bytes())
    if installed.get("release") not in COMPATIBLE_RUNTIME:
        raise ValueError("ONNX 模型版本与客户端不兼容，请更新推理组件")
    required = ("exam_criteria.json", "card_growth_triggers.json", "exam_rules.json")
    if not all(name in installed["files"] for name in required):
        raise ValueError("当前 ONNX 组件缺少试镜观测数据，请更新")
    criteria = json.loads((bundle / "exam_criteria.json").read_bytes())
    _worker = start_worker(bundle)
    _master_directory = bundle / "master"
    _criteria = criteria


_criteria = {}
_master_directory = None


def master_directory():
    if _master_directory is None:
        raise RuntimeError("ONNX master 未就绪")
    return _master_directory


NATIVE_EXAMS = {("初", "REGULAR"): "001", ("初", "PRO"): "002", ("初", "MASTER"): "003",
                ("NIA", "PRO"): "004", ("NIA", "MASTER"): "005", ("HIF", "预选拔"): "007", ("HIF", "本战"): "008"}


def exam_gimmick_prefix(idol, scenario, difficulty, index, number):
    native = NATIVE_EXAMS.get((scenario, difficulty))
    effect = (idol.get("examEffectType") or "").removeprefix("ProduceExamEffectType_")
    if not native or index not in (1, 2, 3) or not number or not effect:
        return None
    name = re.sub(r"(?<!^)(?=[A-Z])", "_", effect).lower()
    return f"enchant-p_exam_gimmick-produce_{native}-{index}-{number}-{name}_"


def exam_criteria(idol, scenario, difficulty, index, number):
    native_id = NATIVE_EXAMS.get((scenario, difficulty))
    stage = {1: "Mid1", 2: "Mid2", 3: "Final"}.get(index)
    return _criteria.get(f"{idol.get('produceStepAuditionDifficultyId')}/produce-{native_id}/ProduceStepType_Audition{stage}/{number}")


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
        previous_files = []
        try:
            previous = active_bundle(root)
            manifest = json.loads((previous / "manifest.json").read_bytes())
            if manifest["release"] in COMPATIBLE_RUNTIME or manifest["release"].endswith(f"-ort{RUNTIME_VERSION}-v5"):
                previous_files = [Path(name) for name in manifest["files"] if name.startswith("packages/")]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if previous_files:
            log("复用已校验的 CPU 推理库及依赖")
            for relative in previous_files:
                check_stop()
                dest = bundle / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(previous / relative, dest)
        else:
            log("安装 CPU 推理库及依赖")
            run_install_step([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--only-binary=:all:",
                              "--target", str(packages), f"onnxruntime=={RUNTIME_VERSION}"], check_stop)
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
    log("ONNX 推理（CPU）安装完成，初／NIA 与 HIF 双模型自检通过")


def model_idol_archetypes(bundle):
    """同一计划及考试效果须在上游已有偶像中唯一对应，才补入新偶像卡。"""
    arch = json.loads((bundle / "gkms_uinet/data/arch.json").read_bytes())
    catalog = bundle.parent.parent / "idols_cards.json"
    if not catalog.is_file():
        return arch
    idols = json.loads(catalog.read_bytes())
    rows = [row for rarity in ("SSR", "SR", "R") for row in idols.get(rarity, ())]
    groups = {}
    for row in rows:
        key = row.get("planType"), row.get("examEffectType")
        existing = arch.get(row.get("idolCardId"))
        if all(key) and existing:
            groups.setdefault(key, set()).add(existing)
    for row in rows:
        matches = groups.get((row.get("planType"), row.get("examEffectType")))
        if row.get("idolCardId") and matches and len(matches) == 1:
            arch.setdefault(row["idolCardId"], next(iter(matches)))
    return arch


def validate_prediction(obs, result):
    """动作和概率逐项对应本次候选，拒绝异常输出进入点击流程。"""
    probabilities = result.get("probs")
    if (result.get("action") not in obs["legal"] or not isinstance(probabilities, list)
            or len(probabilities) != len(obs["legal"]) or not probabilities
            or any(type(p) not in (int, float) or not math.isfinite(p) or p < 0 for p in probabilities)
            or not math.isclose(sum(probabilities), 1, abs_tol=1e-5)):
        raise ValueError("ONNX 返回无效动作或概率分布")
    quantiles = result.get("score_quantiles")
    if (not isinstance(quantiles, dict) or set(quantiles) != {"10%", "25%", "50%", "75%", "90%"}
            or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in quantiles.values())):
        raise ValueError("ONNX 返回无效得分分位数")


def check_golden(policy, bundle, model=POLICY_MODEL):
    """安装和启动均使用上游固定样例核对模型、编码器及 master 的组合。"""
    cases = [case for case in json.loads((bundle / "examples/golden.json").read_bytes()) if case["model"] == model]
    if len(cases) != 4:
        raise ValueError("ONNX 自检样例不完整")
    for case in cases:
        obs = json.loads((bundle / case["obs"]).read_bytes())
        result = policy.decide(obs)
        validate_prediction(obs, result)
        if (result["action"] != case["action"] or len(case["probs"]) != len(result["probs"])
                or any(abs(p - q) > 1e-3 for p, q in zip(result["probs"], case["probs"]))
                or any(abs(result["score_quantiles"][k] - v) > .01 * max(v, 1) for k, v in case["score_quantiles"].items())):
            raise ValueError(f"ONNX 固定样例校验失败：{case['obs']}")


def worker_main(bundle):
    sys.path[:0] = [str(bundle), str(bundle / "packages")]
    from gkms_uinet import Policy

    capabilities = json.loads((bundle / "gkms_uinet/data/capabilities.json").read_bytes())
    if capabilities["protocol"] != "uiobs.v2" or capabilities["master"]["commit"] != VERSION["training_master"]:
        raise ValueError("ONNX 能力清单与客户端不一致")
    policies = {}
    arch = model_idol_archetypes(bundle)
    for model in MODEL_PATHS:
        policy = Policy(bundle / model, bundle / "master", threads=2)
        policy.f._arch = arch
        check_golden(policy, bundle, model)
        for produce in capabilities["models"][model]["exam.produce"]:
            if produce in policies:
                raise ValueError(f"重复的剧本映射：{produce}")
            policies[produce] = policy

    def predict(obs):
        policy = policies.get(obs["exam"]["produce"])
        if policy is None:
            raise ValueError(f"ONNX 模型不支持剧本：{obs['exam']['produce']}")
        if policy.f.arch(obs["exam"]["idol"]) not in policy.f.v.ix["arch"]:
            raise ValueError(f"模型没有实际偶像卡的流派映射：{obs['exam']['idol']}")
        result = policy.decide(obs)
        validate_prediction(obs, result)
        return result

    print("{}", flush=True)
    for line in sys.stdin:
        print(json.dumps(predict(json.loads(line))), flush=True)


if __name__ == "__main__":
    try:
        worker_main(Path(sys.argv[1]))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), flush=True)
        raise
