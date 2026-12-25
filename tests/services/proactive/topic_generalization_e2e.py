"""Opt-in live topic evaluation on five synthetic datasets outside software work."""

import asyncio
import json
from dataclasses import dataclass

import pytest

from tests.services.proactive.topic_separation_e2e import replay_sources, validate_topic_content


@dataclass(frozen=True)
class TopicCase:
    case_id: str
    notes: tuple[str, ...]
    expected_groups: tuple[tuple[int, ...], ...]
    expected_unowned: tuple[int, ...]


# Labels are declared before the run and never included in production task input.
CASES = (
    TopicCase(
        "reading",
        (
            "读完一本关于学习方法的书，发现以前逐页做摘抄容易保留句子却抓不住论证。我想持续尝试读完一节后合上书，用自己的话写出主张和依据，再对照原文检查。",
            "最近在练习城市徒步的路线判断。地图上的直线距离会低估实际绕行，我想把道路连通性和能否安全过街一起考虑，形成适合周末步行的选路方法。",
            "这次读下一节时，先合书写主张和依据，再看原文。我能发现自己漏掉了一个前提，逐页摘抄时没有意识到。接下来仍用这个办法检验是否真的理解，而不是只增加笔记数量。",
            "今天在文具店补了两支黑色中性笔和一本普通便签，回家后放进书桌抽屉，旧笔已经用完。没有比较品牌或改变使用方式，记下这次购买的物品和放置位置。",
        ),
        ((1, 3), (2,)),
        (4,),
    ),
    TopicCase(
        "health",
        (
            "今天去超市补了牙线和洗衣液，回家后分别放进浴室和洗衣柜。原来的用品已经用完，这次仍买常用规格，购买和收纳都已结束，没有遇到需要处理的问题。",
            "最近连续几个晚上入睡较慢。我想先记录下午喝咖啡的时间、睡前刷手机的时长和上床时间，再观察哪些习惯可能与睡眠有关，目前没有足够信息判断原因。",
            "我开始学习修复家里的旧木桌，当前关心的是在保留旧漆质感的同时处理松动连接。打算先分辨结构问题和表面问题，避免为了恢复外观就把原来的使用痕迹全部磨掉。",
            "这周把咖啡移到上午，也缩短了睡前刷手机的时间，几晚入睡感觉顺一些。但两个习惯一起改了，还不能区分各自影响，准备先保持记录，不把变化当成因果结论。",
        ),
        ((2, 4), (3,)),
        (1,),
    ),
    TopicCase(
        "family",
        (
            "孩子说作业太多时，我常立刻给出安排，结果他更不愿意说。我想理解他此时需要倾听还是具体帮助，先让他讲完，再确认他是否愿意一起想办法。",
            "今天孩子抱怨作业时，我先听完并确认他的感受，没有马上排时间表。他后来主动提出一起分清哪些任务最着急。这次交流提示我，先听和随后提供帮助可以分开，但还需要继续观察。",
            "今天把厨房里已经空掉的调料瓶一起清理了，玻璃瓶放进回收袋，台面也擦干净。没有更换调料或调整做饭方式，只记录这次已经完成的日常清洁。",
            "我在整理家里的旧照片，发现仅按年份归档不容易找回一次具体旅行。我想同时保留人物、地点和照片来源，让以后回看时能还原背景，而不是只得到一串日期。",
        ),
        ((1, 2), (4,)),
        (3,),
    ),
    TopicCase(
        "creative",
        (
            "我想把晨跑路线选得更稳定。附近两个公园一个距离短但路口多，另一个远些却有连续步道和树荫，准备结合实际通行和体感选择，而不只比较地图上的公里数。",
            "写短篇小说时，发现情节主要靠偶然事件推动，主人公自己的选择很少。我想围绕他必须作出的取舍重写关键场景，让后续变化来自选择的后果，而不是继续增加意外。",
            "今天把桌上散落的打印纸按大小收好，将空白纸放回纸盒，废纸送去回收。没有修改文稿、改变写作方法或发现新的问题，这次整理已经结束。",
            "重写后让主人公主动隐瞒一件事，下一场冲突因此出现，故事比原稿更连贯。但最后一幕仍靠巧合收尾，接下来检查结尾能否回应他前面的选择，不急着增加更多情节。",
        ),
        ((2, 4), (1,)),
        (3,),
    ),
    TopicCase(
        "community_work",
        (
            "社区活动的志愿者报名不少，但准备阶段几个人都在做同一件事，现场又有岗位没人接。我想把岗位职责和交接时点先说清楚，让报名数量真正转成可用的协作。",
            "今天把前两周积攒的快递纸箱一起送到楼下回收点，顺手把玄关腾空了。纸箱已全部处理完，未发现物品遗漏，也没有调整收纳方式，记下这次日常清理。",
            "这次按岗位分配志愿者后，准备阶段的重复劳动少了，现场仍有一次换班没人确认。我准备把交接确认也纳入岗位安排，继续观察是否能减少空岗，不能只看报名人数增加了多少。",
            "我开始建立家庭应急储备，收入有时不固定，想按必要生活支出估算缓冲资金，并把这笔钱和旅行预算分开。先弄清楚需要覆盖什么，再决定每月可以持续留下多少。",
        ),
        ((1, 3), (4,)),
        (2,),
    ),
)
pytestmark = pytest.mark.e2e


async def evaluate_case(case: TopicCase) -> dict:
    sources = [{"id": index, "content": text, "tags": []}
               for index, text in enumerate(case.notes, start=1)]
    result = await replay_sources(sources, batch=True)
    actual_groups = tuple(sorted(
        tuple(sorted(result["source_ids_by_replay"][entry_id] for entry_id in topic["sourceIds"]))
        for topic in result["topics"]
    ))
    summary = {
        "case_id": case.case_id,
        "expected_groups": case.expected_groups,
        "actual_groups": actual_groups,
        "expected_unowned": case.expected_unowned,
        "actual_unowned": result["unowned_source_entry_ids"],
        "topic_count": len(result["topics"]),
        "elapsed_seconds": result["elapsed_seconds"],
        "data_root": result["data_root"],
    }
    print(json.dumps({"case_summary": summary}, ensure_ascii=False), flush=True)
    validate_topic_content(result)
    assert actual_groups == tuple(sorted(case.expected_groups)), summary
    assert set(result["unowned_source_entry_ids"]) == set(case.expected_unowned), summary
    return summary


async def run_all() -> list[dict]:
    """Run every held-out dataset without stopping at the first failed assertion."""
    results, failures = [], []
    for case in CASES:
        try:
            results.append(await evaluate_case(case))
        except Exception as exc:
            failure = {"case_id": case.case_id, "error_type": type(exc).__name__, "error": str(exc)}
            failures.append(failure)
            print(json.dumps({"case_failure": failure}, ensure_ascii=False), flush=True)
    print(json.dumps({"batch_summary": {"completed": len(results), "failures": failures}},
                     ensure_ascii=False), flush=True)
    assert not failures, failures
    return results


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES, ids=lambda case: case.case_id)
async def test_live_topic_generalization(case):
    await evaluate_case(case)


if __name__ == "__main__":
    asyncio.run(run_all())