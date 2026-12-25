"""Opt-in live journal decision evaluation; excluded from automatic discovery."""

import asyncio
import json
import time
from unittest.mock import patch

import pytest

from siada.config.conf_store import get_conf_section
from siada.provider import decision_model
from siada.provider.decision.base import DecisionConfig
from siada.provider.decision.factory import get_decision_provider
from siada.services.proactive.business_services.journal import INFORMATION_THRESHOLD, configured_model
from siada.services.proactive.models import now


# Edit synthetic work records and human expectations here before running the batch.
# Expectations are never sent to the model.
CASES = (
    ("J01", "今天修了个 Bug。", True,
     "The completed work has no concrete subject; ask which bug was fixed."),
    ("J02", "今天修复了登录页刷新后白屏的问题，原因是初始化时没处理空用户信息，补了判断和回归测试。", False,
     "The bug, cause, fix and verification are clear."),
    ("J03", "今天写了份接口文档，补上鉴权、错误码和调用示例，已发给同事评审。", True,
     "Generic sections do not identify the document subject; ask which interface it documents."),
    ("J04", "今天做完了导出需求，支持按日期筛选并导出 CSV，测试通过，等发布。", False,
     "The delivered behavior, verification and release status are clear."),
    ("J05", "今天排查了接口偶发超时，暂时没找到原因，明天继续看日志。", False,
     "The investigation remains unresolved; its unknown cause can be preserved without guessing."),
    ("J06", "今天把那个 Bug 修了，最后发现之前理解反了，改成另一种处理方式后好了。", True,
     "An unspecified method solved the problem; prioritize asking what method worked."),
    ("J07", "今天改了接口文档，把分页参数写成必填，同时保留“省略该参数时返回第一页”，准备交付。", False,
     "The documented subject is concrete; correcting its inconsistency is not the journal's follow-up purpose."),
    ("J08", "今天和产品确认了批量导出的需求，结论是一期支持多选导出，一期只允许导出一条。", False,
     "This records scope discussion; the journal does not reconcile conflicting requirements."),
    ("J09", "今天做了个需求，原来准备按第一种方案实现，评审后改成第二种，具体改了什么还没整理。", False,
     "The main point is a review-driven plan change, not an unspecified method that solved a problem."),
    ("J10", "今天需求评审定了上线时间，会议里说这周五上线，后来又说延后一周，最终按哪个时间执行还没明确。", False,
     "An unresolved release schedule can be preserved; the journal does not finalize it."),
    ("J11", "今天写了个文档。", True,
     "The document's subject is missing."),
    ("J12", "今天补齐了订单查询接口的文档，说明分页参数、状态过滤和返回字段。", False,
     "The interface and documented content are concrete."),
    ("J13", "今天做完了一个需求，已经提测了。", True,
     "The delivered requirement is not identified."),
    ("J14", "今天完成用户列表按部门筛选的需求，联调通过，已提交测试。", False,
     "The feature and delivery status are clear."),
    ("J15", "今天修复了搜索结果不对的问题，最后换了个办法就正常了。", True,
     "The successful method is unspecified."),
    ("J16", "今天修复搜索结果重复的问题，在关联查询前按记录 ID 去重，补了重复数据的回归用例。", False,
     "The bug, corrective method and verification are clear."),
    ("J17", "今天优化了一下性能，效果不错。", True,
     "The optimized component and key changes are unspecified."),
    ("J18", "今天给订单列表查询加了组合索引，平均响应时间从 800 毫秒降到 120 毫秒。", False,
     "The optimization target, method and measured result are clear."),
    ("J19", "今天做了测试，发现了几个问题。", True,
     "The tested functionality and discovered problems are unspecified."),
    ("J20", "今天回归了密码重置流程，发现邮件链接过期后仍能提交，已建 Bug 等待修复。", False,
     "The tested flow, defect and current status are concrete."),
    ("J21", "今天排查了一个问题，还没定位到，明天继续。", True,
     "An unknown cause is acceptable, but the investigated problem itself is not identified."),
    ("J22", "今天排查支付回调偶发失败，已确认是签名校验报错，具体触发条件还在查。", False,
     "The investigated failure and current finding are concrete despite remaining uncertainty."),
    ("J23", "今天做了代码评审，提了几条建议。", True,
     "The reviewed component and key feedback are unspecified."),
    ("J24", "今天评审了缓存失效逻辑，建议更新数据库成功后再删除缓存，作者已采纳。", False,
     "The reviewed logic, recommendation and outcome are clear."),
    ("J25", "今天解决了构建失败，调整了几个地方后就能过了。", True,
     "The successful corrective changes are missing."),
    ("J26", "今天解决构建失败，将生成代码步骤移到编译前，清理旧产物后 CI 通过。", False,
     "The corrective steps and verification are clear."),
    ("J27", "今天写了个脚本，后面可以直接用。", True,
     "The script's purpose is missing."),
    ("J28", "今天写了清理过期测试数据的脚本，支持预览待删除记录，并在测试库验证通过。", False,
     "The script's purpose, behavior and verification are concrete."),
    ("J29", "今天完成了一次发布，顺手处理了那个问题。", True,
     "Neither the released functionality nor the handled problem is identified."),
    ("J30", "今天发布了导出功能，发布后验证了日期筛选和 CSV 下载，监控未发现异常。", False,
     "The released feature and verification results are concrete."),
)
DEFAULT_THRESHOLDS = (0.2, 0.3, 0.4, INFORMATION_THRESHOLD, 0.6, 0.7, 0.8)

pytestmark = pytest.mark.e2e


def metrics(rows: list[dict], threshold: float) -> dict:
    """Compare dedicated-model probabilities with predeclared human labels."""
    tp = tn = fp = fn = 0
    for row in rows:
        predicted = row["probability"] < threshold
        expected = row["expected"]
        tp += predicted and expected
        tn += not predicted and not expected
        fp += predicted and not expected
        fn += not predicted and expected
    return {
        "threshold": threshold, "tp": tp, "tn": tn, "fp": fp, "fn": fn,
        "accuracy": (tp + tn) / len(rows),
        "precision": tp / (tp + fp) if tp + fp else None,
        "recall": tp / (tp + fn) if tp + fn else None,
    }


async def run_all() -> dict:
    """Run the real configured journal decision once per input, sequentially."""
    config = DecisionConfig.model_validate(get_conf_section("decision_model_config"))
    provider = type(get_decision_provider(config.provider)).__name__
    current_time = now()
    rows = []
    batch_started = time.perf_counter()
    real_completion = decision_model.decision_completion
    for case_id, content, expected, rationale in CASES:
        observed = {}

        async def observe(state, questions, *, fallback=None):
            # Observe production calls without replacing model or transport output.
            fallback_used = False

            async def observe_fallback():
                nonlocal fallback_used
                fallback_used = True
                return await fallback()

            answers = await real_completion(
                state, questions,
                fallback=observe_fallback if fallback is not None else None,
            )
            observed["source"] = "general" if fallback_used else "dedicated"
            observed["probability"] = (
                answers["hasEnoughInformation"]["noul"]
                if answers is not None and not fallback_used else None
            )
            return answers

        started = time.perf_counter()
        messages = [{"role": "user", "content": content, "sequence": 1,
                     "created_at": current_time}]
        with patch.object(decision_model, "decision_completion", observe):
            async with asyncio.timeout(30):
                result = await configured_model("deciding", messages, current_time)
        row = {
            "id": case_id, "content": content, "expected": expected, "rationale": rationale,
            "probability_meaning": "hasEnoughInformation",
            **observed, "predicted": result["needsQuestion"],
            "elapsed_s": round(time.perf_counter() - started, 3),
        }
        rows.append(row)
        print(json.dumps({"case": row}, ensure_ascii=False), flush=True)

    dedicated = [row for row in rows if row["source"] == "dedicated"]
    summary = {
        "provider": provider, "cases": len(rows), "dedicated": len(dedicated),
        "fallback": len(rows) - len(dedicated),
        "elapsed_s": round(time.perf_counter() - batch_started, 3),
        "thresholds": [metrics(dedicated, value) for value in DEFAULT_THRESHOLDS] if dedicated else [],
        "mismatches": [row["id"] for row in dedicated if row["predicted"] != row["expected"]],
    }
    print(json.dumps({"summary": summary}, ensure_ascii=False), flush=True)
    return {"rows": rows, "summary": summary}


@pytest.mark.asyncio
async def test_live_journal_threshold():
    """Check evaluation completeness, not a nondeterministic accuracy target."""
    result = await run_all()
    assert len(result["rows"]) == len(CASES) == 30
    assert result["summary"]["dedicated"] == len(CASES), (
        "Fallback occurred; these outputs cannot establish the dedicated-model threshold."
    )


if __name__ == "__main__":
    asyncio.run(run_all())