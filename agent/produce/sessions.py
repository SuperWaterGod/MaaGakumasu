"""通过只读流水线监听，将路线和对局证据关联到整次培育会话。"""

import re
import json
import uuid
import atexit
import hashlib
import unicodedata
from pathlib import Path
from datetime import datetime, timezone
from functools import lru_cache

from utils import logger
from maa.tasker import TaskerEventSink
from maa.context import ContextEventSink
from maa.event_sink import NotificationType

from .capture import ROOT, DecisionCapture, produce_fast_mode, produce_onnx_enabled, produce_onnx_fallback
from .resources import BATTLE_RULES_NAME, REWARD_RULES_NAME, data_directory, produce_resources_status
from .settlement import HIF_FINAL_NODES

# 记录流水线的动作和对应画面。
ROUTE_NODES = {
    "ProduceChooseGetFlag": "reward",
    "ProduceChooseSkip": "reward_skip",
    "ProduceChooseRecommend": "reward",
    "ProduceChooseEventRecommend": "reward",
    "ProduceChooseFirst": "reward",
    "ProduceChooseByRule": "reward",
    "ProduceChooseConfirm": "reward_confirm",
    "ProduceShoppingFlag": "shop",
    "ProduceShoppingBuySale": "shop",
    "ProduceShoppingBuy": "shop_confirm",
    "ProduceShoppingDecide": "shop_confirm",
    "ProduceShoppingDeleteConfirm": "shop_confirm",
    "ProduceShoppingDrinkFull": "shop_unavailable",
    "ProduceShoppingExit": "shop_exit",
    "ProduceChooseStrengthenFlag": "strengthen",
    "ProduceChooseStrengthenClick": "strengthen",
    "ProduceChooseStrengthen": "strengthen_confirm",
    "ProduceChooseStrengthenConfirm": "shop_confirm",
    "ProduceHIFChangeSource": "delete_copy_exchange",
    "ProduceChooseDeleteFlag": "delete_copy_exchange",
    "ProduceChooseDeleteClick": "delete_copy_exchange_confirm",
}
# 截图只在实际选牌／确认位置保存；奖励和商店使用各自的稳定页面入口。
ROUTE_SCREENSHOT_NODES = {
    "ProduceHIFChangeSource",
    "ProduceChooseStrengthenClick", "ProduceChooseStrengthen", "ProduceChooseDeleteFlag", "ProduceChooseDeleteClick",
    "ProduceShoppingDeleteConfirm", "ProduceChooseStrengthenConfirm",
}
PREPARATION_NODES = {
    "ProduceChooseDifficulty",
    "ProduceHIFFinalIdol",
    "ProduceUseItem",
    "ProduceChooseIdol",
    "ProduceChooseIdolNext",
    "ProduceChooseSupportNext",
    "ProduceChooseMemoryNext",
}
SETTLEMENT_NODES = {"ProduceHIFFinalHistoryClose", "ProduceGeneration", "ProduceFinished", "ProduceHIFExamBonus"}
SETTLEMENT_ENTRIES = SETTLEMENT_NODES | {"ProduceEnd"}
SETTLEMENT_SCREENSHOT_NODES = SETTLEMENT_NODES | {
    "ProduceNext", "ProduceEndNext", "ProduceButton", "ProduceNIAButton", "ProduceHIFButton", "ProduceHIFPassed", "ProduceHIFFailed",
    *HIF_FINAL_NODES,
}
SETTLEMENT_NAVIGATION = {
    "ProduceNext", "ProduceEndNext", "ProduceButton", "ProduceNIAButton", "ProduceHIFButton", "ProduceHIFPassed", "ProduceHIFFailed",
    *HIF_FINAL_NODES, "ProduceHIFFinalHistoryClose",
    "ProduceDecide", "DecideButton",
    "CloseRoundButton", "ProduceEventResultButton", "ProduceSkip", "ProduceSkipED",
    "ProduceSkipChatFlag", "ProduceYes", "ProduceFollow", "Click_1",
}
PROCESS_NODES = {'ProduceHIFRetry', 'ProduceHIFStop', 'ProduceShoppingFlag', 'ProduceGeneration', 'ProduceRecognitionWorkOptions', 'ProduceLackAPDecide', 'ProduceChooseIdolFirstDecide', 'ProduceNIAFailedRetryLastChallenge', 'ProduceExit', 'ProduceFailedStop', 'ProduceChooseDeleteFlag', 'ProduceChooseEventRecommend', 'ProduceWorkFlag', 'ProduceChooseGetFlag', 'ProduceFailedFlag', 'ProduceFailedRetryConfirm', 'ProduceNIAFailedFlag', 'ProduceLackAPCancel', 'ProduceChooseFirst', 'ProduceChooseStrengthenClick', 'ProduceSkipED', 'ProduceKeepDrinkFlag', 'ProduceNIAFailedRetryConfirm', 'ProduceHomeFlag', 'ProduceMirrorFlag', 'ProduceGuideFlag', 'ProduceLackAP', 'ProduceEnd', 'ProduceBackHome', 'ProduceHIFFailedHome', 'ProduceChooseRecommend'}
ENTRY_NODES = {"ProduceStart", "ProduceContinue", "ProduceSkipPreparation", "ProduceEntryFlag"}
GAMEPLAY_NODES = {"ProduceEntry", "ProduceEntryNIA", "ProduceEntryHIF"}
EXAM_RETRY_NODES = {"ProduceFailedRetryConfirm", "ProduceNIAFailedRetryConfirm", "ProduceNIAFailedRetryLastChallenge", "ProduceHIFRetryBattleReady"}
BATTLE_EXIT_NODES = {"ProduceShoppingFlag", "ProduceChooseGetFlag", "ProduceRecognitionWorkOptions"}
FAST_BATTLE_END = EXAM_RETRY_NODES | BATTLE_EXIT_NODES | set(HIF_FINAL_NODES) | {"ProduceStart", "ProduceBackHome", "ProduceMirrorFlag"}
# 跳过准备时可能直接命中重试或结算页，路由入口本身不能证明已进入培育。
RESUME_PAGE_NODES = {
    "ProduceHIFFinalResult",
    "ProduceHIFFinalHistory", "ProduceHIFFinalHistoryClose", "ProduceHIFRetryPrompt",
    "ProduceHIFRetryConfirmResume", "ProduceHIFCompleteSelection", "ProduceFinished",
}
EVENT_NODES = {"ProduceChooseEventFlag", "ProduceChooseNIAEventFlag", "ProduceChooseHIFEventFlag"}


def session_directory_name(bindings):
    """固定开局显示名称；身份未知或文件名非法时使用安全占位。"""
    idol = bindings.get("configured_idol") or {}
    def safe(value, fallback):
        value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value or fallback)).strip(" .")[:48]
        return re.sub(r"\s+", "", value) or fallback
    difficulty = bindings.get("difficulty")
    if isinstance(difficulty, list):
        difficulty = "-".join(str(item) for item in difficulty)
    level = safe(bindings.get("scenario"), "未知剧本") + safe(difficulty, "未知难度")
    return (datetime.now().astimezone().strftime("%Y%m%d_%H%M_")
            + level + "_" + safe(idol.get("idol_name"), "未知偶像") + "_"
            + safe(idol.get("song_name"), "未知歌曲"))


def capture_window(session):
    return bool(session.get("settlement_window") or session.get("post_battle_window"))


def save_json(path, value):
    from .reporting import atomic_json
    atomic_json(path, value)


def final_card_key(text):
    return "".join(unicodedata.normalize("NFKC", text).split())


@lru_cache(maxsize=1)
def shared_song_titles(cards_path):
    """同名曲只有一种已知译名时，供尚未翻译的新卡兼容汉化画面。"""
    try:
        data = json.loads(cards_path.read_bytes())
    except (OSError, ValueError):
        return {}
    titles = {}
    missing = set()
    for rarity in ("SSR", "SR", "R"):
        for row in data.get(rarity, []):
            if row.get("歌曲中文"):
                titles.setdefault(row["歌曲名称"], set()).add(row["歌曲中文"])
            else:
                missing.add(row["歌曲名称"])
    return {song: next(iter(names)) for song, names in titles.items() if song in missing and len(names) == 1}


def translated_song_title(song):
    return shared_song_titles(data_directory(ROOT) / "idols_cards.json").get(song)


def final_card_labels(context, image):
    """本战只取姓名上方括号中的卡名，忽略服装后缀和下方音符栏。"""
    if image is None:
        return set(), set()
    from maa.pipeline import JOCR, JRecognitionType

    detail = context.run_recognition_direct(JRecognitionType.OCR, JOCR(roi=[273, 55, 447, 155]), image)
    names, titles = set(), set()
    for hit in detail.all_results if detail and detail.hit else ():
        if hit.score < .9:
            continue
        text = final_card_key(hit.text)
        if match := re.search(r"[\[【]([^\]】]+)[\]】]", text):
            titles.add(match[1])
        elif hit.box[1] >= 115:
            names.add(text)
    return names, titles


def final_memory_identity(context, image, cards_path):
    """按开始确认页的姓名与卡面标题核对身份，不用普通培育的配置兜底。"""
    names, titles = final_card_labels(context, image)
    if not names or not titles or not cards_path.is_file():
        return {}
    try:
        data = json.loads(cards_path.read_bytes())
    except (OSError, ValueError):
        logger.warning("本战回忆身份未核实，无法读取偶像卡片数据")
        return {}
    shared = shared_song_titles(cards_path)
    matches = [row for rarity in ("SSR", "SR", "R") for row in data.get(rarity, [])
               if any(final_card_key(row[k]) in names for k in ("偶像名称", "偶像中文"))
               and any(final_card_key(title) in titles for title in (row["歌曲名称"], row["歌曲中文"] or shared.get(row["歌曲名称"], "")))]
    if len(matches) != 1:
        return {}
    row = matches[0]
    identity = {"idol_name": row["偶像名称"], "song_name": row["歌曲名称"], "effect": row["推荐效果"]}
    # 复用同一卡片的课程优先级，避免本战正常开局时误用手选偶像的配置。
    try:
        options = json.loads((cards_path.parent.parent / "tasks/produce.json").read_bytes())["option"]
        for case in options[row["偶像名称"] + "卡片"]["cases"]:
            override = case.get("pipeline_override", {})
            target = override.get("ProduceChooseIdol", {}).get("custom_recognition_param", {})
            if target.get("idol_name") == identity["idol_name"] and target.get("song_name") == identity["song_name"]:
                params = override["ProduceChooseNIAEventFlag"]["custom_action_param"]
                identity.update(first=params["first"], second=params["second"])
                break
    except (OSError, ValueError, KeyError):
        logger.warning("未读到本战卡片的课程偏好")
    return identity


def configured_bindings(context):
    def node(name):
        return context.get_node_data(name) or {}

    idol_node = node("ProduceChooseIdol")
    recognition = idol_node.get("recognition", {})
    idol = recognition.get("param", {}).get("custom_recognition_param", {})
    difficulty = node("ProduceChooseDifficulty").get("recognition", {}).get("param", {}).get("expected")
    entry = node("ProduceEntryFlag").get("next", [])
    entry_names = [item.get("name") if isinstance(item, dict) else item for item in entry]
    hif_stage = node("ProduceChooseScenario").get("attach", {}).get("hif_stage")
    difficulty_next = node("ProduceChooseDifficulty").get("next", [])
    skipped = hif_stage == "本战" or (hif_stage == "预选拔" and any(
        (edge.get("name") if isinstance(edge, dict) else edge) == "ProduceChooseIdolNext" for edge in difficulty_next
    ))
    scenario = "NIA" if "ProduceEntryNIA" in entry_names else "初"
    if hif_stage == "本战":
        confirmed = SESSIONS.final_idols.get(context.get_task_job().job_id)
        if confirmed is not None:
            idol = confirmed
        elif node("ProduceSkipPreparation").get("enabled"):
            params = node("ProduceChooseNIAEventFlag").get("action", {}).get("param", {}).get("custom_action_param", {})
            idol = {**idol, "effect": params.get("effect", "")}
        else:
            idol = {}
    return {
        "configured_idol": idol,
        "idol_selection_enabled": idol_node.get("enabled", True) and not skipped,
        "difficulty": hif_stage or difficulty,
        "scenario": "HIF" if hif_stage else scenario,
        "language": node("ProduceLanguage").get("attach", {}).get("language"),
        "idol_level": None,
        "player_level": None,
        "deck": {"cards": None, "complete": False, "source": "visible_observations_only"},
        "node_settings": {
            name: node(name)
            for name in (
                "ProduceChooseIdol",
                "ProduceChooseDifficulty",
                "ProduceChooseScenario",
                "ProduceChooseEventFlag",
                "ProduceChooseNIAEventFlag",
                "ProduceChooseHIFEventFlag",
                "ProduceSkipPreparation",
                "ProduceEntryFlag",
            )
        },
    }


class ProduceSessions:
    def __init__(self):
        self.active = {}
        self.disabled = set()
        self.task_origins = {}
        self.task_entry_times = {}
        self.reward_choices = {}
        self.final_idols = {}
        self.reports_recovered = False

    def prepare_reports(self):
        """首次进入完整模式时补处理历史报告，不在 Agent 启动时执行。"""
        if self.reports_recovered:
            return
        self.reports_recovered = True
        from .reporting import recover_reports, notify_ready_reports

        try:
            recover_reports(ROOT / "debug/produce_sessions")
            notify_ready_reports(ROOT / "debug/produce_sessions", logger.info)
        except Exception:
            logger.exception("历史培育报告处理失败，继续任务")

    def begin(self, context):
        """每次开始培育重新读取模式，并隔离旧任务的采集状态。"""
        key = self.key(context.tasker)
        fast = produce_fast_mode(context)
        self.close(key, "new_task_started", generate_report=not fast)
        self.disabled.discard(key)
        self.task_origins.pop(key, None)
        root_task_id = context.get_task_job().job_id
        self.reward_choices.pop(root_task_id, None)
        if fast:
            return
        self.task_origins[key] = {
            "task_started_at": self.task_entry_times.get(root_task_id) or datetime.now(timezone.utc).isoformat(),
            "root_task_id": root_task_id, "entry_mode": None, "preparations": {}, "recognitions": {},
        }

    @staticmethod
    def key(tasker):
        return hashlib.sha256(tasker.controller.uuid.encode()).hexdigest()[:24]

    def pointer(self, context):
        return ROOT / "debug/produce_sessions" / f"active_{self.key(context.tasker)}.json"

    def get(self, context):
        if not self.active:
            return None
        try:
            session = self.active.get(self.key(context.tasker))
            return session
        except Exception:
            logger.warning("无法关联培育会话，继续原任务")
            return None

    def ensure(self, context, entry="observed_mid_produce", started_at=None, start_source=None, *, fresh_start=False):
        if produce_fast_mode(context):
            return None
        self.prepare_reports()
        key = self.key(context.tasker)
        if key in self.active:
            return self.active[key]
        if key in self.disabled:
            return None
        task_id = context.get_task_job().job_id
        bindings = configured_bindings(context)
        package_data = data_directory(ROOT)
        resource = ROOT / "resource/base" if (ROOT / "resource/base").is_dir() else ROOT / "assets/resource/base"
        database_files = [
            package_data / "produce_skill_cards.json",
            package_data / "produce_reward_items.json",
            package_data / "produce_resources_source.json",
            package_data / "produce_resources_manifest.json",
        ] if produce_resources_status(ROOT)[1] is None else []
        version_files = [
            *database_files,
            package_data / "idols_cards.json",
            package_data / REWARD_RULES_NAME,
            package_data / BATTLE_RULES_NAME,
            resource / "model/detect/cards.onnx",
            *sorted(Path(__file__).parent.glob("*.py")),
            Path(__file__).with_name("onnx_version.json"),
            package_data / "gkms-cli/manifest.json",
            package_data / "gkmsuinet/active.json",
            Path(__file__).with_name("replay.html"),
            ROOT / "agent/custom/reco/produce.py",
            ROOT / "agent/utils/image_io.py",
            ROOT / "agent/custom/action/produce.py",
            *sorted((resource / "pipeline").glob("Produce*.json")),
            *sorted((resource / "image/produce/HIF").glob("*.png")),
            *sorted((resource / "image/produce/settlement").glob("*.png")),
        ]
        version_hashes = {
            (str(path.relative_to(ROOT)).replace("\\", "/") if path.is_relative_to(ROOT) else path.name): hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
            for path in version_files
            if path.exists()
        }
        base = ROOT / "debug/produce_sessions"
        pointer = self.pointer(context)
        previous = None
        fast_battle = False
        origin = self.task_origins.get(key, {})
        # 继续或跳过准备可以接续未完成记录；已结束的记录不能复用。
        explicit_resume = entry in {"ProduceContinue", "ProduceSkipPreparation"} or origin.get("entry_mode") in {"resume", "skip"}
        if pointer.exists() and not fresh_start and explicit_resume:
            try:
                previous = json.loads(pointer.read_text(encoding="utf-8"))
                fast_battle = previous == {"simple_battle": "game"}
                if not isinstance(previous, dict) or previous.get("schema_version") != 4:
                    previous = None
                elif not isinstance(previous.get("session_id"), str) or not re.fullmatch(r"[0-9a-f]{32}", previous["session_id"]):
                    previous = None
                elif (
                    not isinstance(previous.get("bindings"), dict)
                    or not isinstance(previous.get("start_observed"), bool)
                    or not isinstance(previous.get("settlement_observed"), bool)
                    or previous.get("status") not in ("recording", "interrupted")
                    or previous.get("settlement_observed")
                    or previous.get("failure_stop_observed")
                ):
                    previous = None
                elif not previous.get("gameplay_started_at"):
                    # 旧的仅准备阶段记录不属于已中断的游戏存档。
                    previous = None
            except (OSError, ValueError):
                logger.warning("培育续跑索引不可读，将创建部分会话")
            # 继续培育只证明进入了续跑路线，不能独立证明是同一游戏存档。
            # 配置不一致时分别记录，不能静默合并会话。
            if previous and any(previous["bindings"].get(field) != bindings[field] for field in ("scenario", "difficulty")):
                previous = None
            elif previous and bindings["difficulty"] == "本战":
                saved = previous["bindings"].get("configured_idol") or {}
                selected = bindings["configured_idol"]
                if selected and any(selected.get(k) != saved.get(k) for k in ("idol_name", "song_name")):
                    previous = None
                else:
                    bindings["configured_idol"] = saved
            elif previous and previous["bindings"].get("configured_idol") != bindings["configured_idol"]:
                previous = None
        session_id = previous["session_id"] if previous else uuid.uuid4().hex
        bindings["deck"]["deck_id"] = f"{session_id}:deck"
        directory_name = previous["directory_name"] if previous else session_directory_name(bindings)
        if Path(directory_name).name != directory_name or directory_name in (".", ".."):
            directory_name = session_id
        session_directory = base / directory_name
        if not previous:
            base.mkdir(parents=True, exist_ok=True)
            number = 1
            while True:
                try:
                    session_directory.mkdir()
                    break
                except FileExistsError:
                    number += 1
                    session_directory = base / f"{directory_name}_{number}"
            directory_name = session_directory.name
        # previous 已核对存档、歌曲、剧本与难度。续跑时沿用最初实际走过的偶像选择。
        initial = previous["bindings"] if previous else {}
        resumed_idol = bool(previous and previous.get("game_start_observed") and initial.get("idol_selection_enabled")
                            and not initial.get("node_settings", {}).get("ProduceSkipPreparation", {}).get("enabled", False))
        preparation = origin.get("preparations", {}).get("ProduceChooseIdol", {})
        recognized = (preparation.get("recognition") or {}).get("best", {}).get("detail") or {}
        selected_idol = (previous or {}).get("observed_idol_card") or {}
        if recognized.get("observed_idol") and recognized.get("observed_song"):
            selected_idol = {"idol": recognized["observed_idol"], "song": recognized["observed_song"]}
        capture = DecisionCapture.from_config(
            {
                "mode": "agent_actions",
                "coverage": "produce_session_segment",
                "session_id": session_id,
                "policy": (context.get_node_data("Produce") or {}).get("attach", {}).get("battle_strategy", "rules"),
                "onnx_fallback": produce_onnx_fallback(context) if produce_onnx_enabled(context) else None,
                "reward_language_layout": context.get_node_data("ProduceRewardReceive"),
                "bindings": bindings,
                "resumed_verified_idol": resumed_idol,
                "observed_idol_card": selected_idol,
                "entry": entry,
                "task_started_at": (self.task_origins.get(key) or {}).get("task_started_at"),
                "version_files": version_hashes,
            },
            console=logger.info, context=context,
            session_directory=session_directory,
            save_screenshots=bool((context.get_node_data("Produce") or {}).get("attach", {}).get("save_screenshots", False)),
        )
        if not capture:
            self.disabled.add(key)
            return None
        origin = self.task_origins.get(key, {})
        now = started_at or datetime.now(timezone.utc).isoformat()
        state = previous or {
            "schema_version": 4,
            "session_id": session_id,
            "bindings": bindings,
            "started_at": now,
            "start_source": start_source or entry,
            "task_entry_observed": bool(origin),
            "task_started_at": origin.get("task_started_at"),
            "preparation_started_at": origin.get("preparation_started_at"),
            "game_start_observed": fresh_start,
            "gameplay_started_at": now,
            "segments": [],
            "start_observed": fresh_start,
            "settlement_observed": False,
        }
        if fast_battle:
            state["simple_battle"] = "game"
        capture.audition_index = state.get("audition_index")
        capture.audition_number = state.get("audition_number")
        state["observed_idol_card"] = selected_idol
        capture.observed_max_stamina = state.get("observed_max_stamina")
        policy = capture.selection
        saved = state.get("reward_selection", {})
        if policy and saved.get("catalog") == policy.catalog.hashes:
            policy.attributes.update(saved.get("attributes", {}))
            policy.observe(saved["owned"])
            policy.deck_copies.update(saved.get("deck_copies", {}))
            policy.deck_families.update(saved.get("deck_families", policy.family_counts(policy.deck_copies)))
            policy.peak_impression = saved.get("peak_impression", 0)
            policy.item_triggers.update(saved["item_triggers"])
            policy.full_power_seen = saved["full_power_seen"]
        state["timing_basis"] = "gameplay_loop"
        state.setdefault("start_source", entry)
        state.update(status="recording", root_task_id=task_id, directory_name=directory_name)
        state.setdefault("local_started_at", datetime.fromisoformat(state["started_at"]).astimezone().isoformat())
        state.pop("ended_at", None)
        state.pop("stop_reason", None)
        state["segments"].append({"run_id": capture.run_id, "metadata": capture._manifest["metadata"],
                                  "relative_path": str(capture.directory.relative_to(session_directory)).replace("\\", "/")})
        capture.record(
            "produce_session_resume" if previous else "produce_session_start",
            bindings=bindings,
            continuity="explicit_resume_with_matching_configuration" if previous else "new_or_partial",
            context=context,
        )
        session = {
            "capture": capture,
            "state": state,
            "pointer": pointer,
            "path": session_directory / "data/session.json",
            "pending": [],
            "actions": {},
            "recognitions": {},
            "resumed": bool(previous),
            "fresh_game_started_in_segment": fresh_start,
            "gameplay_entry_recorded": False,
            "settlement_window": bool(state.get("ending_phase_started")),
        }
        self.active[key] = session
        self.persist(session)
        save_json(session_directory / "data/report_pending.json", {"requested_at": now, "reason": "session_open"})
        logger.info(f"培育记录－{'继续本局' if previous else '开始本局'}；回放目录：{directory_name}")
        logger.debug(f"培育会话完整 ID: {session_id}; started_at={state['started_at']}")
        return session

    def observe_max_stamina(self, session, health):
        maximum = (health or {}).get("max")
        if type(maximum) is int and maximum > 0 and maximum != session["state"].get("observed_max_stamina"):
            session["capture"].observed_max_stamina = maximum
            session["state"]["observed_max_stamina"] = maximum
            self.persist(session)

    def end_battle(self, session, *, changed=False):
        """确认跨场后统一重置道具计数依据和试镜断点。"""
        session["battle_exit_seen"] = True
        state = session["state"]
        simple = state.pop("simple_battle", None)
        if state.pop("onnx_exam", None) or simple or changed:
            self.persist(session)

    def persist(self, session):
        policy = session["capture"].selection
        if policy:
            session["state"]["reward_selection"] = {
                "catalog": policy.catalog.hashes, "owned": sorted(policy.owned),
                "attributes": policy.attributes,
                "deck_copies": dict(policy.deck_copies),
                "deck_families": dict(policy.deck_families), "peak_impression": policy.peak_impression,
                "item_triggers": policy.item_triggers, "full_power_seen": policy.full_power_seen,
            }
        save_json(session["path"], session["state"])
        save_json(session["pointer"], session["state"])

    def close(self, key, reason, terminal=False, *, generate_report=True):
        session = self.active.pop(key, None)
        if not session:
            return
        capture, state = session["capture"], session["state"]
        capture.record("produce_session_end", reason=reason, terminal=terminal, settlement_observed=state["settlement_observed"])
        capture.close(reason)
        state.update(status="ended" if terminal else "interrupted", stop_reason=reason, ended_at=datetime.now(timezone.utc).isoformat())
        state["segments"][-1].update(
            stop_reason=reason, capture_status=capture._manifest["status"], events_dropped=capture._manifest.get("events_dropped", 0)
        )
        self.persist(session)
        if terminal:
            session["pointer"].unlink(missing_ok=True)
        if generate_report:
            from .reporting import schedule_report

            schedule_report(session["path"].parent.parent)

    def close_all(self):
        for key in list(self.active):
            try:
                self.close(key, "agent_shutdown")
            except Exception:
                logger.exception("培育会话关闭失败")


SESSIONS = ProduceSessions()
atexit.register(SESSIONS.close_all)


def safe_image(context):
    try:
        return context.tasker.controller.cached_image
    except Exception:
        return None


class ProduceContextSink(ContextEventSink):
    def on_node_pipeline_node(self, context, noti_type, detail):
        if noti_type != NotificationType.Failed:
            return
        try:
            session = SESSIONS.get(context)
            if session:
                session["capture"].record("pipeline_failure", image=safe_image(context), save_frame=True, node=detail.name,
                                          frame_source="last_cached_at_failure", game_action_confirmed=None, context=context)
        except Exception:
            logger.exception("培育异常画面记录失败，继续原失败处理")

    def on_node_wait_freezes(self, context, noti_type, detail):
        if detail.phase == "post" and detail.name == "ProduceShoppingFlag":
            if noti_type != NotificationType.Succeeded or produce_fast_mode(context):
                return
            try:
                session = SESSIONS.get(context)
                if session and not session["capture"]._analyzing:
                    if session["capture"].shop is not None:
                        return
                    from .rewards import wait_hif_shelf, shop_exit_visible

                    image = safe_image(context)
                    session["shop_shelf_blocked"] = image is None or not shop_exit_visible(context, image)
                    if session["shop_shelf_blocked"]:
                        return
                    session.pop("shop_exit_observed", None)
                    source = "controller_cached_after_post_wait_freezes"
                    if session["state"]["bindings"].get("scenario") == "HIF":
                        image = wait_hif_shelf(context, image)
                        if image is None or not shop_exit_visible(context, image):
                            session["shop_rule_active"] = True
                            session["shop_stop_reason"] = "货架或点数未稳定，跳过购买"
                            return
                        source = "controller_after_hif_shop_bonus"
                    session["capture"].record(
                        "shop_entry_observation", image=image, save_frame=True, node=detail.name, operation="shop",
                        frame_source=source,
                        wait_freezes={"succeeded": True, "elapsed_ms": detail.elapsed, "roi": list(detail.roi), "parameters": detail.param},
                        game_action_confirmed=None, context=context,
                    )
            except Exception:
                logger.exception("商店入口记录失败，继续原购买流程")
            return
        if detail.phase != "pre" or detail.name not in (SETTLEMENT_ENTRIES | SETTLEMENT_NAVIGATION):
            return
        if noti_type not in (NotificationType.Starting, NotificationType.Succeeded, NotificationType.Failed):
            return
        try:
            session = SESSIONS.get(context)
            if session and (capture_window(session) or detail.name in SETTLEMENT_ENTRIES):
                if noti_type == NotificationType.Starting:
                    session.get("settlement_pre_wait", {}).pop(detail.name, None)
                    return
                session.setdefault("settlement_pre_wait", {})[detail.name] = {
                    "succeeded": noti_type == NotificationType.Succeeded,
                    "elapsed_ms": detail.elapsed, "roi": list(detail.roi), "parameters": detail.param,
                }
        except Exception:
            logger.exception("培育结算等待记录失败，继续任务")

    def on_node_recognition(self, context, noti_type, detail):
        if noti_type not in (NotificationType.Succeeded, NotificationType.Failed):
            return
        if noti_type == NotificationType.Failed and not any(capture_window(item) for item in list(SESSIONS.active.values())):
            return
        if not SESSIONS.active and detail.name not in PREPARATION_NODES:
            return
        try:
            if produce_fast_mode(context):
                return
            session = SESSIONS.get(context)
            if session and session["capture"]._analyzing:
                return
            # 在 DirectHit 兜底之前只保留最近一次图像识别编号。
            # 输入前读取一次画面，不在每个未命中的候选节点上重复读取。
            if session and capture_window(session) and noti_type in (NotificationType.Succeeded, NotificationType.Failed):
                if detail.name != "Click_1":
                    session["settlement_latest_recognition"] = detail.reco_id
            if noti_type != NotificationType.Succeeded:
                return
            if not session:
                origin = SESSIONS.task_origins.get(SESSIONS.key(context.tasker))
                if origin and detail.name in PREPARATION_NODES:
                    origin["recognitions"][detail.name] = context.tasker.get_recognition_detail(detail.reco_id)
                return
            receipt = session.get("await_reward_transition")
            edit = session.get("confirmed_card_edit")
            if edit and detail.name in EVENT_NODES | {
                "ProduceChooseGetFlag", "ProduceChooseStrengthenFlag", "ProduceShoppingFlag", "ProduceCardsFlag", "ProduceKeepDrinkFlag"
            }:
                session["capture"].selection.apply_edit(*session.pop("confirmed_card_edit"))
            if receipt and detail.name in EVENT_NODES | {
                "ProduceKeepDrinkFlag", "ProduceChooseStrengthenFlag", "ProduceChooseDeleteFlag", "ProduceHIFChangeSource",
                "ProduceShoppingFlag", "ProduceCardsFlag"
            }:
                if session["capture"].selection:
                    session["capture"].selection.acquired(receipt["selected"], receipt.get("base_name"))
                session.pop("await_reward_transition")
            # 从考试结果页直接续跑时，没有此前的战斗退出事件开启采集窗口。
            if session and detail.name in {"ProduceHIFPassed", "ProduceHIFFailed", *HIF_FINAL_NODES}:
                session["post_battle_window"] = True
            if session and (detail.name in (set(ROUTE_NODES) | PREPARATION_NODES | SETTLEMENT_ENTRIES)
                            or (capture_window(session) and detail.name in SETTLEMENT_NAVIGATION)):
                reco = context.tasker.get_recognition_detail(detail.reco_id)
                session["recognitions"][detail.name] = reco
            # DirectHit 不会获取新截图，
            # 不能将其输入前缓存当作操作结果画面。
            if session and session["pending"]:
                reco = context.tasker.get_recognition_detail(detail.reco_id)
                algorithm = getattr(reco, "algorithm", None)
                if getattr(algorithm, "value", algorithm) == "DirectHit":
                    return
                raw = getattr(reco, "raw_image", None)
                image = raw if raw is not None and raw.size else safe_image(context)
                for decision_id in session["pending"]:
                    session["capture"].record(
                        "route_after",
                        image=image,
                        decision_id=decision_id,
                        next_node=detail.name,
                        reco_id=detail.reco_id,
                        game_action_confirmed=None,
                        intervening_route_inputs=len(session["pending"]),
                        observation_phase="next_successful_image_recognition",
                        context=context,
                    )
                session["pending"].clear()
        except Exception:
            logger.exception("培育后续观测记录失败，继续任务")

    def on_node_action(self, context, noti_type, detail):
        if (detail.name in SETTLEMENT_NAVIGATION and detail.name not in RESUME_PAGE_NODES
                and not any(capture_window(item) for item in list(SESSIONS.active.values()))):
            return
        watched = (
            PROCESS_NODES
            | ENTRY_NODES
            | GAMEPLAY_NODES
            | EXAM_RETRY_NODES
            | RESUME_PAGE_NODES
            | set(ROUTE_NODES)
            | PREPARATION_NODES
            | SETTLEMENT_ENTRIES
            | SETTLEMENT_NAVIGATION
            | {
                "ProduceHIFFinalConfirm",
                "ProduceShopByRule",
                "ProduceRuleShopDismiss",
                "ProduceShoppingEntry",
                "ProduceGuideExit",
                "ProduceChooseStrengthenDone",
                "Produce",
                "ProduceLoop",
                "ProduceHomeFlag",
                "ProduceBackHome",
                "ProduceHIFFailedHome",
                "ProduceFailedStop",
                "ProduceFailedFlag",
                "ProduceNIAFailedFlag",
                "ProduceFailedRetry",
                "ProduceNIAFailedRetry",
                "ProduceCardsFlag",
            }
            | EVENT_NODES
        )
        if detail.name not in watched:
            return
        try:
            self.observe(context, noti_type, detail)
        except Exception:
            logger.exception("培育事件采集失败，继续任务")

    def observe(self, context, noti_type, detail):
        name = detail.name
        if name == "Produce" and noti_type == NotificationType.Starting:
            SESSIONS.begin(context)
            return
        if name == "ProduceHIFFinalConfirm" and noti_type == NotificationType.Starting:
            identity = final_memory_identity(context, safe_image(context), data_directory(ROOT) / "idols_cards.json")
            SESSIONS.final_idols[detail.task_id] = identity
            if identity:
                logger.info("本战选拔回忆 · {}「{}」", identity["idol_name"], identity["song_name"])
            else:
                logger.warning("未匹配到本战卡面，将沿用游戏当前回忆并使用通用策略")
            return
        # HIF 每局重新计算剧本翻页次数，精简模式也生效。
        if name == "ProduceLoop" and noti_type == NotificationType.Starting:
            SESSIONS.final_idols.pop(detail.task_id, None)
            if (context.get_node_data("ProduceChooseScenario") or {}).get("attach", {}).get("hif_stage") in {"预选拔", "本战"}:
                context.clear_hit_count("ProduceNextPage")
                context.clear_hit_count("ProduceHIFFinalHistory")
        # 选择依据只保留轻量节点名，精简模式也需要它；不读取画面或创建会话。
        if name in {"ProduceChooseFirst", "ProduceChooseRecommend", "ProduceChooseEventRecommend", "ProduceChooseSkip"}:
            if noti_type == NotificationType.Succeeded:
                SESSIONS.reward_choices[context.get_task_job().job_id] = {"policy_node": name}
        if produce_fast_mode(context):
            if noti_type == NotificationType.Succeeded and name in FAST_BATTLE_END:
                SESSIONS.pointer(context).unlink(missing_ok=True)
            return
        key = SESSIONS.key(context.tasker)
        session = SESSIONS.get(context)
        if session and noti_type == NotificationType.Succeeded and name in EXAM_RETRY_NODES:
            # 确认按钮成功后才记入降档，保留原编成供新开场核验。
            state = session["state"]
            if name == "ProduceNIAFailedRetryLastChallenge":
                state["nia_retry"] = "pending"
            elif name == "ProduceNIAFailedRetryConfirm":
                state["nia_retry"] = int(state.get("nia_retry") == "pending")
            SESSIONS.end_battle(session, changed=True)
        if session and name in PROCESS_NODES and name not in ROUTE_NODES:
            if noti_type in (NotificationType.Succeeded, NotificationType.Failed):
                session["capture"].record("pipeline_action", node=name, action_id=detail.action_id,
                                          framework_action_succeeded=noti_type == NotificationType.Succeeded,
                                          game_action_confirmed=None, context=context)
        if noti_type == NotificationType.Starting:
            # 选择难度是实际新开局证据；同偶像同歌曲也不能沿用上一局。
            # 从结算返回主页先收尾，避免后续准备阶段写进旧局。
            if name in {"ProduceStart", "ProduceChooseDifficulty", "ProduceHIFFinalIdol"} or (
                name in {"ProduceLoop", "ProduceHomeFlag"} and session and session["state"].get("ending_phase_started")
            ):
                if session:
                    ended = bool(session["state"].get("ending_phase_started") or session["state"].get("settlement_observed"))
                    SESSIONS.close(key, "returned_home" if ended else "new_preparation_started", terminal=ended)
                    session = None
                origin = SESSIONS.task_origins.setdefault(key, {
                    "task_started_at": None, "root_task_id": context.get_task_job().job_id,
                    "preparations": {}, "recognitions": {},
                })
                saved = origin.get("recognitions", {}).get(name)
                origin.update(entry_mode="fresh", preparations={}, recognitions={name: saved} if saved else {},
                              preparation_started_at=datetime.now(timezone.utc).isoformat())
            if session and name in HIF_FINAL_NODES:
                session["state"]["hif_final_outcome"] = HIF_FINAL_NODES[name]
                session["hif_exam_round"] = session["state"]["hif_exam_round"] = 2
                SESSIONS.end_battle(session, changed=True)
            if name in EVENT_NODES | {"ProduceCardsFlag", "ProduceChooseGetFlag"}:
                session = SESSIONS.get(context)
                if session:
                    session.pop("post_battle_window", None)
                    if not session.get("settlement_window"):
                        session.pop("settlement_latest_recognition", None)
            if name in {"ProduceLoop", "ProduceHomeFlag", "ProduceStart", "ProduceContinue"}:
                session = SESSIONS.get(context)
                if session:
                    session.pop("settlement_window", None)
                    session.pop("settlement_latest_recognition", None)
                    session.pop("settlement_pre_wait", None)
                    session.pop("post_battle_window", None)
                    if session["state"].pop("ending_phase_started", None):
                        SESSIONS.persist(session)
            if name == "ProduceLoop":
                if not SESSIONS.get(context) and key in SESSIONS.task_origins:
                    SESSIONS.task_origins[key].update(entry_mode=None, preparations={}, recognitions={})
                return
            if name in {"ProduceStart", "ProduceContinue", "ProduceSkipPreparation"}:
                origin = SESSIONS.task_origins.setdefault(key, {
                    "task_started_at": None, "root_task_id": context.get_task_job().job_id,
                    "preparations": {}, "recognitions": {},
                })
                if origin:
                    origin["entry_mode"] = {"ProduceStart": "fresh", "ProduceContinue": "resume",
                                            "ProduceSkipPreparation": "skip"}[name]
                    origin["preparation_started_at"] = datetime.now(timezone.utc).isoformat() if name == "ProduceStart" else None
                return
            if name in GAMEPLAY_NODES or (
                name in RESUME_PAGE_NODES and not session and SESSIONS.task_origins.get(key, {}).get("entry_mode") == "skip"
            ):
                session = SESSIONS.get(context)
                origin = SESSIONS.task_origins.get(key, {})
                if not session:
                    session = SESSIONS.ensure(context, name, fresh_start=origin.get("entry_mode") == "fresh")
                if session and not session["gameplay_entry_recorded"]:
                    session["gameplay_entry_recorded"] = True
                    capture = session["capture"]
                    for preparation in origin.get("preparations", {}).values():
                        capture.record("preparation_observation", **preparation, save_frame=True, buffered_before_gameplay=True, context=context)
                    origin.get("preparations", {}).clear()
                    origin.get("recognitions", {}).clear()
                    capture.record("produce_gameplay_entry", node=name, fresh_start=session["fresh_game_started_in_segment"], context=context)
                if name in GAMEPLAY_NODES:
                    return
            session = SESSIONS.get(context)
            if not session:
                if name in PREPARATION_NODES:
                    origin = SESSIONS.task_origins.get(key)
                    if origin:
                        reco = origin["recognitions"].pop(name, None)
                        if name == "ProduceUseItem" and "ProduceHIFFinalIdol" not in origin["preparations"]:
                            return
                        raw = getattr(reco, "raw_image", None)
                        image = raw if raw is not None and raw.size else safe_image(context)
                        origin["preparations"][name] = {
                            "image": image.copy() if image is not None else None, "node": name,
                            "recognition": getattr(reco, "raw_detail", None),
                            "observed_at": datetime.now(timezone.utc).isoformat(),
                        }
                return
            capture = session["capture"]
            if name in SETTLEMENT_ENTRIES:
                session["settlement_window"] = True
                if not session["state"].get("ending_phase_started"):
                    session["state"]["ending_phase_started"] = True
                    SESSIONS.persist(session)
            if name in SETTLEMENT_NAVIGATION or name == "ProduceEnd":
                if capture_window(session):
                    kind = "settlement_observation" if session.get("settlement_window") else "exam_result_observation"
                    self.capture_settlement(session, name, context, kind)
                return
            if name in ROUTE_NODES:
                if name in BATTLE_EXIT_NODES:
                    # 已离开战斗并进入商店、奖励或工作页，下一场的道具次数从头计。
                    SESSIONS.end_battle(session)
                if name == "ProduceShoppingFlag":
                    session.pop("shop_shelf_blocked", None)
                    if capture.shop is not None:
                        return
                elif name == "ProduceShoppingDrinkFull":
                    if not session.get("shop_drinks_full"):
                        logger.info("商店 · 饮料栏已满，跳过其余饮料")
                    session["shop_drinks_full"] = True
                elif name == "ProduceShoppingBuySale":
                    session.pop("shop_rule_active", None)
                node = context.get_node_data(name)
                reco = session["recognitions"].pop(name, None)
                if name == "ProduceChooseGetFlag":
                    from .rewards import reward_kind
                    session["reward_kind"] = reward_kind(getattr(getattr(reco, "best_result", None), "text", ""))
                raw_image = getattr(reco, "raw_image", None)
                purchase = session.get("shop_pending") or {}
                purchase_info = {}
                if name == "ProduceShoppingBuy" and session.get("shop_rule_active") and purchase.get("operation") == "buy":
                    purchase_info["shop_purchase"] = {"name": purchase.get("name"), "price": purchase.get("price")}
                event_id = capture.record(
                    "route_before",
                    save_frame=name in ROUTE_SCREENSHOT_NODES,
                    image=raw_image if raw_image is not None and raw_image.size else safe_image(context),
                    operation=ROUTE_NODES[name],
                    node=name,
                    action_id=detail.action_id,
                    node_settings=node,
                    recognition=getattr(reco, "raw_detail", None),
                    frame_source="recognition_raw" if raw_image is not None and raw_image.size else "controller_cached_at_action_start",
                    candidates_complete=False,
                    actual_cost=None,
                    game_action_confirmed=None,
                    context=context,
                    **purchase_info,
                )
                if event_id:
                    session["actions"][detail.action_id] = event_id
                if name == "ProduceChooseConfirm":
                    session["reward_confirmation_id"] = event_id
            elif name in SETTLEMENT_NODES:
                self.capture_settlement(session, name, context)
                session["state"]["settlement_observed"] = True
                SESSIONS.persist(session)
            elif name in PREPARATION_NODES:
                reco = session["recognitions"].pop(name, None)
                capture.record("preparation_observation", image=safe_image(context), save_frame=True,
                               node=name, recognition=getattr(reco, "raw_detail", None), context=context)
            elif name in {"ProduceFailedFlag", "ProduceNIAFailedFlag", "ProduceFailedRetry", "ProduceNIAFailedRetry"}:
                capture.record("exam_failure_or_retry", image=safe_image(context), save_frame=True, node=name, context=context)
            return
        session = SESSIONS.get(context)
        if not session:
            return
        if name in {"ProduceChooseStrengthenDone", "ProduceChooseDeleteClick"} and noti_type == NotificationType.Succeeded:
            edit = session.pop("pending_card_edit", None)
            if edit and name == "ProduceChooseStrengthenDone" and edit[0] == "strengthen":
                session["capture"].selection.apply_edit(*edit)
            elif edit and name == "ProduceChooseDeleteClick" and edit[0] != "strengthen":
                session["confirmed_card_edit"] = edit
        if name == "ProduceShopByRule" and noti_type == NotificationType.Succeeded:
            choice = session.pop("shop_choice")
            session["shop_rule_active"] = True
            session.setdefault("shop_used", set()).add(choice["attempt"])
            session["shop_pending"] = choice
            session["shop_dismiss_clicks"] = 0
            if choice["operation"] == "buy":
                logger.info(f"商店 · 自动 · 拟{choice['reason']}（{choice['price']} P）")
        if name == "ProduceRuleShopDismiss" and noti_type == NotificationType.Succeeded:
            session["shop_dismiss_clicks"] = session.get("shop_dismiss_clicks", 0) + 1
        if name == "ProduceCardsFlag" and noti_type == NotificationType.Succeeded:
            # 初/NIA 成功或失败都可能先显示结果，再直接进入回忆生成。
            # 旁路观察原有翻页，直到下一场战斗、路线或奖励。
            # 动画中的兜底点击次数不固定，不能据此截断最终评价页。
            session["post_battle_window"] = True
            return
        if name == "ProduceShoppingEntry" and noti_type == NotificationType.Succeeded:
            session.pop("shop_exit_observed", None)
        if noti_type == NotificationType.Succeeded and (
            name == "ProduceShoppingExit" or (name == "ProduceGuideExit" and session.get("shop_rule_active"))
        ):
            session["shop_exit_observed"] = True
            session["capture"].shop = None
            for field in ("shop_used", "shop_rule_active", "shop_drinks_full", "shop_choice", "shop_pending",
                          "shop_balance", "shop_stop_reason", "shop_shelf_blocked", "shop_dismiss_clicks", "shop_shelf_visibility"):
                session.pop(field, None)
        if detail.action_id in session["actions"]:
            decision = session["actions"].pop(detail.action_id)
            action = context.tasker.get_action_detail(detail.action_id)
            if name == "ProduceChooseConfirm":
                action = session.pop("reward_receive_action", None) or action
            input_id = session["capture"].record(
                "route_input_result",
                decision_id=decision,
                node=name,
                action_id=detail.action_id,
                framework_action_succeeded=noti_type == NotificationType.Succeeded,
                action_detail=getattr(action, "raw_detail", None),
                actual_point=list(action.result.point) if action and getattr(action.result, "point", None) else None,
                actual_box=list(action.box) if action else None,
                game_action_confirmed=None,
                context=context,
            )
            if noti_type == NotificationType.Succeeded and name in {
                "ProduceChooseFirst", "ProduceChooseRecommend", "ProduceChooseEventRecommend", "ProduceChooseSkip", "ProduceChooseByRule",
            }:
                session["reward_choice"] = {
                    "decision_id": decision, "input_event_id": input_id, "policy_node": name,
                    "actual_point": list(action.result.point) if action and getattr(action.result, "point", None) else None,
                }
                if name == "ProduceChooseByRule":
                    session["reward_choice"].update(session.pop("rule_reward", {}))
            if decision:
                session["pending"].append(decision)
        if noti_type == NotificationType.Succeeded:
            if name in {"ProduceFailedStop", "ProduceHIFStop", "ProduceHIFExamBonus"}:
                if name == "ProduceHIFStop":
                    session["settlement_window"] = True
                    session["state"]["ending_phase_started"] = True
                session["state"]["failure_stop_observed"] = True
                SESSIONS.persist(session)
            elif name in {"ProduceBackHome", "ProduceHIFFailedHome"}:
                if name == "ProduceHIFFailedHome" or session["state"].get("hif_final_outcome") == "failed":
                    session["state"]["failure_stop_observed"] = True
                if session.get("settlement_window") and session["state"]["bindings"].get("scenario") == "HIF":
                    session["state"]["settlement_observed"] = True
                SESSIONS.close(
                    key, "failure_returned_home" if session["state"].get("failure_stop_observed") else "returned_home", terminal=True
                )

    @staticmethod
    def capture_settlement(session, name, context, kind="settlement_observation"):
        reco = session["recognitions"].pop(name, None)
        algorithm = getattr(reco, "algorithm", None)
        raw = getattr(reco, "raw_image", None)
        source = "recognition_raw"
        reco_id = getattr(reco, "reco_id", None)
        freeze = session.get("settlement_pre_wait", {}).pop(name, None)
        waited_image = safe_image(context) if freeze is not None else None
        if waited_image is not None and waited_image.size:
            # Maa 在 pre_wait_freezes 之后发出 Action.Starting，
            # 此时识别原图已经较旧，应读取等待后的最新缓存画面。
            raw = waited_image
            source = "controller_cached_after_pre_wait_freezes"
            session.pop("settlement_latest_recognition", None)
        elif reco and getattr(algorithm, "value", algorithm) != "DirectHit" and (raw is None or not raw.size):
            raw = safe_image(context)
            source = "controller_cached_before_image_node_action"
        has_waited_image = waited_image is not None and bool(waited_image.size)
        if not has_waited_image and (getattr(algorithm, "value", algorithm) == "DirectHit" or raw is None or not raw.size):
            latest_id = session.pop("settlement_latest_recognition", None)
            if not latest_id:
                return  # 输入前的旧缓存不作为新观察。
            reco = context.tasker.get_recognition_detail(latest_id)
            algorithm = getattr(reco, "algorithm", None)
            if not reco or getattr(algorithm, "value", algorithm) == "DirectHit":
                return
            reco_id, raw = latest_id, getattr(reco, "raw_image", None)
            source = "latest_image_recognition_before_fallback"
            if raw is None or not raw.size:
                raw = safe_image(context)
                source = "controller_cached_after_image_recognition_before_fallback"
            if raw is None or not raw.size:
                return
        else:
            session.pop("settlement_latest_recognition", None)
        digest = hashlib.sha256(raw.tobytes()).hexdigest()
        if digest == session.get("settlement_last_frame"):
            return
        session["settlement_last_frame"] = digest
        session["capture"].record(
            kind, image=raw, save_frame=name in SETTLEMENT_SCREENSHOT_NODES, node=name, reco_id=reco_id,
            recognition=getattr(reco, "raw_detail", None), frame_source=source,
            wait_freezes=freeze,
            observation_phase="ending_navigation_before_input" if kind == "settlement_observation" else "post_battle_navigation_before_input",
            evaluation_page_confirmed=None,
            context=context,
        )


class ProduceTaskSink(TaskerEventSink):
    def on_tasker_task(self, tasker, noti_type, detail):
        if noti_type == NotificationType.Starting:
            if detail.entry == "Produce":
                SESSIONS.task_entry_times[detail.task_id] = datetime.now(timezone.utc).isoformat()
            return
        try:
            # 客户端发送任务结束通知时，Agent 回调不能安全地反向查询控制器，
            # 因此使用之前保存的任务编号关联收尾。
            for key, session in list(SESSIONS.active.items()):
                if detail.task_id == session["state"]["root_task_id"]:
                    failed = bool(session["state"].get("failure_stop_observed"))
                    reason = "failure_terminated" if failed else "task_ended_without_home"
                    if not failed and noti_type == NotificationType.Cancelled:
                        # 外部停止保留续跑指针，游戏内已确认的失败仍按终局处理。
                        reason = "task_cancelled"
                    SESSIONS.close(key, reason, terminal=failed)
            for key, origin in list(SESSIONS.task_origins.items()):
                if origin.get("root_task_id") == detail.task_id:
                    SESSIONS.task_origins.pop(key, None)
            SESSIONS.task_entry_times.pop(detail.task_id, None)
            SESSIONS.reward_choices.pop(detail.task_id, None)
            SESSIONS.final_idols.pop(detail.task_id, None)
        except Exception:
            logger.exception("培育会话收尾失败，继续任务")


def install_produce_capture():
    from maa.agent.agent_server import AgentServer

    AgentServer.add_context_sink(ProduceContextSink())
    AgentServer.add_tasker_sink(ProduceTaskSink())
