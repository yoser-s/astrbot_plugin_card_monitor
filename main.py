from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Json, Plain
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.api.web import error_response, json_response, request

PLUGIN_NAME = "astrbot_plugin_card_monitor"
PLUGIN_TAG = "[卡片监控]"
STORE_VERSION = 2
DEFAULT_DEDUPE = 600
MAX_DEDUPE = 604800
DEFAULT_NIGHT_START = "02:00"
DEFAULT_NIGHT_END = "07:00"
DEFAULT_NIGHT_START_TEXT = "夜间休眠开始：02:00-07:00 暂停自动转发，群消息保持静默。"
DEFAULT_NIGHT_END_TEXT = "夜间休眠结束：已恢复自动转发。"
NIGHT_CHECK_INTERVAL = 20
MANUAL_END_TEXT = "抓取已结束。"
MANUAL_NO_GROUP_TEXT = "当前群不是结果群，无法开始抓取。"

DEFAULT_RULE = {
    "name": "蜜薯价格",
    "keyword": "蜜薯价格",
    "pattern": "蜜薯价格\\s*([\\d,]+)\\s*枚",
    "min": 400,
    "max": None,
    "enabled": True,
}


def _to_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off", "关")
    return bool(value)


def _to_int(value: Any, default: int) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _to_int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


class RawJson(Json):
    """按 OneBot v11 规范发送卡片：data.data 必须是 JSON 字符串。"""

    def toDict(self):
        return {
            "type": "json",
            "data": {"data": json.dumps(self.data, ensure_ascii=False)},
        }

    async def to_dict(self):
        return self.toDict()


@register(
    PLUGIN_NAME,
    "yosers",
    "按监控组监控群卡片消息：一组可包含多个群、多条规则与多个转发目标",
    "0.5.3",
)
class CardMonitorPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context, config)
        self.config = config
        self._seen: dict[str, float] = {}
        self._last_hit: dict | None = None
        self._loaded_at = time.strftime("%Y-%m-%d %H:%M:%S")
        self._night_states: dict[str, bool] = {}
        self._night_task: asyncio.Task | None = None
        self._manual_sessions: dict[str, dict] = {}
        self._store_path = self._resolve_store_path()
        self._data = self._load_store()
        self._compile()
        self._register_web_apis()
        logger.info(
            f"{PLUGIN_TAG} 已加载 | 监控组 {len(self._data['groups'])} 个 "
            f"| 生效 {self._active_group_count} 个 | 规则 {self._rule_count} 条 "
            f"| 静默群 {len(self._blocked)} 个 | 配置文件 {self._store_path}"
        )

    async def initialize(self):
        auto_groups = [g for g in self._data["groups"] if g["mode"] == "auto"]
        manual_groups = [g for g in self._data["groups"] if g["mode"] == "manual"]
        if self._night_task is None or self._night_task.done():
            self._night_task = asyncio.create_task(self._night_loop())
        logger.info(
            f"{PLUGIN_TAG} 运行模式 | 自动监控组 {len(auto_groups)} 个 "
            f"| 手动触发组 {len(manual_groups)} 个"
        )

    async def terminate(self):
        if self._night_task is not None:
            self._night_task.cancel()
            try:
                await self._night_task
            except asyncio.CancelledError:
                pass
            self._night_task = None
        for session in list(self._manual_sessions.values()):
            task = session.get("task")
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._manual_sessions.clear()

    # ------------------------------------------------------------------
    # 配置存储
    # ------------------------------------------------------------------
    @staticmethod
    def _resolve_store_path() -> Path:
        try:
            base = Path(StarTools.get_data_dir(PLUGIN_NAME))
        except Exception as e:
            logger.warning(f"{PLUGIN_TAG} 获取插件数据目录失败，使用兜底路径: {e}")
            base = Path(os.path.abspath(__file__)).parents[2] / "plugin_data" / PLUGIN_NAME
        base.mkdir(parents=True, exist_ok=True)
        return base / "monitor.json"

    @staticmethod
    def _default_store() -> dict:
        return {
            "version": STORE_VERSION,
            "enable": True,
            "blocked_groups": [],
            "dedupe_seconds": DEFAULT_DEDUPE,
            "dedupe_scope": "sender",
            "dedupe_daily": False,
            "night": {
                "enable": True,
                "start": DEFAULT_NIGHT_START,
                "end": DEFAULT_NIGHT_END,
                "notify_groups": [],
                "pause_private": False,
                "start_text": DEFAULT_NIGHT_START_TEXT,
                "end_text": DEFAULT_NIGHT_END_TEXT,
            },
            "groups": [],
        }

    def _load_store(self) -> dict:
        if self._store_path.exists():
            try:
                raw = json.loads(self._store_path.read_text(encoding="utf-8-sig"))
                return self._normalize_store(raw)
            except Exception as e:
                logger.error(f"{PLUGIN_TAG} 读取配置文件失败，尝试迁移旧配置: {e}")
        migrated = self._migrate_legacy_config()
        if migrated is not None:
            self._save_store(migrated)
            logger.info(f"{PLUGIN_TAG} 已把旧版扁平配置迁移为监控组")
            return migrated
        return self._default_store()

    def _migrate_legacy_config(self) -> dict | None:
        watch = self._norm_ids(self.config.get("watch_groups", []))
        blocked = self._norm_ids(self.config.get("blocked_groups", []))
        targets: list[str] = []
        for item in self._as_list(self.config.get("targets", [])):
            target = self._norm_target(item)
            if target and target not in targets:
                targets.append(target)

        raw_rules = self.config.get("rules_json", "")
        if isinstance(raw_rules, str) and raw_rules.strip():
            try:
                parsed = json.loads(raw_rules)
            except Exception as e:
                logger.warning(f"{PLUGIN_TAG} 旧 rules_json 解析失败，迁移时忽略规则: {e}")
                parsed = []
        elif isinstance(raw_rules, list):
            parsed = raw_rules
        else:
            parsed = []

        rules = [dict(item) for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []
        groups = []
        if watch or targets or rules:
            groups.append(
                {
                    "id": uuid.uuid4().hex[:8],
                    "name": "默认监控组",
                    "enabled": True,
                    "group_ids": watch,
                    "rules": rules,
                    "targets": targets,
                }
            )
        if not groups and not blocked:
            return None

        raw_store = {
            "version": STORE_VERSION,
            "enable": self.config.get("enable", True),
            "blocked_groups": blocked,
            "dedupe_seconds": self.config.get("dedupe_seconds", DEFAULT_DEDUPE),
            "groups": groups,
        }
        return self._normalize_store(raw_store)

    def _save_store(self, data: dict | None = None):
        store = data if data is not None else self._data
        try:
            text = json.dumps(store, ensure_ascii=False, indent=2)
            tmp = self._store_path.with_name(self._store_path.name + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self._store_path)
        except Exception as e:
            logger.error(f"{PLUGIN_TAG} 保存配置失败 {self._store_path}: {e}")

    # ------------------------------------------------------------------
    # 配置规范化
    # ------------------------------------------------------------------
    def _normalize_store(self, raw: Any, strict: bool = False) -> dict:
        if not isinstance(raw, dict):
            if strict:
                raise ValueError("配置必须是 JSON 对象")
            raw = {}

        groups = []
        raw_groups = raw.get("groups")
        if raw_groups is None:
            raw_groups = []
        if not isinstance(raw_groups, list):
            if strict:
                raise ValueError("groups 必须是数组")
            raw_groups = []

        seen_group_ids: set[str] = set()
        global_night = self._normalize_night(raw.get("night"))
        for index, item in enumerate(raw_groups):
            if not isinstance(item, dict):
                if strict:
                    raise ValueError(f"第 {index + 1} 个监控组格式不正确")
                continue
            group = self._normalize_group(item, index, strict, global_night)
            if group["id"] in seen_group_ids:
                group["id"] = uuid.uuid4().hex[:8]
            seen_group_ids.add(group["id"])
            groups.append(group)

        return {
            "version": STORE_VERSION,
            "enable": _to_bool(raw.get("enable", True)),
            "blocked_groups": self._norm_ids(raw.get("blocked_groups", [])),
            "dedupe_seconds": max(
                0, min(MAX_DEDUPE, _to_int(raw.get("dedupe_seconds", DEFAULT_DEDUPE), DEFAULT_DEDUPE))
            ),
            "dedupe_scope": (
                str(raw.get("dedupe_scope") or "sender")
                if str(raw.get("dedupe_scope") or "sender")
                in {"content", "sender", "group", "group_sender"}
                else "sender"
            ),
            "dedupe_daily": _to_bool(raw.get("dedupe_daily", False)),
            "night": self._normalize_night(raw.get("night")),
            "groups": groups,
        }

    def _normalize_night(self, raw: Any) -> dict:
        if not isinstance(raw, dict):
            raw = {}
        start_text = str(raw.get("start_text") or "").strip()[:200] or DEFAULT_NIGHT_START_TEXT
        end_text = str(raw.get("end_text") or "").strip()[:200] or DEFAULT_NIGHT_END_TEXT
        return {
            "enable": _to_bool(raw.get("enable", True)),
            "start": self._norm_hhmm(raw.get("start"), DEFAULT_NIGHT_START),
            "end": self._norm_hhmm(raw.get("end"), DEFAULT_NIGHT_END),
            "notify_groups": self._norm_ids(raw.get("notify_groups", [])),
            "pause_private": _to_bool(raw.get("pause_private", False)),
            "start_text": start_text,
            "end_text": end_text,
        }

    @staticmethod
    def _norm_hhmm(value: Any, default: str) -> str:
        match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(value or ""))
        if not match:
            return default
        hour = int(match.group(1))
        minute = int(match.group(2))
        if 0 <= hour < 24 and 0 <= minute < 60:
            return f"{hour:02d}:{minute:02d}"
        return default

    @staticmethod
    def _hhmm_minutes(value: str, default: int) -> int:
        try:
            hour, minute = str(value).split(":", 1)
            return int(hour) * 60 + int(minute)
        except (TypeError, ValueError):
            return default

    def _normalize_group(
        self, raw: dict, index: int, strict: bool, fallback_night: dict | None = None
    ) -> dict:
        name = str(raw.get("name") or "").strip()[:40] or f"监控组 {index + 1}"
        raw_id = str(raw.get("id") or "").strip()
        gid = raw_id if re.fullmatch(r"[A-Za-z0-9_-]{1,32}", raw_id) else uuid.uuid4().hex[:8]

        raw_rules = raw.get("rules")
        if raw_rules is None:
            raw_rules = []
        if not isinstance(raw_rules, list):
            if strict:
                raise ValueError(f"监控组「{name}」的规则必须是数组")
            raw_rules = []

        rules = []
        seen_rule_ids: set[str] = set()
        for r_index, item in enumerate(raw_rules):
            if not isinstance(item, dict):
                if strict:
                    raise ValueError(f"监控组「{name}」的第 {r_index + 1} 条规则格式不正确")
                continue
            rule = self._normalize_rule(item, name, r_index, strict)
            if rule is None:
                continue
            if rule["id"] in seen_rule_ids:
                rule["id"] = uuid.uuid4().hex[:8]
            seen_rule_ids.add(rule["id"])
            rules.append(rule)

        raw_targets = raw.get("targets")
        if raw_targets is None:
            raw_targets = []
        if not isinstance(raw_targets, list):
            if strict:
                raise ValueError(f"监控组「{name}」的转发目标必须是数组")
            raw_targets = []

        targets = []
        for item in raw_targets:
            target = self._norm_target(item)
            if target is None:
                if strict:
                    raise ValueError(
                        f"监控组「{name}」的转发目标「{item}」格式不正确，应为 group:群号 或 private:QQ号"
                    )
                continue
            if target not in targets:
                targets.append(target)

        raw_night = raw.get("night")
        if not isinstance(raw_night, dict):
            raw_night = fallback_night or {}
        mode = str(raw.get("mode") or "auto").strip().lower()
        if mode not in ("auto", "manual"):
            mode = "auto"

        return {
            "id": gid,
            "name": name,
            "enabled": _to_bool(raw.get("enabled", True)),
            "mode": mode,
            "silent": _to_bool(raw.get("silent", False)),
            "night": self._normalize_night(raw_night),
            "start_delay": max(0, min(86400, _to_int(raw.get("start_delay", 0), 0))),
            "batch_size": max(0, min(10000, _to_int(raw.get("batch_size", 0), 0))),
            "batch_sleep": max(0, min(MAX_DEDUPE, _to_int(raw.get("batch_sleep", 0), 0))),
            "group_ids": self._norm_ids(raw.get("group_ids", [])),
            "manual_seconds": max(
                10, min(86400, _to_int(raw.get("manual_seconds", 300), 300))
            ),
            "rules": rules,
            "targets": targets,
        }

    def _normalize_rule(self, raw: dict, group_name: str, index: int, strict: bool) -> dict | None:
        name = str(raw.get("name") or "").strip()[:40] or f"规则 {index + 1}"
        pattern = str(raw.get("pattern") or "").strip()
        enabled = _to_bool(raw.get("enabled", True))

        if pattern:
            try:
                re.compile(pattern)
            except re.error as e:
                if strict:
                    raise ValueError(f"监控组「{group_name}」的规则「{name}」正则无效: {e}")
                logger.error(f"{PLUGIN_TAG} 监控组「{group_name}」规则「{name}」正则无效，已跳过: {e}")
                return None

        low = _to_int_or_none(raw.get("min"))
        high = _to_int_or_none(raw.get("max"))
        if strict and low is not None and high is not None and low > high:
            raise ValueError(f"监控组「{group_name}」的规则「{name}」最低值不能大于最高值")

        raw_id = str(raw.get("id") or "").strip()
        rule_id = raw_id if re.fullmatch(r"[A-Za-z0-9_-]{1,32}", raw_id) else uuid.uuid4().hex[:8]

        return {
            "id": rule_id,
            "name": name,
            "keyword": str(raw.get("keyword") or "").strip(),
            "pattern": pattern,
            "min": low,
            "max": high,
            "enabled": enabled,
        }

    def _norm_ids(self, value: Any) -> list[str]:
        ids = []
        for item in self._as_list(value):
            digits = self._digits(item)
            if digits and digits not in ids:
                ids.append(digits)
        return ids

    def _norm_target(self, value: Any) -> str | None:
        text = str(value or "").replace("：", ":").strip()
        if not text:
            return None
        kind, sep, sid = text.partition(":")
        if not sep:
            kind, sid = "private", text
        kind = kind.strip().lower()
        sid = self._digits(sid)
        if not sid:
            return None
        if kind in ("group", "群", "g"):
            return f"group:{sid}"
        if kind in ("private", "user", "好友", "私聊", "p", "friend"):
            return f"private:{sid}"
        return None

    @staticmethod
    def _as_list(value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, list):
            return [str(v) for v in value]
        return [part for part in re.split(r"[,，\s]+", str(value)) if part]

    @staticmethod
    def _digits(value: Any) -> str:
        m = re.search(r"\d+", str(value or ""))
        return m.group(0) if m else ""

    # ------------------------------------------------------------------
    # 运行时索引
    # ------------------------------------------------------------------
    def _compile(self, reset_throttle: bool = True):
        self._regex_cache: dict[str, re.Pattern | None] = {}
        self._group_index: dict[str, list[dict]] = {}
        self._active_group_count = 0
        self._rule_count = 0
        for group in self._data["groups"]:
            if not group["enabled"]:
                continue
            self._active_group_count += 1
            for group_id in group["group_ids"]:
                self._group_index.setdefault(group_id, []).append(group)
            for rule in group["rules"]:
                if rule["enabled"] and rule["pattern"]:
                    self._rule_count += 1
        blocked = set(self._data["blocked_groups"])
        for group in self._data["groups"]:
            if group["enabled"] and group.get("silent"):
                blocked.update(group["group_ids"])
        self._blocked = blocked

        now = time.time()
        old_throttle = {} if reset_throttle else getattr(self, "_throttle", {})
        self._throttle = {}
        for group in self._data["groups"]:
            state = old_throttle.get(group["id"])
            if state is None:
                state = {"next_at": now + group["start_delay"], "count": 0}
            self._throttle[group["id"]] = state

        self._warnings = self._build_warnings()

    def _build_warnings(self) -> list[str]:
        warnings = []
        if not self._data["enable"]:
            warnings.append("总开关已关闭，当前不会监控任何消息")
            return warnings
        groups = self._data["groups"]
        if not groups:
            warnings.append("还没有监控组，请新建一组并填入群号")
            return warnings
        enabled_groups = [g for g in groups if g["enabled"]]
        if not enabled_groups:
            warnings.append("所有监控组都已停用")
            return warnings
        no_groups = [g["name"] for g in enabled_groups if not g["group_ids"]]
        if no_groups:
            warnings.append("以下监控组还没有填群号：" + "、".join(no_groups))
        no_targets = [g["name"] for g in enabled_groups if not g["targets"]]
        if no_targets:
            warnings.append("以下监控组还没有转发目标：" + "、".join(no_targets))
        no_pattern = sum(
            1
            for g in enabled_groups
            for r in g["rules"]
            if r["enabled"] and not r["pattern"]
        )
        if no_pattern:
            warnings.append(f"有 {no_pattern} 条规则还没填正则，暂不参与匹配")
        night_missing = [
            g["name"]
            for g in enabled_groups
            if g["mode"] == "auto"
            and g["night"]["enable"]
            and not g["night"]["notify_groups"]
        ]
        if night_missing:
            warnings.append(
                "以下自动监控组开启了夜间休眠但未设置通知群：" + "、".join(night_missing)
            )
        return warnings

    def _regex(self, pattern: str) -> re.Pattern | None:
        if pattern in self._regex_cache:
            return self._regex_cache[pattern]
        try:
            compiled = re.compile(pattern)
        except re.error as e:
            logger.error(f"{PLUGIN_TAG} 正则编译失败，已忽略: {e}")
            compiled = None
        self._regex_cache[pattern] = compiled
        return compiled

    def _runtime_info(self) -> dict:
        auto_groups = [
            g for g in self._data["groups"] if g["enabled"] and g["mode"] == "auto"
        ]
        manual_groups = [
            g for g in self._data["groups"] if g["enabled"] and g["mode"] == "manual"
        ]
        night_active = [
            {
                "name": g["name"],
                "start": g["night"]["start"],
                "end": g["night"]["end"],
            }
            for g in auto_groups
            if self._is_night_now(g)
        ]
        manual_active = [
            {
                "name": g["name"],
                "remaining": max(0, int(self._manual_remaining(g["id"]))),
                "min_override": self._manual_min_override(g["id"]),
            }
            for g in manual_groups
            if self._is_manual_active(g["id"])
        ]
        return {
            "enabled": self._data["enable"],
            "monitor_groups": len(self._data["groups"]),
            "active_groups": self._active_group_count,
            "rules": self._rule_count,
            "blocked_groups": len(self._blocked),
            "watched_groups": sorted(self._group_index.keys()),
            "auto_groups": len(auto_groups),
            "manual_groups": len(manual_groups),
            "night": {
                "active": bool(night_active),
                "active_groups": night_active,
                "enabled_groups": len(
                    [g for g in auto_groups if g["night"]["enable"]]
                ),
            },
            "manual": {
                "active": bool(manual_active),
                "active_groups": manual_active,
            },
            "last_hit": self._last_hit,
            "warnings": self._warnings,
            "loaded_at": self._loaded_at,
            "store_path": str(self._store_path),
        }

    def _is_night_now(self, group: dict | None = None) -> bool:
        night = (group or {}).get("night") or {}
        if not night.get("enable"):
            return False
        start = self._hhmm_minutes(night.get("start"), 120)
        end = self._hhmm_minutes(night.get("end"), 420)
        if start == end:
            return False
        now = datetime.now()
        current = now.hour * 60 + now.minute
        if start < end:
            return start <= current < end
        return current >= start or current < end

    async def _night_loop(self):
        logger.info(f"{PLUGIN_TAG} 夜间休眠检查任务已启动，每 {NIGHT_CHECK_INTERVAL} 秒检查一次")
        while True:
            try:
                valid_ids = set()
                for group in self._data["groups"]:
                    if not group["enabled"] or group["mode"] != "auto":
                        self._night_states.pop(group["id"], None)
                        continue
                    valid_ids.add(group["id"])
                    active = self._is_night_now(group)
                    previous = self._night_states.get(group["id"])
                    if previous is None:
                        self._night_states[group["id"]] = active
                        continue
                    if active != previous:
                        self._night_states[group["id"]] = active
                        if not self._is_manual_active(group["id"]):
                            await self._send_night_notice(group, active)
                for gid in list(self._night_states):
                    if gid not in valid_ids:
                        self._night_states.pop(gid, None)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"{PLUGIN_TAG} 夜间休眠检查异常: {e}")
            await asyncio.sleep(NIGHT_CHECK_INTERVAL)

    async def _send_night_notice(self, group: dict, start: bool):
        night = group["night"]
        groups = night["notify_groups"]
        text = night["start_text"] if start else night["end_text"]
        if not groups:
            logger.warning(
                f"{PLUGIN_TAG} 监控组「{group['name']}」夜间休眠"
                f"{'开始' if start else '结束'}，但未配置通知群"
            )
            return

        platform = self.context.get_platform("aiocqhttp")
        if platform is None:
            logger.error(f"{PLUGIN_TAG} 夜间休眠通知发送失败：找不到 aiocqhttp 平台")
            return
        platform_id = platform.meta().id
        for group_id in groups:
            umo = f"{platform_id}:GroupMessage:{group_id}"
            try:
                await self.context.send_message(umo, MessageChain([Plain(text)]))
                logger.info(
                    f"{PLUGIN_TAG} 监控组「{group['name']}」夜间休眠"
                    f"{'开始' if start else '结束'}通知 -> 群 {group_id}"
                )
            except Exception as e:
                logger.error(f"{PLUGIN_TAG} 夜间休眠通知发送失败 -> 群 {group_id}: {e}")

    # ------------------------------------------------------------------
    # Web API
    # ------------------------------------------------------------------
    def _register_web_apis(self):
        p = PLUGIN_NAME
        self.context.register_web_api(f"/{p}/config", self.api_get_config, ["GET"], "读取卡片监控配置")
        self.context.register_web_api(f"/{p}/config", self.api_save_config, ["POST"], "保存卡片监控配置")
        self.context.register_web_api(f"/{p}/test", self.api_test_rule, ["POST"], "测试一条匹配规则")
        self.context.register_web_api(f"/{p}/status", self.api_status, ["GET"], "读取运行状态")

    async def api_get_config(self):
        return json_response(
            {
                "config": self._data,
                "defaults": self._default_store(),
                "runtime": self._runtime_info(),
            }
        )

    async def api_save_config(self):
        try:
            payload = await request.json(default={})
        except Exception:
            payload = {}
        raw = payload.get("config") if isinstance(payload, dict) else None
        if not isinstance(raw, dict):
            return error_response("配置格式不正确：缺少 config 对象")

        try:
            store = self._normalize_store(raw, strict=True)
        except ValueError as e:
            return error_response(str(e))
        except Exception as e:
            logger.error(f"{PLUGIN_TAG} 保存配置时发生异常: {e}")
            return error_response("保存失败，请检查配置内容")

        self._data = store
        self._compile()
        self._save_store()
        self._last_hit = None
        logger.info(
            f"{PLUGIN_TAG} WebUI 已保存配置 | 监控组 {len(store['groups'])} 个 "
            f"| 生效 {self._active_group_count} 个 | 规则 {self._rule_count} 条"
        )
        return json_response(
            {"ok": True, "config": self._data, "runtime": self._runtime_info()}
        )

    async def api_test_rule(self):
        try:
            payload = await request.json(default={})
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        text = str(payload.get("text") or "")
        raw_rule = payload.get("rule") if isinstance(payload.get("rule"), dict) else {}
        pattern = str(raw_rule.get("pattern") or "").strip()
        keyword = str(raw_rule.get("keyword") or "").strip()
        low = _to_int_or_none(raw_rule.get("min"))
        high = _to_int_or_none(raw_rule.get("max"))

        if not text.strip():
            return json_response({"matched": False, "value": None, "reason": "请先输入一条消息文本"})
        if not pattern:
            return json_response({"matched": False, "value": None, "reason": "规则还没有填写正则"})
        try:
            regex = re.compile(pattern)
        except re.error as e:
            return error_response(f"正则无效: {e}")
        if keyword and keyword not in text:
            return json_response(
                {"matched": False, "value": None, "reason": f"关键词「{keyword}」没有出现在文本中"}
            )
        match = regex.search(text)
        if not match:
            return json_response({"matched": False, "value": None, "reason": "正则未匹配到内容"})
        raw_value = match.group(1) if match.groups() else match.group(0)
        digits = re.sub(r"[^\d]", "", raw_value or "")
        if not digits:
            return json_response(
                {"matched": False, "value": None, "reason": "正则匹配到了，但没有提取到数字"}
            )
        value = int(digits)
        if low is not None and value < low:
            return json_response(
                {"matched": False, "value": value, "reason": f"匹配到 {value}，低于最低值 {low}"}
            )
        if high is not None and value > high:
            return json_response(
                {"matched": False, "value": value, "reason": f"匹配到 {value}，高于最高值 {high}"}
            )
        return json_response(
            {
                "matched": True,
                "value": value,
                "reason": f"命中，提取到数值 {value}，符合阈值范围",
            }
        )

    async def api_status(self):
        return json_response({"runtime": self._runtime_info()})

    # ------------------------------------------------------------------
    # 事件处理
    # ------------------------------------------------------------------
    def _is_manual_active(self, group_id: str) -> bool:
        now = time.time()
        for session in self._manual_sessions.values():
            until = session["groups"].get(group_id, 0)
            if until > now:
                return True
        return False

    def _manual_remaining(self, group_id: str) -> float:
        now = time.time()
        remaining = 0.0
        for session in self._manual_sessions.values():
            until = session["groups"].get(group_id, 0)
            if until > now:
                remaining = max(remaining, until - now)
        return remaining

    def _manual_min_override(self, group_id: str) -> int | None:
        now = time.time()
        newest = None
        for session in self._manual_sessions.values():
            if session["groups"].get(group_id, 0) <= now:
                continue
            if newest is None or session.get("started_at", 0) >= newest.get(
                "started_at", 0
            ):
                newest = session
        if newest is None:
            return None
        return newest.get("min_override")

    def _should_forward_now(self, group: dict) -> bool:
        if not group.get("enabled"):
            return False
        if group.get("mode") == "manual":
            return self._is_manual_active(group["id"])
        return not self._is_night_now(group)

    def _event_target_key(self, event: AstrMessageEvent) -> str:
        group_id = self._digits(event.get_group_id())
        if group_id:
            return f"group:{group_id}"
        return f"private:{self._digits(event.get_sender_id())}"

    def _event_umo(self, event: AstrMessageEvent) -> str:
        platform_id = event.get_platform_id()
        group_id = self._digits(event.get_group_id())
        if group_id:
            return f"{platform_id}:GroupMessage:{group_id}"
        return f"{platform_id}:FriendMessage:{event.get_sender_id()}"

    def _manual_groups_for_event(self, event: AstrMessageEvent) -> list[dict]:
        target_key = self._event_target_key(event)
        return [
            group
            for group in self._data["groups"]
            if group["enabled"]
            and group["mode"] == "manual"
            and target_key in group["targets"]
        ]

    @staticmethod
    def _format_duration(seconds: int) -> str:
        if seconds >= 60 and seconds % 60 == 0:
            return f"{seconds // 60} 分钟"
        return f"{seconds} 秒"

    def _manual_start_text(
        self, durations: list[int], restarted: bool, min_override: int | None = None
    ) -> str:
        prefix = "已重新开始抓取" if restarted else "已开始抓取"
        unique = sorted(set(durations))
        if len(unique) == 1:
            text = f"{prefix}，持续 {self._format_duration(unique[0])}"
        else:
            joined = " / ".join(self._format_duration(d) for d in unique)
            text = f"{prefix}，各组时长 {joined}"
        if min_override is not None:
            text += f"，数值下限 {min_override}"
        return text + "，命中后自动转发。"

    async def _start_manual_capture(
        self,
        umo: str,
        groups: list[dict],
        restarted: bool,
        min_override: int | None = None,
    ):
        now = time.time()
        entries = {
            group["id"]: now + max(10, int(group.get("manual_seconds", 300)))
            for group in groups
        }
        durations = [
            max(10, int(group.get("manual_seconds", 300))) for group in groups
        ]
        existing = self._manual_sessions.get(umo)
        if existing:
            task = existing.get("task")
            if task is not None and not task.done():
                task.cancel()
        session = {
            "groups": entries,
            "min_override": min_override,
            "started_at": now,
        }
        session["task"] = asyncio.create_task(self._manual_timer(umo))
        self._manual_sessions[umo] = session
        text = self._manual_start_text(durations, restarted, min_override)
        await self._send_manual_notice(umo, text)
        logger.info(
            f"{PLUGIN_TAG} 手动抓取{'重新开始' if restarted else '已开始'} | "
            f"监控组 {len(entries)} 个 | 数值下限 "
            f"{min_override if min_override is not None else '按规则'} | 会话 {umo}"
        )

    async def _manual_timer(self, umo: str):
        try:
            session = self._manual_sessions.get(umo)
            if session is None:
                return
            while True:
                now = time.time()
                future = [until for until in session["groups"].values() if until > now]
                if not future:
                    break
                await asyncio.sleep(min(max(future) - now, 5))
            if self._manual_sessions.get(umo) is session:
                self._manual_sessions.pop(umo, None)
                await self._send_manual_notice(umo, MANUAL_END_TEXT)
                logger.info(f"{PLUGIN_TAG} 手动抓取已结束，会话 {umo}")
        except asyncio.CancelledError:
            raise

    async def _send_manual_notice(self, umo: str, text: str):
        if not umo:
            return
        try:
            await self.context.send_message(umo, MessageChain([Plain(text)]))
        except Exception as e:
            logger.error(f"{PLUGIN_TAG} 手动抓取通知发送失败 -> {umo}: {e}")

    @staticmethod
    def _parse_manual_min(text: str) -> tuple[bool, int | None]:
        normalized = text.lstrip("/／").strip().rstrip("。.!！")
        match = re.fullmatch(r"开始抓取(?:\s+([\d,]+))?", normalized)
        if not match:
            return False, None
        min_override = None
        if match.group(1):
            digits = re.sub(r"[^\d]", "", match.group(1))
            if digits:
                min_override = max(0, min(999999999, int(digits)))
        return True, min_override

    @filter.event_message_type(filter.EventMessageType.ALL, priority=3000)
    async def on_manual_command(self, event: AstrMessageEvent):
        if not self._data["enable"]:
            return
        text = str(getattr(event, "message_str", "") or "").strip()
        if not text:
            getter = getattr(event, "get_message_str", None)
            if callable(getter):
                try:
                    text = str(getter() or "").strip()
                except Exception:
                    text = ""
        if not text:
            return
        matched, min_override = self._parse_manual_min(text)
        if not matched:
            return
        if str(event.get_sender_id()) == str(event.get_self_id()):
            return
        umo = self._event_umo(event)
        groups = self._manual_groups_for_event(event)
        if not groups:
            await self._send_manual_notice(umo, MANUAL_NO_GROUP_TEXT)
            event.stop_event()
            return
        restarted = umo in self._manual_sessions
        await self._start_manual_capture(umo, groups, restarted, min_override)
        event.stop_event()

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=2000)
    async def on_group_card(self, event: AstrMessageEvent):
        if not self._data["enable"]:
            return
        group_id = self._digits(event.get_group_id())
        if not group_id:
            return
        monitor_groups = self._group_index.get(group_id, [])
        forward_groups = [g for g in monitor_groups if self._should_forward_now(g)]
        is_blocked = group_id in self._blocked or any(
            not self._should_forward_now(g) for g in monitor_groups
        )
        if not monitor_groups and not is_blocked:
            return

        if forward_groups and str(event.get_sender_id()) != str(event.get_self_id()):
            await self._check_card(event, group_id, forward_groups)

        if is_blocked:
            event.stop_event()

    async def _check_card(
        self, event: AstrMessageEvent, group_id: str, monitor_groups: list[dict]
    ):
        for comp in event.get_messages():
            if not isinstance(comp, Json):
                continue
            payload = self._unwrap_payload(comp.data)
            if not isinstance(payload, dict) or not payload:
                continue
            joined = "\n".join(self._collect_texts(payload)) or json.dumps(
                payload, ensure_ascii=False
            )
            for monitor_group in monitor_groups:
                min_override = self._manual_min_override(monitor_group["id"])
                for rule in monitor_group["rules"]:
                    if not rule["enabled"] or not rule["pattern"]:
                        continue
                    value = self._match_rule(rule, joined, payload, min_override)
                    if value is None:
                        continue
                    await self._forward(
                        event, group_id, payload, monitor_group, rule, joined, value
                    )
                    break

    def _match_rule(
        self,
        rule: dict,
        joined: str,
        payload: dict,
        min_override: int | None = None,
    ) -> int | None:
        haystack = joined or json.dumps(payload, ensure_ascii=False)
        keyword = rule.get("keyword") or ""
        if keyword and keyword not in haystack:
            return None
        regex = self._regex(rule.get("pattern") or "")
        if regex is None:
            return None
        match = regex.search(haystack)
        if not match:
            return None
        raw = match.group(1) if match.groups() else match.group(0)
        digits = re.sub(r"[^\d]", "", raw or "")
        if not digits:
            return None
        value = int(digits)
        low = min_override if min_override is not None else rule.get("min")
        high = rule.get("max")
        if low is not None and value < int(low):
            return None
        if high is not None and value > int(high):
            return None
        return value

    def _unwrap_payload(self, payload: Any) -> dict | None:
        if isinstance(payload, str):
            payload = self._loads(payload)
        guard = 0
        while isinstance(payload, dict) and guard < 5:
            guard += 1
            inner = payload.get("data")
            if isinstance(inner, str) and inner.strip().startswith("{"):
                parsed = self._loads(inner)
                if isinstance(parsed, dict):
                    payload = parsed
                    continue
            break
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _loads(text: str) -> Any:
        try:
            return json.loads(text)
        except Exception:
            return None

    def _collect_texts(self, node: Any, depth: int = 0) -> list[str]:
        if depth > 8:
            return []
        texts: list[str] = []
        if isinstance(node, dict):
            for key, val in node.items():
                k = str(key).lower()
                if isinstance(val, str) and k in {"prompt", "title", "desc", "summary"}:
                    if val.strip():
                        texts.append(val.strip())
                else:
                    texts.extend(self._collect_texts(val, depth + 1))
        elif isinstance(node, list):
            for item in node:
                texts.extend(self._collect_texts(item, depth + 1))
        return texts

    async def _forward(
        self,
        event: AstrMessageEvent,
        group_id: str,
        payload: dict,
        monitor_group: dict,
        rule: dict,
        joined: str,
        value: int,
    ):
        targets = list(monitor_group["targets"])
        if not targets:
            logger.warning(
                f"{PLUGIN_TAG} 监控组「{monitor_group['name']}」命中但未配置转发目标，已跳过"
            )
            return

        manual_active = (
            monitor_group.get("mode") == "manual"
            and self._is_manual_active(monitor_group["id"])
        )
        if (
            monitor_group.get("mode") == "auto"
            and self._is_night_now(monitor_group)
            and not manual_active
        ):
            night = monitor_group["night"]
            if night["pause_private"]:
                logger.info(
                    f"{PLUGIN_TAG} 夜间休眠中，暂停监控组「{monitor_group['name']}」的全部转发"
                )
                return
            targets = [t for t in targets if not t.startswith("group:")]
            if not targets:
                logger.info(
                    f"{PLUGIN_TAG} 夜间休眠中，跳过监控组「{monitor_group['name']}」的群转发"
                )
                return

        now = time.time()
        throttle = self._throttle.setdefault(
            monitor_group["id"], {"next_at": now, "count": 0}
        )
        batch_size = monitor_group.get("batch_size", 0)
        if not manual_active:
            if now < throttle["next_at"]:
                logger.info(
                    f"{PLUGIN_TAG} 监控组「{monitor_group['name']}」节流等待中，"
                    f"剩余 {int(throttle['next_at'] - now)} 秒，跳过群 {group_id}"
                )
                return
            if batch_size > 0 and throttle["count"] >= batch_size:
                batch_sleep = monitor_group.get("batch_sleep", 0)
                throttle["next_at"] = now + batch_sleep
                throttle["count"] = 0
                logger.info(
                    f"{PLUGIN_TAG} 监控组「{monitor_group['name']}」本批已满，"
                    f"休眠 {batch_sleep} 秒，跳过群 {group_id}"
                )
                return

        key_parts = [monitor_group["id"]]
        scope = self._data.get("dedupe_scope", "sender")
        if scope in ("group", "group_sender"):
            key_parts.append(group_id)
        if scope in ("sender", "group_sender"):
            key_parts.append(str(event.get_sender_id()))
        key_parts.append(json.dumps(payload, sort_keys=True, ensure_ascii=False))
        dedupe_daily = bool(self._data.get("dedupe_daily"))
        if dedupe_daily:
            key_parts.append(datetime.now().strftime("%Y-%m-%d"))
        key = hashlib.md5("|".join(key_parts).encode("utf-8")).hexdigest()
        last = self._seen.get(key, 0)
        if dedupe_daily:
            if last:
                logger.info(
                    f"{PLUGIN_TAG} 命中「{monitor_group['name']} / {rule['name']}={value}」"
                    f"但今天已经转发过相同内容，跳过群 {group_id}"
                )
                return
        elif self._data["dedupe_seconds"] > 0 and now - last < self._data["dedupe_seconds"]:
            logger.info(
                f"{PLUGIN_TAG} 命中「{monitor_group['name']} / {rule['name']}={value}」"
                f"但仍在去重窗口，跳过群 {group_id}"
            )
            return
        self._seen[key] = now
        self._seen = {k: v for k, v in self._seen.items() if now - v < 86400}

        self._last_hit = {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "group_id": group_id,
            "monitor_group": monitor_group["name"],
            "rule": rule["name"],
            "value": value,
            "targets": list(targets),
        }

        platform_id = event.get_platform_id()
        sender = event.get_sender_name() or event.get_sender_id()
        summary = (
            f"群 {group_id}（{sender}）命中「{monitor_group['name']} / {rule['name']}」：{value}\n{joined}"
        )
        for target in targets:
            kind, _, sid = target.partition(":")
            sid = self._digits(sid)
            if not sid:
                logger.warning(f"{PLUGIN_TAG} 转发目标格式不正确: {target}")
                continue
            if kind == "group":
                umo = f"{platform_id}:GroupMessage:{sid}"
            elif kind == "private":
                umo = f"{platform_id}:FriendMessage:{sid}"
            else:
                logger.warning(f"{PLUGIN_TAG} 不支持的转发目标类型: {target}")
                continue

            text_sent = False
            if kind == "private":
                # 私聊里的 JSON 卡片在部分 QQ 客户端不显示，先发一份文字摘要兜底
                try:
                    await self.context.send_message(
                        umo, MessageChain([Plain(self._fallback_text(summary, payload))])
                    )
                    text_sent = True
                    logger.info(f"{PLUGIN_TAG} 已转发文字摘要 -> {target}")
                except Exception as e:
                    logger.error(f"{PLUGIN_TAG} 文字摘要转发失败 -> {target}: {e}")

            try:
                await self.context.send_message(umo, MessageChain([RawJson(data=payload)]))
                logger.info(f"{PLUGIN_TAG} 已转发卡片 -> {target} | {summary.splitlines()[0]}")
            except Exception as e:
                logger.error(f"{PLUGIN_TAG} 卡片转发失败 -> {target}: {e}，改发文字摘要")
                if text_sent:
                    continue
                try:
                    await self.context.send_message(
                        umo, MessageChain([Plain(self._fallback_text(summary, payload))])
                    )
                    logger.info(f"{PLUGIN_TAG} 已转发文字摘要 -> {target}")
                except Exception as e2:
                    logger.error(f"{PLUGIN_TAG} 文字摘要转发也失败 -> {target}: {e2}")

        if not manual_active:
            throttle["count"] += 1
            if batch_size > 0 and throttle["count"] >= batch_size:
                batch_sleep = monitor_group.get("batch_sleep", 0)
                throttle["next_at"] = time.time() + batch_sleep
                throttle["count"] = 0
                logger.info(
                    f"{PLUGIN_TAG} 监控组「{monitor_group['name']}」已转发 {batch_size} 条，"
                    f"休眠 {batch_sleep} 秒后继续"
                )

    def _fallback_text(self, summary: str, payload: dict) -> str:
        links = self._collect_links(payload)
        lines = [f"{PLUGIN_TAG} {summary}"]
        lines.extend(links[:3])
        return "\n".join(lines)

    def _collect_links(self, payload: Any, depth: int = 0) -> list[str]:
        if depth > 8:
            return []
        found: list[str] = []
        if isinstance(payload, dict):
            for key, val in payload.items():
                if (
                    isinstance(val, str)
                    and str(key).lower() in {"jumpurl", "qqdocurl", "url"}
                    and val.startswith("http")
                ):
                    if val not in found:
                        found.append(val)
                else:
                    found.extend(self._collect_links(val, depth + 1))
        elif isinstance(payload, list):
            for item in payload:
                found.extend(self._collect_links(item, depth + 1))
        deduped: list[str] = []
        for link in found:
            if link not in deduped:
                deduped.append(link)
        return deduped
