"""Map student questions to search vocabulary and evidence in official clauses."""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Topic:
    question: str
    vocabulary: str
    evidence: str
    context: str = ""


_COUNT = r"(?:\d+|[一二三四五六七八九十百两]+)"
_HEADCOUNT = r"(?:几|多少)(?:个?人|名|位|个(?:学生|成员|同学|队员))"
_PERCENT = re.compile(r"\d+(?:\.\d+)?[%％]")
_QUESTION = re.compile(
    r"[?？]|吗|多少|几|哪|如何|什么|怎么|何时|多久|多长|能否|可否|是否|能不能|行不行|可不可以|"
    r"上限|下限|限制|要求|标准|门槛|最多|最少|至少|有没有|必须|可以不|会不会|够不够"
)


def policy_text(query: str) -> str:
    """Normalize alternative names only for intent and supplemental terms."""
    text = re.sub(r"\s+", "", query)
    text = re.sub(r"国励(?:奖学金|奖)?", "国家励志奖学金", text)
    for phrase, replacement in (
        ("网申", "申报"), ("填报", "申报"), ("哪一天", "哪天"), ("哪个日期", "哪天"),
        ("申请审批表", "申请表"), ("体育测试", "体测"), ("体质测试", "体测"), ("综测", "综合测评"),
        ("结项", "结题"), ("项目结束", "结题"), ("项目收尾", "结题"),
        ("几回", "几次"), ("多少回", "多少次"), ("指导老师", "指导教师"),
        ("国奖", "国家奖学金"), ("中期考核", "中期检查"), ("中期验收", "中期检查"),
        ("佐证", "证明材料"), ("网上报名", "报名"),
    ):
        text = text.replace(phrase, replacement)
    return text


_TOPICS = (
    Topic(
        rf"{_HEADCOUNT}|人数|人头|(?:队员|团队|组员|队伍).{{0,4}}(?:上限|限额)|名额"
        rf"|{_COUNT}[个名位]?(?:人|同学|学生|成员|本科生|研究生)|能否组队|超员",
        "团队 成员 组员 人数 上限 不超过 至少",
        rf"{_COUNT}(?:个)?(?:人|名(?:学生|队员|成员))|人数限制|不限人数|人数不限",
        r"组队|团队|队伍|队员|组员|小组|一队|每队|一个组|报名|参赛|申报|最多|最少|人数|组团|大创|创新训练|项目",
    ),
    Topic(
        rf"{_HEADCOUNT}|人数|上限|名额|几位|几个|{_COUNT}[名位个]",
        "导师 指导教师 人数",
        rf"(?:导师|指导教师|指导老师).{{0,12}}{_COUNT}[人名位]|{_COUNT}[人名位](?:导师|指导教师|指导老师)",
        r"导师|指导教师|老师.{0,5}指导",
    ),
    Topic(
        r"多少钱|多少元|(?:拿|领|发|补贴|奖励|资助|补助|金额|奖金).{0,4}多少(?!个?人|名|位|天|学分|次)"
        r"|(?:奖励|资助|补助|补贴|奖学金|助学金)的?(?:金额|标准|档次|分档)"
        r"|(?:学校|校级|项目|立项|有|给|提供).{0,12}(?:拨款|经费支持|经费资助|资助吗|经费吗|给钱)"
        r"|金额.{0,6}(?:档|划分)|每(?:人|年|学期).{0,8}(?:多少钱|多少|几元)"
        rf"|{_COUNT}万?(?:块|元).{{0,16}}(?:标准|对吗|是吗)",
        "金额 标准 每年 每人 学期 奖励 资助 经费",
        rf"(?:\d[\d,.]*|{_COUNT})万?元|不(?:予|提供)?资助|无经费|不发放|资助标准另行",
    ),
    Topic(
        r"(?:综合测评|排名).{0,12}(?:前|排|要求|多少|门槛|百分之|条件|资格|成绩)"
        r"|体测|破格|排名例外"
        r"|(?:成绩|专业).{0,8}(?:前(?:几|多少|\d|百分之)|排名|排在|排到|百分之)"
        r"|前\d+(?:\.\d+)?[%％].{0,12}(?:申请|申报|证明|参评|材料)",
        "综合测评 成绩 排名 专业 体测 证明材料",
        r"前\d+(?:\.\d+)?[%％]|排名|综合测评|综测|体测|破格",
    ),
    Topic(
        rf"几天|多少天|多长时间|时长|天数|{_COUNT}天",
        "实践 天数 不少于 至少",
        rf"{_COUNT}(?:个工作)?天",
        r"实践|活动|三下乡|调研|支教|下乡",
    ),
    Topic(
        r"多久|多长|几个月|几年|周期|期限|研究期|毕业|(?:何时|什么时候).{0,5}结题",
        "研究周期 项目周期 结题 期限",
        rf"周期|期限|毕业前|结题时间|{_COUNT}个月",
        r"项目|课题|研究|大创|立项|结题|创新训练",
    ),
    Topic(
        r"交什么|交啥|哪些|什么材料|材料清单|要交|需交|交哪些|成果材料",
        "结题 结项 验收 提交 附件",
        r"(?:结题|结项|验收).{0,30}(?:书|报告|材料|提交|附件)|(?:提交|报送).{0,16}(?:结题|结项|验收)",
        r"结题|验收",
    ),
    Topic(
        r"同时(?:拿|领|获得|申请|享受)|兼得|兼报|一起(?:拿|领|报)|再(?:领|拿|获得|申请)|叠加"
        r"|(?:领|拿|获).{0,16}(?:还|也).{0,5}(?:拿|领|报|申请|获)",
        "同一学年 同时获得 兼得 兼报",
        r"同时(?:获得|参评|享受)|兼得|兼报",
        r"奖学金|助学金|励志奖",
    ),
    Topic(
        r"预算.{0,10}(?:哪些|什么|几项|科目)",
        "经费预算 科目 用途 开支",
        r"预算.{0,16}(?:科目|用途|开支|明细)",
    ),
    Topic(
        r"自己|自行|自制|改动|修改|统一|另做|另制|改.{0,5}(?:栏|格式|内容)",
        "申请表 申报表 表格 统一 自制",
        r"自制表格|统一.{0,10}表|(?:申请表|申报表|表格).{0,8}(?:修改|变更|改动|格式)",
        r"申请表|申报表|审批表",
    ),
    Topic(
        r"几次|多少次|次数|再转|再申请|第二次",
        "转专业 次数 只能 一次 再转",
        rf"{_COUNT}次|不得再转|不能再转",
        r"转专业|转.{1,6}专业",
    ),
    Topic(
        r"学分",
        "学分 修读 课程",
        r"学分",
        r"几|多少|上限|下限|修|选课|最多|至少|超过|最低|要求",
    ),
    Topic(
        r"中期检查|申报资格|申请资格|申报条件",
        "资格 申报条件 中期检查",
        r"中期检查|申报资格|申请资格|申请人|申报对象",
        r"(?i:SRTP)|国省创|创新训练|大创|校级项目",
    ),
    Topic(
        r"几|多少|哪些|栏目|部分",
        "立项依据 栏目",
        r"立项依据",
        r"立项依据",
    ),
)

# Questions about a form, a limit or an obligation can require official
# evidence even when the original vocabulary already retrieves it well.
_REQUIREMENT = re.compile(
    r"(?:申报书|申请书).{0,6}几(?:个部分|项|栏)"
    r"|(?:申请|申报|报名|转专业).{0,8}(?:几次|多少次)"
    r"|(?:要|需要|必须|是否|规定).{0,12}保险"
)


def question_topics(text: str) -> tuple[Topic, ...]:
    # Don't interpret a student reporting their own score or team as a lookup.
    if not _QUESTION.search(text):
        return ()
    return tuple(topic for topic in _TOPICS
                 if (not topic.context or re.search(topic.context, text)) and re.search(topic.question, text))


def asks_requirement(text: str) -> bool:
    return bool(_REQUIREMENT.search(text))


def percentages(text: str) -> set[str]:
    return set(_PERCENT.findall(text.replace("％", "%")))


def asks_for_exception(text: str) -> bool:
    return bool(re.search(
        r"(?:没(?:有)?|未)(?:排)?(?:进|到|达)|不[在是]前|例外|破格|特殊情况|特别突出|突出表现|额外.{0,8}证明",
        text,
    ))
