"""Editable user settings exposed to the local desktop settings window."""

from collections.abc import Mapping
from contextlib import redirect_stdout
from importlib.util import find_spec
import json
import math
import re
from pathlib import Path
import sys
from typing import Any

from siada.config.conf_store import get_conf_path, read_conf_dict, update_conf
from siada.models.model_base_config import CLAUDE_EXTRA_EFFORTS, VALID_REASONING_EFFORTS
from siada.provider.provider_factory import resolve_provider_by_model
from siada.provider.request_config import same_endpoint


_DEFAULT_DICTATION_SHORTCUT = "Alt+Shift+Space" if sys.platform == "win32" else "Fn"
_DICTATION_SHORTCUT_HELP = (
    "按下组合键或输入键名，例如 Control+Shift+D 或 Alt+Shift+Space。再次按下可停止转录。清空恢复 Alt+Shift+Space。"
    if sys.platform == "win32"
    else "按下组合键或输入键名，例如 Control+Shift+D 或 Alt+Space。再次按下可停止转录。清空恢复 Fn。"
)


def _field(key: str, label: str, help_text: str, kind: str = "text", **options: Any) -> dict:
    return {"key": key, "label": label, "help": help_text, "kind": kind, **options}


def _group(label: str, *fields: dict, description: str | None = None) -> dict:
    group = {"label": label, "fields": fields}
    if description:
        group["description"] = description
    return group


def _choice(key: str, label: str, help_text: str, **choices: str) -> dict:
    return _field(key, label, help_text, "choice", choices=choices)


_HAS_INTERNAL = find_spec("siada.internal") is not None
_PROVIDERS = {"default": "自定义 API"}
if _HAS_INTERNAL:
    _PROVIDERS["li"] = "理想模型服务"
_CUSTOM_DECISION_PROVIDER = "jev"
_DECISION_DEFAULT_PROVIDER = "li" if _HAS_INTERNAL else _CUSTOM_DECISION_PROVIDER
_DECISION_PROVIDERS = {"li": "理想模型服务"} if _HAS_INTERNAL else {}
_DECISION_PROVIDERS[_CUSTOM_DECISION_PROVIDER] = "自定义 API"


def _model_fields(prefix: str, *, full: bool = False, main: bool = False) -> list[dict]:
    model = _field(f"{prefix}.model", "模型名称", "从候选中选择，或输入服务商提供的模型 ID。", "model", example="gpt-4o-mini")
    fields = [
        _field(f"{prefix}.provider", "模型服务", "选择此模型使用的服务。留空时沿用默认路由。", "choice", choices=_PROVIDERS),
        _field(f"{prefix}.base_url", "API 地址", "根据自定义 API 的基础地址匹配模型目录。", example="https://api.example.com/v1"),
        _field(f"{prefix}.api_key", "API 密钥", "用于向自定义 API 验证身份。", "secret"),
    ] if main else []
    fields.append(model)
    if full:
        fields += [
            _field(f"{prefix}.thinking", "扩展思考", "支持扩展思考的模型可使用更多推理过程。", "boolean"),
            _field(f"{prefix}.enable_thinking", "推理开关", "显式控制模型推理。关闭时优先于推理强度设置。", "boolean"),
            _choice(f"{prefix}.reasoning_effort", "推理强度", "可用强度取决于所选模型，默认由模型决定。",
                    **{effort: effort for effort in (*VALID_REASONING_EFFORTS, *CLAUDE_EXTRA_EFFORTS)}),
            _field(f"{prefix}.parallel_tool_calls", "并行工具调用", "允许支持此功能的模型并行发起多个工具调用。", "boolean"),
        ]
    if main:
        fields += [
            _field(f"{prefix}.vision_model", "图像识别模型", "主模型无法读取图片时，由此模型将图片整理为文字。", "model", example="gpt-4o"),
            _field(f"{prefix}.vision_provider", "图像模型服务", "留空时沿用同组的模型服务。", "choice", choices=_PROVIDERS),
        ]
    return fields


_GROUPS = [
    _group("常规",
        _choice("preferred_language", "回复语言", "设置 Siada 回复时使用的语言。", **{"zh-CN": "简体中文", "en": "English"}),
        _field("enable_notification", "完成通知", "较长的任务结束后发送系统通知。默认开启。", "boolean"),
        _field("journal.followup_before_save", "随手记保存前追问",
               "开启后，保存纯文字随手记前会判断是否需要补充。默认关闭，原文直接保存。", "boolean"),
        _choice("ui.theme", "终端配色", "用于命令行界面。默认深色。", dark="深色", light="浅色"),
        _field("ui.no_alt_screen", "终端原生滚动历史", "开启后将输出追加到终端的滚动历史。重新打开 CLI 后生效。", "boolean"),
        _field("auto_update.enabled", "自动更新", "允许后台检查并安装新版本。默认开启。", "boolean"),
        _choice("auto_update.channel", "更新渠道", "选择检查更新时使用的发布渠道。默认正式版。", prod="正式版", beta="预览版", test="测试版"),
        _field("auto_update.check_interval_minutes", "更新检查间隔", "以分钟计。默认 30 分钟。", "integer", minimum=1, example="30"),
    ),
    _group("语音转录",
        _field("dictation.shortcut", "唤醒快捷键",
               _DICTATION_SHORTCUT_HELP,
               "shortcut"),
    ),
    _group("主模型",
        *_model_fields("llm_config", full=True, main=True),
    ),
    _group("辅助模型",
        *_model_fields("fast_llm_config"),
        _field("decision_model_config.enabled", "独立决策模型", "控制结构化决策请求是否使用独立模型。", "boolean"),
        _choice("decision_model_config.provider", "决策模型服务", "选择自定义 API 可编辑其他决策模型设置。",
                **_DECISION_PROVIDERS),
        _field("decision_model_config.model", "决策模型名称", "用于结构化判断的模型 ID。", "model"),
        _field("decision_model_config.endpoint", "决策 API 地址", "用于结构化判断的服务地址。", example="https://api.example.com/v1"),
        _field("decision_model_config.api_key", "决策 API 密钥", "用于向决策模型服务验证身份。", "secret"),
        _field("decision_model_config.timeout", "决策请求超时", "以秒计，大于 0 且最多 5 秒。默认 5 秒。", "number", maximum=5, positive=True, example="5"),
        description="用于 Siada 内置任务，例如记忆整理、浏览器技能提炼。可指定模型名称，留空则使用主模型。",
    ),
    _group("对话与工具",
        _field("code_agent.max_turns", "单次任务轮次上限", "限制一次代码任务可调用模型的轮数。", "integer", minimum=1, example="1000"),
        _field("goal.max_turns", "目标连续验证上限", "连续多次未达成目标后暂停自动继续。默认 6 次。", "integer", minimum=1, example="6"),
        _field("command_timeout", "终端命令超时", "命令执行的时间上限，以秒计。", "integer", minimum=1, example="300"),
        _field("web.enabled", "网页工具", "控制对话能否使用网页搜索和网页读取。默认开启。", "boolean"),
        _field("checkpoint_config.enable", "会话检查点", "为保存和恢复会话状态写入检查点。", "boolean"),
        _field("checkpoint_config.max_checkpoint_files", "检查点保留数量", "单个会话的检查点保留上限。", "integer", minimum=1, example="50"),
        _choice("compaction_strategy", "上下文压缩策略", "长会话达到阈值时整理历史。默认随会话入口自动选择。",
                header_summary="终端默认策略", turn_prune_summary="即时消息默认策略"),
        _field("sub_agent.enabled", "子代理", "允许主代理将独立工作委派给子代理。默认开启。", "boolean"),
        _field("sub_agent.allow_recursive_subagents", "子代理再委派", "开启子代理后，允许子代理再委派一层。默认关闭。", "boolean"),
    ),
    _group("子代理模型", *_model_fields("sub_agent.llm_config", full=True),
           description="模型服务和连接配置沿用主模型，模型名称留空时沿用上级代理的模型。"),
    _group("记忆",
        _field("memory.enabled", "跨会话记忆", "控制记忆读写、检索和对话引用。默认开启。", "boolean"),
        _field("memory.user_profile_enabled", "用户偏好", "在对话中引用已有的用户偏好。默认开启。", "boolean"),
        _field("memory.memory_facts_enabled", "经验记忆", "在对话中引用已有的事实和经验。默认开启。", "boolean"),
        _field("memory.memory_char_limit", "经验记忆字符上限", "每轮最多引用的经验记忆字符数。默认 2200。", "integer", minimum=0, example="2200"),
        _field("memory.user_char_limit", "用户偏好字符上限", "每轮最多引用的用户偏好字符数。默认 1375。", "integer", minimum=0, example="1375"),
        _field("memory.holographic.enabled", "结构化事实记忆", "在跨会话记忆开启时，存储和检索结构化事实。", "boolean"),
    ),
    _group("客户端配置",
        _field("client.enabled", "客户端服务", "启动桌面工作区和浏览器工作区依赖的本地服务。", "boolean"),
        _field("client.port", "本地服务端口", "范围 0 到 65535，0 表示自动分配。默认 4173。", "integer", minimum=0, maximum=65535, example="4173"),
    ),
]

if _HAS_INTERNAL:
    _GROUPS.append(_group("其它",
        _field("headroom.enabled", "Headroom代理", "开启后，经过 Headroom 代理的模型请求会节省 token，但可能影响模型效果。", "boolean"),
    ))

_FIELDS = {field["key"]: field for group in _GROUPS for field in group["fields"]}
_MAIN_API_FIELDS = {"llm_config.base_url", "llm_config.api_key"}
_DECISION_PROVIDER_FIELD = "decision_model_config.provider"
_DECISION_CUSTOM_FIELDS = {
    key for key in _FIELDS if key.startswith("decision_model_config.") and key != _DECISION_PROVIDER_FIELD
}


def _default_labels(values_from_file: dict, main_model: dict) -> dict[str, str]:
    from siada.config.config_loader import (
        AutoUpdateConfig, ClientConfig, Config, GoalConfig, HeadroomConfig,
        HolographicConfig, MemoryConfig, SubAgentConfig,
    )
    from siada.foundation.setting import settings
    from siada.provider.decision.base import DecisionConfig

    # Use the runtime's defaults without loading or initializing conf.yaml.
    values = {
        "dictation.shortcut": _DEFAULT_DICTATION_SHORTCUT,
        "enable_notification": Config.enable_notification,
        "journal.followup_before_save": False,
        "ui.theme": "dark",
        "ui.no_alt_screen": False,
        "code_agent.max_turns": settings.MAX_TURNS,
        "command_timeout": 60,
        "web.enabled": True,
        "checkpoint_config.enable": False,
        "checkpoint_config.max_checkpoint_files": 50,
        "memory.holographic.enabled": HolographicConfig.enabled,
        "headroom.enabled": HeadroomConfig.enabled,
        _DECISION_PROVIDER_FIELD: _DECISION_DEFAULT_PROVIDER,
    }
    sections = {
        "auto_update": AutoUpdateConfig().to_dict(),
        "client": ClientConfig().to_dict(),
        "decision_model_config": DecisionConfig().model_dump(exclude_none=True, exclude={"extra_headers"}),
        "goal": GoalConfig().to_dict(),
        "memory": MemoryConfig().to_dict(),
        "sub_agent": SubAgentConfig().to_dict(),
    }
    for section, defaults in sections.items():
        values.update({f"{section}.{key}": value for key, value in defaults.items() if value is not None})

    labels = {
        "preferred_language": "由会话决定",
        "compaction_strategy": "按会话入口自动选择",
        "decision_model_config.model": "由决策服务决定",
        "sub_agent.llm_config.model": "沿用上级代理的模型",
    }
    provider = values_from_file.get("llm_config.provider") or main_model["defaultProvider"]
    model_default = main_model["customDefaultModel"] if provider == "default" else main_model["internalDefaultModel"]
    labels["llm_config.model"] = model_default or "按模型服务自动选择"
    if main_model["defaultProvider"] in _PROVIDERS:
        values["llm_config.provider"] = main_model["defaultProvider"]
    for key, field in _FIELDS.items():
        if key in values:
            value = values[key]
            if field["kind"] == "boolean":
                labels[key] = "开启" if value else "关闭"
            elif field["kind"] == "choice":
                labels[key] = field["choices"][value]
            elif isinstance(value, list):
                labels[key] = json.dumps(value, ensure_ascii=False) if value else "空列表"
            else:
                labels[key] = str(value)
        elif key.endswith((".thinking", ".enable_thinking", ".reasoning_effort", ".parallel_tool_calls")):
            labels[key] = "随模型设置"
        elif key.endswith(".vision_provider"):
            labels[key] = "沿用同组模型服务"
        elif key.endswith(".provider") and key not in labels:
            labels[key] = "按模型路由决定"
    return labels


def _groups_with_defaults(defaults: dict[str, str]) -> list[dict]:
    groups = []
    for group in _GROUPS:
        fields = []
        for field in group["fields"]:
            label = defaults.get(field["key"])
            if label is not None:
                help_text = field["help"]
                # Earlier desktop builds render only the field help and example.
                if "默认" not in help_text:
                    help_text = f"{help_text} 默认 · {label}"
                fields.append({**field, "default_label": label, "help": help_text})
            else:
                fields.append(field)
        groups.append({**group, "fields": fields})
    return groups


class SettingsError(ValueError):
    """Settings error whose message can be displayed in the desktop window."""


def _model_catalog(path: Path) -> tuple[list[str], dict]:
    from siada.config.model_config import load_user_model_config
    from siada.models.model_run_config import ModelRunConfig
    from siada.provider.models_dev import get_cached_providers_for_ui
    from siada.services.model_info_service import ModelInfoService

    # The catalog loader reports invalid optional catalogs on stdout.
    with redirect_stdout(sys.stderr):
        user_models = load_user_model_config(path.with_name("models.json"))
    user_entries = (user_models.models or []) if user_models else []
    local = list(dict.fromkeys(
        model.model_name for model in user_entries
        if isinstance(model.model_name, str) and model.model_name
    ))
    internal = ModelInfoService.get_selectable_model_names()
    defaults = ModelRunConfig.get_default_config()
    custom_default = user_models.default_model if user_models else None
    try:
        providers = get_cached_providers_for_ui(path.with_name("models-dev-cache.json"))
    except (AttributeError, KeyError, TypeError, ValueError):
        # An invalid optional catalogue must not block the settings form.
        providers = []
    main = {
        "defaultProvider": resolve_provider_by_model(None, defaults.provider),
        "internalDefaultModel": defaults.model_name,
        "customDefaultModel": custom_default if isinstance(custom_default, str) else None,
        "internal": internal,
        "local": local,
        "byAddress": {
            provider["baseUrl"].rstrip("/"): [model["id"] for model in provider["models"]]
            for provider in providers if provider["baseUrl"] and provider["models"]
        },
    }
    return list(dict.fromkeys([*local, *internal])), main


def read_settings(path: Path | None = None) -> dict:
    path = path or get_conf_path()
    errors: list[str] = []
    data = read_conf_dict(path, on_error=errors.append)
    if errors:
        raise SettingsError("无法读取设置。请检查 conf.yaml 的格式和文件权限，再重试。")
    values = {}
    for key, field in _FIELDS.items():
        value: Any = data
        for part in key.split("."):
            value = value.get(part) if isinstance(value, Mapping) else None
        if value is None:
            continue
        if field["kind"] == "secret":
            values[key] = bool(value)
        elif _valid_value(field, value, existing=True):
            if field.get("choices") is _PROVIDERS:
                provider = resolve_provider_by_model(None, value)
                if provider in _PROVIDERS:
                    value = provider
            values[key] = value
    models, main_model = _model_catalog(path)
    return {
        "groups": _groups_with_defaults(_default_labels(values, main_model)),
        "values": values, "models": models, "mainModel": main_model,
    }


def _valid_value(field: dict, value: Any, *, existing: bool = False) -> bool:
    kind = field["kind"]
    if kind == "boolean":
        return type(value) is bool
    if kind in {"integer", "number"}:
        return (
            (type(value) is int or kind == "number" and type(value) is float)
            and (type(value) is int or math.isfinite(value))
            and (existing or (
                field.get("minimum", -math.inf) <= value <= field.get("maximum", math.inf)
                and (not field.get("positive") or value > 0)
            ))
        )
    if kind == "lines":
        return isinstance(value, list) and all(isinstance(item, str) for item in value)
    if kind == "integer_list":
        return isinstance(value, list) and all(type(item) is int and item >= 0 for item in value)
    if not isinstance(value, str) or not value.strip():
        return False
    if kind == "choice":
        return existing or value in field["choices"]
    if kind == "shortcut":
        if value == "Fn":
            return sys.platform != "win32"
        parts = value.split("+")
        allowed_modifiers = {"Control", "Alt", "Shift"} if sys.platform == "win32" else {"Command", "Control", "Alt", "Shift"}
        return (
            len(parts) >= 2 and len(set(parts)) == len(parts)
            and all(part in allowed_modifiers for part in parts[:-1])
            and bool(re.fullmatch(r"[A-Z0-9]|Space|F(?:[1-9]|1[0-9]|2[0-4])", parts[-1]))
        )
    return "\0" not in value


def save_settings(changes: Any, path: Path | None = None) -> None:
    from ruamel.yaml.scalarstring import DoubleQuotedScalarString

    if not isinstance(changes, dict):
        raise SettingsError("设置数据格式有误。")
    for key, value in changes.items():
        field = _FIELDS.get(key)
        if field is None:
            raise SettingsError("提交中包含无法编辑的设置项。")
        if value is not None and not _valid_value(field, value):
            raise SettingsError(f"请检查「{field['label']}」的填写内容。")
    if not changes:
        return

    def quote_strings(value: Any) -> Any:
        # Preserve string types when the runtime reads with PyYAML's YAML 1.1 rules.
        if isinstance(value, str):
            return DoubleQuotedScalarString(value)
        if isinstance(value, list):
            return [quote_strings(item) for item in value]
        if isinstance(value, dict):
            return {quote_strings(key): quote_strings(item) for key, item in value.items()}
        return value

    def apply(data: dict) -> None:
        main = data.get("llm_config")
        main = main if isinstance(main, Mapping) else {}
        main_api_changed = _MAIN_API_FIELDS.intersection(changes)
        fast_model_changed = "fast_llm_config.model" in changes
        if main_api_changed or fast_model_changed:
            from siada.models.model_run_config import ModelRunConfig

            provider = changes.get("llm_config.provider", main.get("provider"))
            if not provider:
                provider = ModelRunConfig.get_default_config().provider
            provider = resolve_provider_by_model(None, provider)
            if provider == "li":
                if main_api_changed:
                    raise SettingsError("理想模型服务使用内置地址和登录凭据。切换到自定义 API 后可编辑 API 设置。")
                raise SettingsError("理想模型服务自动选择辅助模型。切换到自定义 API 后可编辑模型名称。")
        if _DECISION_CUSTOM_FIELDS.intersection(changes):
            decision = data.get("decision_model_config")
            saved_provider = decision.get("provider") if isinstance(decision, Mapping) else None
            decision_provider = changes.get(_DECISION_PROVIDER_FIELD, saved_provider) or _DECISION_DEFAULT_PROVIDER
            if decision_provider != _CUSTOM_DECISION_PROVIDER:
                raise SettingsError("选择自定义 API 后可编辑决策模型的其他设置。")
        old_address = main.get("base_url")
        for key, value in changes.items():
            node = data
            parents = []
            *sections, leaf = key.split(".")
            for section in sections:
                child = node.get(section)
                if child is None:
                    if value is None:
                        break
                    child = node[section] = {}
                if not isinstance(child, dict):
                    raise SettingsError(f"请检查配置文件中 {section} 的格式后重试。")
                parents.append((node, section))
                node = child
            else:
                if value is None:
                    if leaf not in node:
                        continue
                    del node[leaf]
                    for parent, section in reversed(parents):
                        if parent[section]:
                            break
                        del parent[section]
                else:
                    node[leaf] = quote_strings(value)
        if "llm_config.base_url" in changes and not same_endpoint(old_address, changes["llm_config.base_url"]):
            main = data.get("llm_config")
            if isinstance(main, dict):
                # The login wizard's previously selected catalog must not override the new endpoint.
                main.pop("provider_id", None)
                # Headers configured for the previous gateway must not move to a new one.
                main.pop("extra_headers", None)

    # Capture safe validation errors inside the mutator, without writing a partial update.
    errors: list[SettingsError] = []

    def mutate(data: dict) -> bool | None:
        try:
            apply(data)
        except SettingsError as exc:
            errors.append(exc)
            return False

    if not update_conf(mutate, path):
        raise SettingsError("无法保存设置。请检查 conf.yaml 的格式和文件权限，再重试。")
    if errors:
        raise errors[0]