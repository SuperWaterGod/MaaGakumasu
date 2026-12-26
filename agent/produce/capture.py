"""按配置和容量上限记录画面与动作，不控制游戏。"""

import os
import re
import json
import time
import uuid
import shutil
import hashlib
import logging
import platform
from pathlib import Path
from datetime import datetime, timezone
from importlib.metadata import version

ROOT = Path(__file__).resolve().parents[2]
LOGGER = logging.getLogger(__name__)


def produce_fast_mode(context):
    """读取培育模式；离线工具不传 Context，继续使用显式采集配置。"""
    if context is None:
        return False
    return (context.get_node_data("Produce") or {}).get("attach", {}).get("fast_mode", True) is not False


def produce_onnx_enabled(context):
    return not produce_fast_mode(context) and (context.get_node_data("Produce") or {}).get("attach", {}).get("battle_strategy") == "onnx"


def produce_battle_rules_enabled(context):
    """完整模式默认使用流派策略，旧配置也沿用此默认值。"""
    return not produce_fast_mode(context) and (context.get_node_data("Produce") or {}).get("attach", {}).get("battle_strategy") != "game"


class DecisionCapture:
    def __init__(
        self,
        root: Path,
        metadata: dict,
        *,
        max_bytes=2 * 1024**3,
        min_free_bytes=512 * 1024**2,
        analysis=None,
        console=None,
        console_details=True,
        reward_preview=True,
        save_screenshots=True,
        session_directory=None,
        icon_resources=None,
    ):
        self.run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ_") + uuid.uuid4().hex[:8]
        self.directory = root / self.run_id
        if session_directory is not None:
            data = Path(session_directory) / "data"
            data.mkdir(parents=True, exist_ok=True)
            number = 1
            while True:
                self.directory = data / f"{number:02d}"
                try:
                    self.directory.mkdir()
                    break
                except FileExistsError:
                    number += 1
        else:
            self.directory.mkdir(parents=True)
        self.save_screenshots = save_screenshots
        self._frame_folder = "frames"
        if save_screenshots:
            (self.directory / self._frame_folder).mkdir()
        self._closed = False
        self._frames = {}
        self._analyzing = False
        self.context = None
        self._seq = 0
        self.event_context = ({"session_id": metadata["session_id"], "segment_id": self.run_id}
                              if metadata.get("session_id") else {})
        self._dropped = 0
        self._written = 0
        self._bytes = 0
        self._hashes = {}
        self._max_bytes = max_bytes
        self._min_free_bytes = min_free_bytes
        self._console = console
        self._console_details = console_details
        self.reward_preview_enabled = reward_preview
        self.icon_resources = icon_resources
        self._console_event = None
        self._analysis = None
        self._battle_reader = None
        self.battle_vision = self.skill_catalog = None
        self._battle_observer = None
        self._battle_verifier = None
        self.reward_reader = None
        self.audition_index = None
        self.audition_number = None
        self.observed_max_stamina = None
        self._panel_ocr = None
        self._growth_icons = {}
        self._growth_stage = None
        self._lesson_info = None
        self._idol_card = {}
        self.selection = None
        self.battle_profile = None
        self.shop = None
        self._manifest = {
            "writer_pid": os.getpid(),
            "save_screenshots": save_screenshots,
            "schema_version": 1,
            "run_id": self.run_id,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "status": "recording",
            "metadata": metadata,
            "python_version": platform.python_version(),
            "limits": { "max_bytes": max_bytes, "min_free_bytes": min_free_bytes},
            "reward_preview_enabled": reward_preview,
            "icon_resources": icon_resources,
            "state_fields": {"card_identity": None, "buffs": None, "turn": None, "score": None, "stamina": None},
            "unknown_reason": ("整次培育的分段证据；完整性见培育会话清单。未知牌组、成本和动作确认不推断。"
                               if metadata.get("session_id") else
                               "结构化手牌、剩余回合、数值及可见 Buff 见识别结果；未确认字段保留未知。本目录不代表完整培育。"),
            "derived_state": "analysis/results.jsonl",
            "frame_policy": "720x1280 portrait; unsupported aspect ratios retain original with explicit dimensions",
        }
        self._save_manifest()
        self._events = (self.directory / "events.jsonl").open("a", encoding="utf-8", buffering=1)
        if analysis:
            self.start_analysis(**analysis)

    def _emit_console(self, message, label="对局采集"):
        if self._console:
            try:
                lines = message.strip().splitlines()
                if self._console_details and len(lines) > 1:
                    # MFA 将每条物理日志行作为独立条目渲染，
                    # 因此完整的 Markdown/HTML 折叠块必须保留在同一日志行中。
                    from .console import format_operation
                    self._console(format_operation(lines[0], lines[1:]))
                else:
                    if lines:
                        self._console(lines[0])
                return True
            except Exception:
                LOGGER.exception("无法输出采集摘要，继续采集")
        return False

    @property
    def merged_console_enabled(self):
        return bool(self._console) and self._analysis is not None

    def console_emitted(self, event_id):
        """同步分析已完成，不再轮询或等待后台通知。"""
        return event_id == self._console_event

    def start_analysis(self, resource: Path, database: Path, aliases=None, context=None, *, database_ready=True):
        if context is None:
            return
        from .analysis import analyze_stream

        def notice(message, **extra):
            if extra.get("scope") == "battle_read_ahead":
                from utils import logger
                logger.debug(message)
                return
            if extra.get("scope") == "shop":
                self.shop = extra["shop"]
                if self._console:
                    from .console import format_shop
                    self._console(format_shop(extra["shop"]))
                return
            if extra.get("scope") == "icons":
                if self._console:
                    from .console import format_icon_matches
                    self._console(format_icon_matches(extra["operation"], extra["icon_matches"]))
                return
            if self._emit_console(message) and extra.get("event_id"):
                self._console_event = extra["event_id"]

        def start_selection(reader):
            from .resources import BATTLE_RULES_NAME
            from .selection import SelectionPolicy, song_identity
            from .battle_items import intrinsic_battle_items
            from .battle_policy import choose_profile, load_battle_rules

            bindings = self._manifest["metadata"].get("bindings", {})
            idol = bindings.get("configured_idol", {})
            settings = bindings.get("node_settings", {}).get("ProduceChooseNIAEventFlag", {})
            params = settings.get("action", {}).get("param", {}).get("custom_action_param", {})
            idols_path = database.with_name("idols_cards.json")
            idols = json.loads(idols_path.read_bytes()) if idols_path.is_file() else {}
            pid, _ = song_identity(idols, idol.get("idol_name", ""), idol.get("song_name", ""))
            if bindings.get("difficulty") == "本战":
                params = {"effect": idol.get("effect")} if pid else {}
            elif bindings.get("difficulty") == "预选拔" and not bindings.get("idol_selection_enabled"):
                pid = None
                params = {}
            self.selection = SelectionPolicy(reader.catalog, params.get("effect", ""), pid, bindings.get("scenario"))
            difficulty = bindings.get("difficulty") or []
            if isinstance(difficulty, str):
                difficulty = [difficulty]
            skip = bindings.get("node_settings", {}).get("ProduceSkipPreparation", {}).get("enabled", False)
            verified = (bindings.get("idol_selection_enabled") and not skip) or self._manifest["metadata"].get("resumed_verified_idol")
            actual = self._manifest["metadata"].get("observed_idol_card") or {}
            actual_pid, self._idol_card = song_identity(idols, actual.get("idol"), actual.get("song"))
            if not self._idol_card and (verified or bindings.get("difficulty") == "本战"):
                actual_pid, self._idol_card = song_identity(idols, idol.get("idol_name"), idol.get("song_name"))
            self._intrinsic_items = intrinsic_battle_items(self.selection.rows, actual_pid)
            if len(difficulty) == 1 and produce_battle_rules_enabled(context):
                try:
                    config = load_battle_rules(database.with_name(BATTLE_RULES_NAME))
                    verified_song = pid if verified or bindings.get("difficulty") == "本战" else None
                    self.battle_profile = choose_profile(config, verified_song, params.get("effect"), bindings.get("scenario"), difficulty[0])
                    if self.battle_profile and actual_pid is None and not produce_onnx_enabled(context):
                        self._intrinsic_items = intrinsic_battle_items(self.selection.rows, self.battle_profile["idol_id"])
                except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                    from utils import logger
                    logger.warning(f"读取战斗规则失败，保留饮料并按原逻辑选牌：{exc}")
            return self.selection

        try:
            def bind_battle(observer, verifier, vision, catalog):
                self.battle_vision = vision
                self.skill_catalog = catalog
                self._panel_ocr = vision._read_title
                self._battle_observer = observer
                self._battle_verifier = verifier

            self._analysis = analyze_stream(self.directory, resource, database, aliases,
                                            context=lambda: self.context, emit=notice, icon_resources=self.icon_resources,
                                            database_ready=database_ready,
                                            battle_reader=lambda reader: setattr(self, "_battle_reader", reader),
                                            on_battle_observer=bind_battle, selective_frames=self.save_screenshots,
                                            on_reward_reader=lambda reader: setattr(self, "reward_reader", reader),
                                            selection_factory=start_selection if self.event_context else None)
            next(self._analysis)
        except Exception:
            self._analysis = None
            LOGGER.exception("记录识别初始化失败，继续培育")

    def _read_battle(self, reader, context, *args):
        if self._closed or self._analyzing or self._analysis is None or reader is None:
            return None
        previous = self.context
        self.context = context
        self._analyzing = True
        try:
            return reader(*args)
        except Exception:
            LOGGER.exception("读取战斗画面失败，继续当前任务")
            return None
        finally:
            self.context = previous
            self._analyzing = False

    def read_battle(self, image, candidates=None, *, context, include_item_conditions=True, current=None):
        """读取或复用同一帧的识别结果。记录阶段仍核对图像对象和检测候选。"""
        observation = self._read_battle(self._battle_observer, context, image, candidates, current)
        if observation is not None and self.selection:
            if include_item_conditions:
                from .battle_items import battle_item_conditions
                observation.update(battle_item_conditions(self.selection, getattr(self, "_intrinsic_items", ())))
            observation["audition_index"] = self.audition_index
            observation["idol_card"] = self._idol_card
            observation["catalog_sha256"] = self.selection.catalog.hashes.get("skill_cards")
            observation["max_stamina"] = self.observed_max_stamina
        return observation

    def read_exam_details(self, context, observed):
        """读取当前对局详情；仅保存观测，不推进游戏规则或恢复旧状态。"""
        from utils.task_control import wait_running

        from .onnx_panels import ExamPanels
        from .onnx_runtime import NATIVE_EXAMS, exam_criteria, master_directory, exam_gimmick_prefix

        if self._panel_ocr is None or not self.selection:
            return {}
        state = observed["battle_state"]
        self.context = context
        try:
            directory = master_directory()
            panels = ExamPanels(context, self._panel_ocr, self.selection.rows, directory)
            panel_name = "试镜回合详情"
            lesson = state.get("layout") == "lesson"
            panels.lesson = lesson
            if lesson and self._lesson_info is None:
                from .resources import data_directory

                idols = json.loads((data_directory(ROOT) / "idols_cards.json").read_bytes())
                self._lesson_info = panels.read_lesson_info(idols, max_stamina=self.observed_max_stamina)
                self._idol_card = self._lesson_info["idol_card"]
                observed["idol_card"] = self._idol_card
                self._manifest["metadata"]["observed_idol_card"] = {
                    "idol": self._idol_card["偶像名称"], "song": self._idol_card["歌曲名称"],
                }
                self.observed_max_stamina = self._lesson_info["max_stamina"]
                observed["max_stamina"] = self.observed_max_stamina
                self._save_manifest()
            # 同次观测已经读过课程提示时不要再次点击：该入口会切换提示的显隐。
            details = {"turn": state["lesson_turn"]["turn"]} if lesson and state.get("lesson_turn") else panels.read_turn(lesson=lesson)
            if lesson and details:
                remaining = (state.get("fields", {}).get("turns_remaining") or {}).get("value")
                if type(remaining) is not int or remaining < 1:
                    return {}
                state["lesson_turn"] = {"turn": details["turn"], "limit": details["turn"] + remaining - 1}
                details.update(layout="lesson", step=self._lesson_info["step"], permil=[0, 0, 0], crit=[0, 0, 0])
                level = self._lesson_info["difficulty"]
                details["produce"] = "produce-" + NATIVE_EXAMS["初", level]
            def check_hud():
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    frame = context.tasker.controller.post_screencap().wait().get()
                    ready = context.run_recognition("ProduceRecognitionSkipRound", frame) if frame is not None else None
                    if ready and ready.hit and self._battle_verifier(frame, state, None):
                        return
                    if not wait_running(context.tasker, .35):
                        raise InterruptedError("复核试镜回合时停止")
                raise RuntimeError(f"{panel_name}关闭后无法复核原回合")

            check_hud()
            clock = state.get("lesson_turn") if lesson else state.get("turn_ring")
            if not details or details["turn"] != clock["turn"]:
                return {}
            bindings = self._manifest["metadata"]["bindings"]
            scenario = bindings["scenario"]
            level = bindings.get("difficulty") or []
            index = details.get("audition_index")
            if index != self._growth_stage:
                self._growth_icons.clear()
                self._growth_stage = index
            panels.growth_icons = self._growth_icons
            number = 1 if scenario == "初" else self.audition_number if index == self.audition_index else None
            if len(level) == 1 and not lesson:
                native_id = NATIVE_EXAMS.get((scenario, level[0]))
                if native_id is not None:
                    details["produce"] = f"produce-{native_id}"
                details["crit"] = exam_criteria(self._idol_card, scenario, level[0], index, number)
            panel_name = "战斗日志"
            details["played"] = panels.read_played(details["turn"])
            details["played_source"] = "battle_log"
            if lesson:
                details["score"] = panels.read_lesson_score()
            else:
                details["score"] = panels.player_score
            if lesson and details["score"] is None:
                details["played_error"] = "完整课程日志未能确认本场得分"
                return details
            check_hud()
            if details["played"] is None:
                details["played_error"] = panels.played_failure or "无法从战斗日志确认本回合已用牌"
                return details
            gimmick = exam_gimmick_prefix(self._idol_card, scenario, level[0], index, number) if len(level) == 1 and not lesson else None
            plan = self._idol_card.get("planType")
            final_anomaly = scenario == "NIA" and index == 3 and plan == "ProducePlanType_Plan3"
            panel_name = "效果列表"
            details.update(panels.read_effects(state, directory, gimmick, idol_plan=plan, final_anomaly=final_anomaly))
            check_hud()
            if details.get("status") is None:
                return details
            panel_name = "牌区详情"
            details["piles"] = panels.read_piles(directory)
            details["piles_empty_evidence"] = getattr(panels, "pile_empty_evidence", {})
            check_hud()
            if details["piles"] is None:
                details["piles_error"] = panels.pile_failure
                return details
            panels.correlate_pile_growth(details["piles"], details, directory)
            panels.read_played_variants(details["played"], details["piles"], panels.play_log)
            panel_name = "道具列表"
            details["item_inventory"] = panels.read_items()
            check_hud()
            details["base_turn_limit"] = clock["limit"]
            details["gauges"] = {key: (state.get("fields", {}).get(key) or {}).get("value") for key in ("stamina", "genki", "score")}
            details["gauges"]["max_stamina"] = observed.get("max_stamina")
            anomaly = state.get("anomaly") or {}
            details["current_attribute"] = self._lesson_info["attribute"] if lesson else {1: "Vo", 2: "Da", 3: "Vi"}[clock["remaining_types"][0]]
            if lesson:
                details["lesson_info"] = self._lesson_info
                goal = state.get("lesson_goal")
                if goal and type(details.get("score")) is int:
                    self._lesson_info.setdefault("goal_targets", {})[goal["phase"]] = details["score"] + goal["remaining"]
            details["stance_schedule"] = {
                "next": {"strength": "Concentration", "preservation": "Preservation", "fullPower": "FullPower",
                         "leisurely": "Leisurely", "overPreservation": "OverPreservation"}.get((anomaly.get("next_stance") or {}).get("value")),
                "in": (anomaly.get("transition_after_turns") or {}).get("value"),
            }
            if details.get("additional_uses") is not None:
                # 回合可操作画面保留一次基础用卡机会；牌能否使用由独立的合法动作列表表示。
                details["playable"] = 1 + details["additional_uses"]
            check_hud()
            return details
        finally:
            self.context = None

    def verify_battle_target(self, image, state, target, *, context):
        return self._read_battle(self._battle_verifier, context, image, state, target)

    def prepare_battle(self, image, candidates, *, context, battle_id, frame_observed_at_ns):
        """等待阶段只在手牌与 Buff 连续稳定后执行一次完整读取。"""
        prepared = self._read_battle(self._battle_reader, context, image, candidates)
        if prepared is None:
            return False
        return bool(self.record("battle_read_ahead", image=image, context=context, save_frame=True, battle_id=battle_id,
                                candidates=candidates, frame_observed_at_ns=frame_observed_at_ns, **prepared))

    @classmethod
    def from_config(cls, metadata: dict, console=None, *, session_directory=None, save_screenshots=None, context=None):
        try:
            # 偶像之路共用出牌动作，但不受培育任务选项控制。
            if metadata.get("entry") != "IdolRoadAuto" and produce_fast_mode(context):
                return None
            config_path = ROOT / "config" / "decision_capture.json"
            config = {}
            try:
                if config_path.exists():
                    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
                if not isinstance(config, dict):
                    config = {}
            except (OSError, ValueError):
                LOGGER.warning("采集配置不可读，培育使用默认记录设置")
            if session_directory is None and config.get("enabled") is not True:
                return None

            metadata = dict(
                metadata,
                package_root=str(ROOT),
                maafw_package_version=version("maafw"),
            )
            for interface_path in (ROOT / "interface.json", ROOT / "assets/interface.json"):
                if interface_path.exists():
                    metadata["resource_version"] = json.loads(interface_path.read_text(encoding="utf-8-sig")).get("version")
                    break
            package_data = ROOT / "data" if (ROOT / "data").is_dir() else ROOT / "assets/data"
            resource = ROOT / "resource/base" if (ROOT / "resource/base").is_dir() else ROOT / "assets/resource/base"
            database = package_data / "produce_skill_cards.json"
            from .resources import produce_resources_status
            managed_resources = context is not None and metadata.get("entry") != "IdolRoadAuto"
            icon_resources, database_error = produce_resources_status(ROOT) if managed_resources else (None, None)
            analysis = None
            if (session_directory is not None or config.get("match_cards", True)) and (managed_resources or database.exists()):
                analysis = {"resource": resource, "database": database, "aliases": package_data / "skill_card_aliases.json",
                            "context": context, "database_ready": database_error is None}
            def limit(name, default, minimum):
                try:
                    return max(minimum, int(config.get(name, default)))
                except (ValueError, TypeError, OverflowError):
                    return default
            return cls(
                ROOT / "debug" / "decision_capture",
                metadata,
                session_directory=session_directory,
                save_screenshots=True if save_screenshots is None else save_screenshots,
                max_bytes=limit("max_bytes", 2 * 1024**3, 1024**2),
                min_free_bytes=limit("min_free_bytes", 512 * 1024**2, 0),
                analysis=analysis,
                console=console if config.get("console_summary", True) else None,
                console_details=config.get("console_details", True),
                reward_preview=config.get("reward_preview", True) is True,
                icon_resources=icon_resources,
            )
        except Exception:
            LOGGER.exception("无法开启对局采集，继续原任务")
            return None

    def _retain_frame(self, event, image):
        if not self.save_screenshots or image is None or event["frame"].get("path"):
            return
        event["frame_requested"] = True
        if "image_error" in self._manifest:
            event["frame_missing_reason"] = self._manifest["image_error"]
            return
        try:
            if shutil.disk_usage(self.directory).free < self._min_free_bytes:
                raise OSError("capture_low_disk_space")
            from utils.image_io import bgr_image, encode_png

            encoded = encode_png(bgr_image(image))
            digest = hashlib.sha256(encoded).hexdigest()
            if digest not in self._hashes:
                if self._bytes + len(encoded) > self._max_bytes:
                    raise OSError("capture_size_limit")
                path = f"{self._frame_folder}/frame_{len(self._hashes) + 1:06d}.png"
                (self.directory / path).write_bytes(encoded)
                self._hashes[digest] = path
                self._bytes += len(encoded)
            event["frame"].update(retention="permanent", path=self._hashes[digest], sha256=digest)
        except (OSError, ValueError, RuntimeError) as exc:
            self._manifest["image_error"] = event["frame_missing_reason"] = str(exc)
            self._emit_console("截图保存停止，文字记录与识别继续：" + str(exc))

    def _analyze(self, event, image, context):
        if self._analysis:
            self._analyzing = True
            self.context = context
            try:
                if self._analysis.send((event, image)):
                    self._retain_frame(event, image)
                    next(self._analysis)
            except Exception:
                self._analysis = None
                LOGGER.exception("记录识别失败，继续培育")
            finally:
                self.context = None
                self._analyzing = False

    def record(self, kind: str, *, image=None, context=None, save_frame=False, **data):
        """默认只记录事件并识别内存画面；关键业务位置显式请求保存截图。"""
        if self._closed or self._analyzing:
            return None
        from .icons import icon_operation_available
        operation = "move_cards" if kind.startswith("move_cards_") else data.get("operation")
        if not icon_operation_available(self.icon_resources, operation):
            return None
        try:
            self._seq += 1
            event_id = f"{self.run_id}:{self._seq}"
            event = {"schema_version": 1, "run_id": self.run_id, "event_id": event_id, "seq": self._seq,
                     "time": datetime.now(timezone.utc).isoformat(), "monotonic_ns": time.monotonic_ns(),
                     "kind": kind, **self.event_context, **data}
            if image is not None:
                height, width = image.shape[:2]
                frame = event["frame"] = {"width": width, "height": height, "source_size": [width, height], "resized": False}
                event["frame_requested"] = save_frame
                if save_frame:
                    self._retain_frame(event, image)
                if "sha256" not in frame:
                    frame.update(retention="memory", sha256=hashlib.sha256(image.tobytes()).hexdigest())
            reference = event.get("frame_reference")
            if reference in self._frames:
                event["frame"] = self._frames[reference]
            # 结算兜底帧先同步识别，按需保留后再写事件，确保事件和识别结果使用同一份截图摘要。
            selective = kind in ("settlement_observation", "exam_result_observation") and not save_frame and self.save_screenshots
            if selective:
                self._analyze(event, image, context)
            if "frame" in event:
                self._frames[event_id] = event["frame"]
                if len(self._frames) > 128:
                    self._frames.pop(next(iter(self._frames)))
            self._events.write(json.dumps(event, ensure_ascii=False) + "\n")
            self._written += 1
            if not selective:
                self._analyze(event, image, context)
            if self._written % 10 == 0:
                self._save_manifest()
            return event_id
        except Exception:
            self._dropped += 1
            LOGGER.exception("记录保存失败，继续培育")
            return None

    def close(self, reason="completed"):
        if self._closed:
            return
        self._closed = True
        self._events.close()
        if self._analysis:
            try:
                self._analysis.send(None)
            except StopIteration:
                pass
            except Exception:
                LOGGER.exception("记录识别收尾失败")
            self._analysis = None
        self._battle_reader = None
        self.battle_vision = self.skill_catalog = None
        self._battle_observer = None
        self._battle_verifier = None
        self._manifest.update(status="closed", stop_reason=reason, ended_at=datetime.now(timezone.utc).isoformat())
        self._save_manifest()

    def _save_manifest(self):
        self._manifest.update(events_written=self._written, events_dropped=self._dropped, bytes_written=self._bytes)
        self._manifest["heartbeat_at"] = time.time()
        target = self.directory / "manifest.json"
        from .reporting import atomic_json
        try:
            atomic_json(target, self._manifest)
            self._manifest.pop("manifest_write_error", None)
        except PermissionError as exc:
            # Windows 的短暂共享锁不能终止文字采集；后续心跳继续尝试。
            if not self._manifest.get("manifest_write_error"):
                self._emit_console("记录清单暂时被占用，文字记录继续；稍后重试保存")
            self._manifest["manifest_write_error"] = str(exc)
