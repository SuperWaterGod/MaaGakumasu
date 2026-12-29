import os
import sys
import json
import subprocess
from pathlib import Path
from importlib import metadata

# 获取当前main.py所在路径并设置上级目录为工作目录
current_file_path = os.path.abspath(__file__)
current_dir = os.path.dirname(current_file_path)
parent_dir = os.path.dirname(current_dir)
os.chdir(parent_dir)
# print(f"设置工作目录为: {parent_dir}")

# 将当前目录添加到路径
if current_dir not in sys.path:
    sys.path.insert(0, current_dir)

try:
    from utils import logger
except ImportError:
    # 如果logger不存在，创建一个简单的logger
    import logging

    logging.basicConfig(format="%(asctime)s | %(levelname)s | %(message)s", level=logging.INFO)
    logger = logging


def read_pip_config() -> dict:
    """
    读取 pip 配置文件并返回配置字典
    """
    config_dir = Path("./config")
    config_dir.mkdir(exist_ok=True)

    config_path = config_dir / "pip_config.json"
    default_config = {
        "enable_pip_update": True,
        "enable_pip_install": True,
        "last_version": "unknown",
        "mirror": "https://mirrors.ustc.edu.cn/pypi/simple",
        "backup_mirrors": [
            "https://pypi.tuna.tsinghua.edu.cn/simple",
            "https://mirrors.cloud.tencent.com/pypi/simple/",
            "https://pypi.org/simple",
        ],
    }

    if not config_path.exists():
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(default_config, f, indent=4)
        return default_config

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.exception("读取pip配置失败，使用默认配置")
        return default_config


def run_pip_install(args: list[str], pip_config: dict, operation: str) -> bool:
    # pip list 只读取本地包，直接以安装结果判断镜像是否可用。
    sources = [pip_config.get("mirror"), *(pip_config.get("backup_mirrors") or [])]
    mirrors = list(dict.fromkeys(url for url in sources if isinstance(url, str) and url.strip()))
    for index, mirror in enumerate(mirrors, 1):
        logger.info(f"{operation}（镜像 {index}/{len(mirrors)}）")
        cmd = [
            sys.executable, "-m", "pip", "install", "--upgrade", *args,
            "--disable-pip-version-check", "--no-warn-script-location", "--no-input",
            "--retries", "1", "--index-url", mirror,
        ]
        try:
            with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace") as process:
                for line in process.stdout:
                    if line.startswith("Collecting "):
                        logger.info(f"正在安装 {line.split()[1]}")
                    elif line.startswith("ERROR:"):
                        logger.warning(line.strip())
        except OSError:
            logger.exception("无法启动 pip")
            return False
        if process.returncode == 0:
            logger.info(f"{operation}完成")
            return True
        logger.warning(f"{operation}失败（镜像 {index}/{len(mirrors)}）")
    if not mirrors:
        logger.error("未配置 pip 镜像源")
    return False


def install_requirements(req_file="requirements.txt", pip_config=None) -> bool:
    if not Path(req_file).is_file():
        logger.error(f"{req_file} 不存在")
        return False
    return run_pip_install(["-r", str(req_file)], pip_config or read_pip_config(), "安装依赖")


def update_pip(pip_config=None) -> bool:
    return run_pip_install(["pip"], pip_config or read_pip_config(), "更新 pip")


def maafw_version_matches() -> bool:
    """同版本覆盖安装时，也要检查 Agent 绑定是否与发布包一致。"""
    requirements = Path("requirements.txt")
    if not requirements.is_file():
        return True
    for line in requirements.read_text(encoding="utf-8").splitlines():
        if line.startswith("maafw=="):
            expected = line.removeprefix("maafw==").strip()
            try:
                installed = metadata.version("maafw").removeprefix("v")
            except metadata.PackageNotFoundError:
                installed = "未安装"
            if installed != expected:
                logger.warning(f"Agent 的 maafw 版本为 {installed}，发布包要求 {expected}")
                return False
    return True


def check_and_install_dependencies():
    """
    检查并安装依赖
    """
    pip_config = read_pip_config()
    enable_pip_update = pip_config.get("enable_pip_update", True)
    enable_pip_install = pip_config.get("enable_pip_install", True)

    current_version = read_interface_version()
    last_version = pip_config.get("last_version", "unknown")

    logger.info(f"启用 pip 安装依赖: {enable_pip_install}")
    logger.info(f"当前版本: {current_version}, 上次运行版本: {last_version}")

    if not enable_pip_install:
        if not maafw_version_matches():
            raise RuntimeError("已禁用 pip 自动安装，请先按 requirements.txt 手动更新 maafw")
        logger.info("已禁用 pip 自动安装")
        return
    need_install = current_version != last_version or current_version == "unknown" or not maafw_version_matches()
    if not need_install:
        logger.info("依赖已就绪，跳过依赖检查与 pip 更新")
        return

    if enable_pip_update:
        if not update_pip(pip_config=pip_config):
            logger.warning("pip 更新失败，继续尝试安装依赖...")

    installed = install_requirements(pip_config=pip_config)
    if not maafw_version_matches():
        raise RuntimeError("Agent 的 maafw 版本与发布包不一致，请检查 pip 安装日志并按 requirements.txt 更新依赖")
    if installed:
        update_pip_config(current_version)
        logger.info("依赖检查完成")
    else:
        logger.warning("依赖安装失败，程序可能无法正常运行")


def read_interface_version(interface_file="./interface.json") -> str:
    """
    读取 interface.json 文件中的版本信息
    """
    candidates = [
        Path(interface_file),
        Path("./interface.json"),
        Path("./assets/interface.json"),
    ]

    for path in candidates:
        if not path.exists():
            continue

        try:
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            return data.get("version", "unknown")
        except Exception:
            logger.exception("读取 interface.json 版本失败")
            return "unknown"

    logger.warning("interface.json 不存在")
    return "unknown"


def update_pip_config(version) -> bool:
    """
    更新 pip 配置文件中的版本信息
    """
    config_path = Path("./config/pip_config.json")
    try:
        config = read_pip_config()
        config["last_version"] = version

        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=4)
        return True
    except Exception as e:
        logger.exception("更新pip配置失败")
        return False


def agent():
    try:
        import custom
        from utils import logger
        from maa.tasker import Tasker
        from maa.library import Library
        from maa.agent.agent_server import AgentServer

        Tasker.set_log_dir("debug")

        try:
            from produce.resources import ResourceUpdater

            ResourceUpdater(parent_dir, log=logger.info).recover()
        except Exception as exc:
            logger.error(f"培育资源恢复未完成，请执行数据库和素材更新：{exc}")

        try:
            from produce.sessions import install_produce_capture

            install_produce_capture()
        except Exception:
            logger.exception("培育会话监听不可用，继续原任务")

        logger.info(f"MaaFW Library version: {Library.version()}")

        socket_id = sys.argv[-1]

        if not AgentServer.start_up(socket_id):
            raise RuntimeError("AgentServer 启动失败，请检查 MaaFramework 版本和连接标识")
        logger.info("AgentServer 启动")
        AgentServer.join()
        from produce.sessions import SESSIONS

        SESSIONS.close_all()
        AgentServer.shut_down()
        logger.info("AgentServer 关闭")
    except Exception as e:
        logger.exception("Agent 运行过程中发生异常")
        raise


def main():
    check_and_install_dependencies()
    agent()


if __name__ == "__main__":
    main()
