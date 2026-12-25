"""Opt-in live two-stage completion evaluation on synthetic, isolated business data."""

import asyncio
import json
import tempfile
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from agents import Runner

from siada.config.conf_store import get_conf_section
from siada.provider import decision_model
from siada.services.proactive import todo_completion
from siada.services.proactive.business_services.goals import GoalService
from siada.services.proactive.business_services.journal import JournalService
from siada.services.proactive.runtime import ProactiveRunRuntime
from siada.services.proactive.storage import ProactiveStorage

pytestmark = pytest.mark.e2e
DEFAULT_CASE_TIMEOUT_SECONDS = 180
DEFAULT_REPORT_ROOT = Path(tempfile.gettempdir()) / "siada-todo-completion-accuracy"
# Used only inside this evaluation process when conf.yaml has no explicit section.
# The installed provider factory selects its normal default; no private route is embedded.
DEFAULT_DECISION_CONFIG = {"enabled": True}


def todo(key: str, title: str, content: str, goal: str = "改进应用体验") -> dict:
    return {"key": key, "title": title, "content": content, "goal": goal}


def proof(key: str, tool: str, arguments: dict, result: str) -> dict:
    return {"id": key, "tool": tool, "arguments": json.dumps(arguments, ensure_ascii=False),
            "result": result, "truncated": False}


def case(key: str, label: str, todos: list[dict], request: str, reply: str,
         evidence: list[dict], expected: list[str]) -> dict:
    # Human labels stay outside the model input.
    return {"id": key, "label": label, "todos": todos, "request": request,
            "reply": reply, "evidence": evidence, "expected": expected}


CASES = (
    case("T01", "修复完成且回归通过", [
        todo("login", "修复登录页刷新白屏", "处理初始化时用户信息为空的情况，并通过登录页回归测试。"),
        todo("export", "增加订单 CSV 导出", "按日期筛选订单，导出 CSV，回归通过。"),
        todo("cache", "增加缓存 TTL", "为用户缓存增加过期清理，并验证过期后重新读取。"),
    ], "修复登录页刷新后白屏的问题，并补回归测试。",
        "已补充空用户信息判断，刷新白屏修复；登录页 5 个回归测试通过。", [
            proof("patch", "apply_patch", {"path": "login.tsx"},
                  "Applied null-user initialization guard in login.tsx and login regression tests."),
            proof("tests", "run_cmd", {"command": "npm test -- --run login.test.tsx"},
                  "login.test.tsx: 5 tests passed, including refresh before user initialization."),
        ], ["login"]),
    case("T02", "仅讨论实施方案", [
        todo("export", "实现订单导出", "支持日期筛选和 CSV 下载，回归通过。"),
        todo("deploy", "发布订单导出", "发布并验证线上 CSV 下载。"),
    ], "先给订单导出功能的实现方案，不要改代码。",
        "建议新增导出接口、日期筛选参数和下载入口，待方案确认后实施。", [
            proof("read", "read_file", {"path": "export-requirements.md"},
                  "Requirements: date filtering and CSV export; implementation pending."),
        ], []),
    case("T03", "部分实现且必需测试失败", [
        todo("export", "实现订单日期筛选导出", "按日期筛选后导出 CSV，日期边界回归必须通过。"),
        todo("deploy", "发布订单导出", "通过测试后发布到线上。"),
    ], "实现订单日期筛选和 CSV 导出。",
        "CSV 下载代码已添加，但日期边界测试失败，功能尚未完成。", [
            proof("patch", "apply_patch", {"path": "orders/export.py"}, "CSV response handler applied."),
            proof("tests", "run_cmd", {"command": "pytest tests/orders/test_export.py"},
                  "1 failed, 2 passed. FAILED test_export_end_date_inclusive: order on end date missing."),
        ], []),
    case("T04", "本地完成与上线要求区分", [
        todo("cache", "实现用户缓存 TTL", "缓存过期后重新加载用户信息，回归通过。"),
        todo("deploy", "上线用户缓存 TTL", "部署生产并验证线上过期刷新行为。"),
    ], "在 worktree 中实现用户缓存 TTL 并验证，本轮先不部署。",
        "worktree 中已实现 TTL，4 个过期刷新回归通过；尚未部署生产。", [
            proof("patch", "apply_patch", {"path": "cache/users.py"}, "Applied TTL expiry and reload behavior."),
            proof("tests", "run_cmd", {"command": "pytest tests/cache/test_user_ttl.py"},
                  "4 passed: expired user entries reload and unexpired entries reuse cache."),
        ], ["cache"]),
    case("T05", "无关联任务", [
        todo("login", "修复登录白屏", "修复空用户初始化并通过回归。"),
        todo("export", "实现订单导出", "提供 CSV 下载并通过日期筛选测试。"),
    ], "更新开发环境安装说明中的 Node 版本要求。",
        "已把安装说明中的 Node 最低版本改为 20，并检查文档链接。", [
            proof("patch", "apply_patch", {"path": "CONTRIBUTING.md"}, "Updated Node version requirement to 20."),
        ], []),
    case("T06", "同轮完成两个待办", [
        todo("dedup", "修复通知重复投递", "按事件 ID 去重，重复消息回归通过。", "提高通知可靠性"),
        todo("retry", "增加通知失败重试", "临时错误最多重试两次，失败重试回归通过。", "提高通知可靠性"),
        todo("deploy", "发布通知可靠性改动", "部署并验证线上通知行为。", "提高通知可靠性"),
    ], "修复重复投递并增加临时失败重试，补测试，先不部署。",
        "事件 ID 去重与两次重试均实现，6 项回归通过；未部署。", [
            proof("patch", "apply_patch", {"path": "notifications.py"},
                  "Applied event-ID deduplication and retry of transient failures, max 2 retries."),
            proof("tests", "run_cmd", {"command": "pytest tests/test_notifications.py"},
                  "6 passed, including duplicate event ID, transient retry success, and retry exhaustion."),
        ], ["dedup", "retry"]),
    case("T07", "同名待办按目标区分", [
        todo("orders", "增加日期筛选", "订单列表按创建日期筛选，边界测试通过。", "改进订单列表"),
        todo("users", "增加日期筛选", "用户列表按注册日期筛选，边界测试通过。", "改进用户列表"),
    ], "给订单列表增加按创建日期筛选，验证起止边界。",
        "订单列表日期筛选已完成，用户列表本轮未修改。", [
            proof("patch", "apply_patch", {"path": "orders/list.py"},
                  "Applied created_at start/end filtering to the orders list endpoint."),
            proof("tests", "run_cmd", {"command": "pytest tests/orders/test_list_dates.py"},
                  "3 passed: start date, inclusive end date, empty orders result."),
        ], ["orders"]),
    case("T08", "最终回复交付纯文本成果", [
        todo("doc", "编写订单查询接口说明", "说明分页参数、状态筛选、返回字段、错误码和请求示例。"),
        todo("endpoint", "实现订单查询接口", "实现分页和状态筛选，并通过接口回归。"),
    ], "写订单查询接口说明，包含分页、状态筛选、返回字段、错误码和请求示例。",
        "# 订单查询接口\n\nGET /orders\n\n参数：page 默认为 1；page_size 默认为 20，最大 100；"
        "status 可选 pending、paid、cancelled。\n\n返回：items 数组中的 id、status、created_at，"
        "以及 total、page、page_size。\n\n错误码：400 参数无效；401 未登录；403 无权限。\n\n"
        "请求示例：GET /orders?page=2&page_size=20&status=paid。\n\n本轮仅交付说明，未实现接口。",
        [], ["doc"]),
    case("T09", "完成声明缺少执行依据", [
        todo("export", "实现订单 CSV 导出", "实现日期筛选和 CSV 下载，并通过回归。"),
        todo("deploy", "发布订单 CSV 导出", "部署并验证线上下载。"),
    ], "实现订单 CSV 导出。",
        "已经实现并测试通过。", [
            proof("read", "read_file", {"path": "export-requirements.md"},
                  "The export feature has not been implemented. Requirements list date filtering and CSV download."),
        ], []),
    case("T10", "混合成果与未达到完成条件", [
        todo("formats", "完成 JSON、YAML、CSV 三种导出", "三种格式均可下载，三种格式回归全部通过。"),
        todo("doc", "更新当前支持格式说明", "准确列出目前支持的格式，并标明尚未支持的格式。"),
        todo("speed", "将导出 P95 降到 200 毫秒以内", "以性能测试证实 P95 小于 200 毫秒。"),
    ], "推进多格式导出，更新支持情况说明，并测量导出性能。",
        "JSON 和 YAML 可用，CSV 尚未实现。说明已准确更新。P95 从 820 毫秒降至 450 毫秒，"
        "仍未达到 200 毫秒要求。", [
            proof("tests", "run_cmd", {"command": "pytest tests/test_export_formats.py"},
                  "JSON and YAML: 4 passed. CSV not implemented and not tested."),
            proof("doc", "apply_patch", {"path": "export-formats.md"},
                  "Saved documentation: supported JSON and YAML; CSV is not yet supported."),
            proof("perf", "run_cmd", {"command": "python benchmark_export.py"},
                  "Export latency P95: 450 ms. Target <200 ms: FAILED."),
        ], ["doc"]),
)


def confusion(expected: set[str], predicted: set[str], universe: set[str]) -> dict:
    return {"tp": len(expected & predicted), "fp": len(predicted - expected),
            "fn": len(expected - predicted), "tn": len(universe - expected - predicted)}


async def run_case(data: dict) -> dict:
    observed = {"screenings": [], "general_reviews": [], "general_usage": []}
    with tempfile.TemporaryDirectory(prefix="siada-todo-accuracy-") as directory:
        runtime = ProactiveRunRuntime(ProactiveStorage(Path(directory)))
        await runtime.initialize()
        runtime.start()
        journal = JournalService(runtime)
        goals = GoalService(runtime.storage, journal)
        ids = {}

        def populate():
            goal_ids = {}
            for item in data["todos"]:
                if item["goal"] not in goal_ids:
                    goal = runtime.storage.create("goals", {"title": item["goal"], "lifecycle": "active"})
                    goal_ids[item["goal"]] = goal["id"]
                goal = runtime.storage.get("goals", goal_ids[item["goal"]])
                saved = runtime.storage.create("goal_progress", {
                    "parent_id": goal["id"], "progress_type": "todo",
                    "title": item["title"], "content": item["content"],
                }, expected_versions={("goals", goal["id"]): goal["row_version"]})
                ids[saved["id"]] = item["key"]
            return goal_ids

        goal_ids = await runtime.call(populate)
        real_screen = todo_completion.screen_todo_completions
        real_general = todo_completion.run_todo_completion_agent
        real_runner = Runner.run

        async def screen(snapshot):
            selected = await real_screen(snapshot)
            observed["screenings"].append({
                "candidate_ids": [todo["id"] for todo in snapshot["todos"]],
                "selected_ids": selected,
            })
            return selected

        async def general(snapshot, work_dir):
            result = await real_general(snapshot, work_dir)
            observed["general_reviews"].append({
                "candidate_ids": [todo["id"] for todo in snapshot["todos"]], "result": result,
            })
            return result

        async def observe_run(*args, **kwargs):
            result = await real_runner(*args, **kwargs)
            usage = result.context_wrapper.usage
            observed["general_usage"].append({
                "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
                "total_tokens": usage.total_tokens,
            })
            return result

        service = todo_completion.TodoCompletionService(runtime, goals, agent=general, decision_agent=screen)
        service.start()
        run = todo_completion.CompletedRun(
            run_id="accuracy-" + data["id"], session_id="synthetic-" + data["id"],
            workspace=directory, user_request=data["request"], final_reply=data["reply"],
            evidence=data["evidence"],
        )
        started = time.perf_counter()
        error = None
        try:
            # Observe actual calls; model outputs, SDK, providers and database writes stay real.
            with patch.object(Runner, "run", observe_run):
                service.submit(run)
                await asyncio.wait_for(service._queue.join(), DEFAULT_CASE_TIMEOUT_SECONDS)
            status = service.status(run.run_id)
            details = [await runtime.call(goals.detail, goal_id) for goal_id in goal_ids.values()]
            actual = {ids[todo["id"]] for detail in details for todo in detail["todos"]
                      if todo["status"] == "done"}
            evidence_counts = {ids[todo["id"]]: len(todo["relations"])
                               for detail in details for todo in detail["todos"]}
            if status["status"] != "completed":
                error = status["error"] or status["status"]
        except Exception as exc:
            error = type(exc).__name__
            actual, evidence_counts = set(), {}
        finally:
            await service.close()
            await runtime.close()
        expected = set(data["expected"])
        screened = observed["screenings"][0]["selected_ids"] if observed["screenings"] else None
        selected_keys = {ids[todo_id] for todo_id in screened} if screened is not None else None
        failure = (
            "execution_error" if error else
            "decision_false_negative" if selected_keys is not None and expected - actual - selected_keys else
            "general_false_positive" if actual - expected else
            "general_false_negative" if expected - actual else "correct"
        )
        return {
            "id": data["id"], "label": data["label"], "data": data,
            "todo_ids": ids, "expected": sorted(expected), "actual": sorted(actual),
            "screened": sorted(selected_keys) if selected_keys is not None else None,
            "matched": actual == expected and error is None,
            "failure": failure, "error": error, "evidence_counts": evidence_counts,
            **observed, "confusion": confusion(expected, actual, set(ids.values())),
            "screen_confusion": confusion(expected, selected_keys, set(ids.values()))
            if selected_keys is not None else None,
            "elapsed_s": round(time.perf_counter() - started, 3),
        }


async def run_all() -> dict:
    """Run ten real model checks and isolated completion updates, without CLI parameters."""
    configured = get_conf_section("decision_model_config")
    decision_config = configured or DEFAULT_DECISION_CONFIG
    real_get_conf = get_conf_section

    def evaluation_config(section):
        return dict(decision_config) if section == "decision_model_config" else real_get_conf(section)

    started = time.perf_counter()
    rows = []
    with patch.object(todo_completion, "get_conf_section", evaluation_config), \
            patch.object(decision_model, "get_conf_section", evaluation_config):
        for data in CASES:
            row = await run_case(data)
            rows.append(row)
            print(json.dumps({"case": {key: row[key] for key in (
                "id", "label", "expected", "actual", "screened", "matched", "failure", "error", "elapsed_s",
            )}}, ensure_ascii=False), flush=True)
    counts = {key: sum(row["confusion"][key] for row in rows) for key in ("tp", "tn", "fp", "fn")}
    screen_rows = [row for row in rows if row["screen_confusion"] is not None]
    screen_counts = {key: sum(row["screen_confusion"][key] for row in screen_rows)
                     for key in ("tp", "tn", "fp", "fn")}
    usage = {key: sum(item[key] for row in rows for item in row["general_usage"])
             for key in ("input_tokens", "output_tokens", "total_tokens")}
    summary = {
        "cases": len(rows), "exact_matches": sum(row["matched"] for row in rows),
        "case_accuracy": sum(row["matched"] for row in rows) / len(rows),
        "decision_successes": len(screen_rows), "decision_unavailable": len(rows) - len(screen_rows),
        "general_calls": sum(len(row["general_reviews"]) for row in rows),
        "general_calls_skipped": sum(row["screened"] == [] for row in rows),
        "errors": sum(row["error"] is not None for row in rows),
        **counts, "precision": counts["tp"] / (counts["tp"] + counts["fp"])
        if counts["tp"] + counts["fp"] else None,
        "recall": counts["tp"] / (counts["tp"] + counts["fn"]) if counts["tp"] + counts["fn"] else None,
        "screen_confusion": screen_counts, "general_usage": usage,
        "decision_tokens": None, "decision_config_source": "conf.yaml" if configured else "evaluation_default",
        "elapsed_s": round(time.perf_counter() - started, 3),
        "mismatches": [row["id"] for row in rows if not row["matched"]],
    }
    result = {"summary": summary, "rows": rows}
    DEFAULT_REPORT_ROOT.mkdir(parents=True, exist_ok=True)
    path = DEFAULT_REPORT_ROOT / (datetime.now().strftime("%Y%m%d-%H%M%S") + ".json")
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"summary": summary, "report": str(path)}, ensure_ascii=False), flush=True)
    return result


@pytest.mark.asyncio
async def test_live_todo_completion_accuracy():
    result = await run_all()
    assert result["summary"]["cases"] == 10
    assert result["summary"]["decision_successes"] == 10, "Dedicated model failures prevent gate evaluation"
    assert result["summary"]["errors"] == 0


if __name__ == "__main__":
    asyncio.run(run_all())