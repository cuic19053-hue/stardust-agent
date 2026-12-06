"""School-disjoint development probes plus a separate final paraphrase set.

Run with python -m server.evals.policy_holdout. Both sets are curated, not user traffic.
"""
from __future__ import annotations

import json
import os
from unittest.mock import patch

from server.proposal.knowledge import PublicKnowledgeRetriever, is_policy_question

# A string anchors the answer in an official clause. None means no supporting
# evidence in the scoped corpus. False denotes an ordinary chat or editing turn.
CASES = [
    ("河南工业大学", 2024, "innovation-research", {}, [
        ("学院推荐项目要谁来填报，申报时间是什么时候？", "指导教师填报"),
        ("大创系统哪天停止受理？", "24:00"),
        ("手里有立项还没结题，能不能申请这次大创？", "未结题者"),
        ("这轮申报对象包括在校本科生个人吗？", "在校本科生个人"),
        ("大创报销的最后期限是哪天？", None),
        ("答辩材料提交截止日期？", None),
        ("创新训练最多允许几名队员？", None),
        ("帮我把系统填报步骤写得清楚点。", False),
        ("指导老师已经帮我们填完了。", False),
    ]),
    ("温州大学", 2027, "college-research", {"college": "生命与环境科学学院", "education_level": "本科"}, [
        ("普惠型课题申报书报送截止日期是几号？", "11月15日"),
        ("发展型资助专项申报最迟几号交？", "11月20日"),
        ("发展型课题每项资助多少钱？", "1000元"),
        ("学生人数和指导教师人数的比例要求各是多少？", "6%及以上"),
        ("普惠型的答辩截止时间呢？", None),
        ("发展型课题报账最晚是哪一天？", None),
        ("请帮我改写学生科研项目的研究意义。", False),
        ("我想做普惠型课题，帮我拟个大纲。", False),
    ]),
    ("西安交通大学", 2027, "graduate-recommendation", {"education_level": "本科"}, [
        ("推免总成绩里智育成绩的比例是多少？", "90%"),
        ("推免资格要求必须报考本校吗？", "不得将报考本校"),
        ("推免申请对象有什么要求？", "应届毕业生"),
        ("这届推免网报几号截止？", None),
        ("推免答辩最迟啥时候？", None),
        ("帮我润色推免个人陈述。", False),
    ]),
    ("西安交通大学", 2027, "csc-scholarship", {"education_level": "硕士"}, [
        ("申请奖学金资格需要提前交邀请信吗？", "无需提前"),
        ("公派申请一次能填几所合作高校？", "一所"),
        ("公派项目资助对象有哪些，能去哪些国家？", "新西兰"),
        ("申请外方学校的截止日是哪天？", None),
        ("学校的资助金额是多少元？", None),
        ("我在整理外方邀请信。", False),
    ]),
    ("大连理工大学", 2025, "enterprise-scholarship", {"college": "生物工程学院", "education_level": "硕士"}, [
        ("皓阳生物专项奖学金要求硕士几年级？", "硕士二年级"),
        ("金赛药业奖学金奖励对象有哪些？", "优秀博士生"),
        ("皓阳生物奖学金能拿多少钱？", None),
        ("院里企业奖学金的申报截止时间？", None),
        ("我已经完成了自主报名和汇报评审。", False),
    ]),
]


ACCEPTANCE = [
    ("东南大学", 2026, "innovation-research", {}, [
        ("大创学生端的网申系统啥时候锁？", "2026-04-20"),
        ("指导老师审核的 DDL 到哪天呀？", "2026-04-20"),
        ("连我总共六个人一起报名会超员吗？", "不得超过5人"),
        ("大创结项材料最迟在几月几日提交？", None),
        ("我们这批经费最晚几号能报账？", None),
        ("我和其他五个同学已经约好周三碰头。", False),
    ]),
    ("无锡学院", 2026, "social-survey", {}, [
        ("院里汇总的立项材料，报到学校的截止日是哪一天？", "6月12日"),
        ("我们团队最迟哪天把结题材料交给归口单位？", "9月11日"),
        ("出去做调研，团队至少要实践多少天？", "7天"),
        ("三下乡的项目决赛材料哪天截止？", None),
        ("帮我把结题报告的调研方法写得具体一些。", False),
    ]),
    ("无锡学院", 2026, "grant-application", {"education_level": "本科"}, [
        ("学校给学院的材料上报截止时间是几号几点？", "10月28日16时"),
        ("我个人交申请给学院最迟是哪天？", None),
        ("请把我整理好的家庭开支明细排成表格。", False),
    ]),
    ("河南大学", 2026, "national-project-eval", {"education_level": "本科"}, [
        ("系统里的项目申报最迟几月几号几点完成？", "5月22日24时"),
        ("项目验收材料的最后期限是啥时候？", None),
    ]),
    ("河南工业大学", 2024, "innovation-research", {}, [
        ("请问项目网上申报平台几号关？", "24:00"),
        ("有立项项目没做完的本科生还符合申报条件吗？", "未结题者"),
        ("学校要求的答辩截止日能查到吗？", None),
        ("我已通知老师负责填报。", False),
    ]),
    ("温州大学", 2027, "college-research", {"college": "生命与环境科学学院", "education_level": "本科"}, [
        ("发展型专项的材料报送 ddl 在哪一天？", "11月20日"),
        ("普惠型申报表递交的截止时间定在几号？", "11月15日"),
        ("普惠型课题中期检查最晚是什么时候？", None),
        ("我把两个课题的侧重点整理了一遍。", False),
    ]),
    ("西安交通大学", 2027, "csc-scholarship", {"education_level": "博士"}, [
        ("申请公派项目的奖学金资格时是否要有外方邀请信？", "无需提前"),
        ("申报公派奖学金可以同时选多少所合作高校？", "一所"),
        ("公派奖学金报名的 Deadline 呢？", None),
        ("我收到邀请信了，帮我润色感谢信。", False),
    ]),
    ("大连理工大学", 2025, "enterprise-scholarship", {"college": "生物工程学院", "education_level": "硕士"}, [
        ("皓阳生物专项奖学金面向哪个年级的硕士生？", "硕士二年级"),
        ("企业奖学金公示截止日期是几号？", None),
    ]),
]


FRESH = [
    ("东南大学", 2026, "innovation-research", {"education_level": "本科"}, [
        ("申报平台哪天就关闭啦？", "2026-04-20"),
        ("那个大创，最多能有多少名同学在一个团队里？", "不得超过5人"),
        ("申报经费能拿多少钱？", None),
        ("我想确认下发票报销的截止时间。", None),
        ("请帮我把摘要改成三百字。", False),
    ]),
    ("无锡学院", 2026, "volunteer-teaching", {"education_level": "本科"}, [
        ("支教的立项汇总表上报最晚几号来着？", "6月12日"),
        ("支教结项的DDL是啥时候呀？", "9月11日"),
        ("我们想多找一位老师，最多几位指导教师？", "不超过3人"),
        ("校内初赛的材料提交截止日期是几号？", None),
        ("帮我润色支教团队介绍。", False),
    ]),
    ("无锡学院", 2026, "grant-application", {"education_level": "本科"}, [
        ("学院汇总上报的截止日期是哪天？", "10月28日"),
        ("我是学生，交给本学院的申请最迟是哪一天？", None),
        ("申请书的家庭情况要怎么写？", False),
    ]),
    ("河南工业大学", 2024, "innovation-research", {"education_level": "本科"}, [
        ("大创网上申报这次开放的时间是几月几日？", "24:00"),
        ("这届创新训练的报账最晚几号办理？", None),
        ("指导老师还在看我的进度表。", False),
    ]),
    ("温州大学", 2027, "college-research", {"education_level": "本科", "college": "生命与环境科学学院"}, [
        ("普惠型的材料最迟哪一天报送？", "11月15日"),
        ("发展型专项课题有多少元扶持经费？", "1000元"),
        ("请问发展型项目复赛材料啥时候截止？", None),
        ("帮我修改研究计划的标题。", False),
    ]),
]


def evaluate(groups):
    retriever = PublicKnowledgeRetriever(None)
    metrics = {k: [0, 0] for k in ("intent_recall", "intent_precision", "top1", "top5", "abstain", "chat")}
    failures = []

    def count(name, passed):
        metrics[name][1] += 1
        metrics[name][0] += int(passed)
        if not passed:
            failures.append([name, query])

    with patch.dict(os.environ, RAG_LOCAL_VECTOR_INDEX="", RAG_LOCAL_RERANK_MODEL="",
                    RAG_PUBLIC_DB_ENABLED="", RAG_LOCAL_QUERY_MODEL=""):
        for school, year, skill, filters, cases in groups:
            for query, anchor in cases:
                routed = is_policy_question(query)
                if routed:
                    count("intent_precision", anchor is not False)
                if anchor is False:
                    count("chat", not routed)
                    continue
                count("intent_recall", routed)
                result = retriever.search(skill, query, school, year, filters=filters, top_k=5)
                if anchor is None:
                    count("abstain", routed and result["retrieval_mode"] == "local_keyword" and not result["results"])
                    continue
                hits = [r["kind"] == "official" and anchor in r["content"] for r in result["results"]]
                count("top1", routed and any(hits[:1]))
                count("top5", routed and any(hits))
    return {"matched_total": metrics, "failures": failures}


if __name__ == "__main__":
    report = {
        "development": evaluate(CASES),
        "acceptance": evaluate(ACCEPTANCE),
        "fresh": evaluate(FRESH),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(any(group["failures"] for group in report.values()))
