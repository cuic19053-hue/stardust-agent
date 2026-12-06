"""Structured facts derived from the same scoped clauses shown to the user."""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

from .policy_search import policy_text
from .project_claims import _chinese_integer

_WHEN = r"(?:什么时候|啥时候|何时|哪天|几月几[日号]|几号|几点)"
_SUBMISSION = (
    r"(?:申报|报名|申请|上报|报送|提交|递交|上传|交表|报上去|报给|交材料|交齐|交到|交给|审核"
    r"|(?:接收|收取|收齐|收|受理)[^，,。；;！？?]{0,12}(?:申请|材料|资料|附件|文件))"
)
DEADLINE_QUERY = re.compile(
    rf"(?:截止|截至)(?:(?:时间|日期|日(?!期))(?!之?[前后])|(?:到|至|是)?{_WHEN})|{_WHEN}(?:截止|截至)"
    rf"|(?:最晚|最迟)(?:是|到|在)?{_WHEN}"
    rf"|{_SUBMISSION}.{{0,16}}(?:截止到|截至|到){_WHEN}"
    rf"|(?:最迟|最晚).{{0,6}}{_SUBMISSION}.{{0,8}}{_WHEN}"
    rf"|{_SUBMISSION}.{{0,16}}{_WHEN}(?:之?前|结束|关闭|停止|关网)"
    rf"|{_WHEN}(?:之?前)?.{{0,12}}{_SUBMISSION}"
    rf"|{_WHEN}.{{0,10}}(?:系统.{0,4})?(?:关门|关网|关闭|不让填|不能填|停止受理|停止填报)"
    rf"|(?:系统|申报|入口|平台).{{0,10}}{_WHEN}.{{0,6}}(?:关|停|锁|不能|不让)"
    rf"|(?:答辩|报销|报账|决赛|初赛|复赛|中期检查|申报).{{0,6}}(?:时间|日期)?(?:是|在)?{_WHEN}"
    r"|(?:申报|报名|申请|提交|报送|审核|报销|答辩|结题)截止[？?。]?$"
)

# Most specific event wins over generic words such as “申请结题” or “报销申请”.
_EVENTS = {
    "报销": r"报销|报账|报帐|核销|经费结算",
    "延期": r"延期|延长申请",
    "答辩": r"答辩",
    "初赛": r"初赛",
    "复赛": r"复赛",
    "决赛": r"决赛",
    "中期检查": r"中期",
    "结题": r"结题|验收|结项",
    "公示": r"公示",
    "缴费": r"缴费|缴款|交费|付款",
    "复核": r"复核|申诉|异议",
    "推荐": r"推荐表|推报名单",
    "报名确认": r"确认报名|报名确认",
    "补交": r"补交|补报|补正",
}
_DAY = r"(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|(?:\d{4}年)?\d{1,2}月\d{1,2}[日号])"
_CLOCK = r"(?:\d{1,2}(?:时|点|[:：]\d{2})(?:\d{1,2}分)?)"
_DUE = re.compile(
    rf"(?:截止(?:时间|日期)?|(?:申报|申请|报名|提交|报送|上报)截至|(?:提交|报送|上报)节点"
    rf"|(?:系统开放|系统申报|报送)时间)(?:为|是|到|至)?[:：]?(?:{_DAY}(?:至|—))?"
    rf"(?P<after>{_DAY})(?P<clock>{_CLOCK}(?:[—至-]{_CLOCK})?)?"
    rf"|(?P<before>{_DAY})(?P<time>{_CLOCK})?(?:截止|前[^，,。；;\n]{{0,16}}(?:提交|报送|上报|交由|申报|报名|递交))"
)
_COUNT = r"(?:\d{1,3}|[一二三四五六七八九十两]{1,3})"
_LIMIT = re.compile(rf"(?:不得超过|不超过|上限为?|最多|至多)({_COUNT})(?:个)?[人名位]")
_PAPER = re.compile("纸质|纸版|纸本|线下")


def _event(text: str) -> str:
    return next((name for name, pattern in _EVENTS.items() if re.search(pattern, text)), "")


def _number(text: str) -> int | None:
    return int(text) if text.isdecimal() else _chinese_integer(text)


def team_limit_feedback(query: str, items: list[dict]) -> str:
    """Compare only a single explicit team total to an unambiguous cap."""
    text = policy_text(query)
    if re.search("导师|教师|老师|再加|加入|不含|另有|再拉|不算|除去|分别", text):
        return ""
    counts = re.findall(rf"(?<![第\d])({_COUNT})(?:个?人|名(?:学生|同学|队员)|位同学)", text)
    if len(counts) != 1 or not re.search("我们|组队|团队|队伍|一队|报名|申报|连我", text):
        return ""
    limits = {item["policy_facts"]["max_team_members"] for item in items
              if (item.get("policy_facts") or {}).get("max_team_members")}
    count = _number(counts[0])
    if len(limits) != 1 or not count:
        return ""
    limit = limits.pop()
    comparison = "超过" if count > limit else "未超过"
    return f"按全队共 {count} 人计算，{comparison}该条款规定的 {limit} 人上限。"


def _role(text: str) -> str:
    # “交给学院最晚…” names the recipient, while “学院最晚上报…” names the sender.
    if re.search(r"学校(?:给|要求|规定)(?:各)?学院.{0,12}(?:上报|报送|汇总)", text):
        return "college"
    if re.search(r"(?:给|到|至|向)(?:所在|本|二级)?(?:学院|院系)", text):
        return "advisor" if re.search(r"导师|指导教师|指导老师", text) else "student"
    if re.search(r"(?:学院|院系|各院)(?:统一|需|须|应)?(?:于|汇总|上报|报送|交给|推荐|材料|最晚|最迟|几号|何时|哪天|截止)", text):
        return "college"
    if re.search(r"导师|指导教师|指导老师", text):
        return "both" if "学生" in text else "advisor"
    if re.search(r"学生|个人|同学|我们|我该|我最", text):
        return "student"
    return ""


@dataclass(frozen=True)
class Deadline:
    stage: str
    role: str
    date: str
    time: str
    paper: bool


@dataclass(frozen=True)
class PolicyFacts:
    deadlines: tuple[Deadline, ...]
    max_team_members: int | None
    max_advisors: int | None

    def fields(self) -> dict:
        fields = {}
        if self.deadlines:
            fields["deadlines"] = [vars(item).copy() for item in self.deadlines]
        if self.max_team_members is not None:
            fields["max_team_members"] = self.max_team_members
        if self.max_advisors is not None:
            fields["max_advisors"] = self.max_advisors
        return fields


def extract_facts(content: str, source_ref: str = "") -> PolicyFacts:
    """Bind each date to its own clause. Ignore unsupported and undated claims."""
    dates = []
    team = advisors = None
    for part in re.split(r"[。；;\n]", content):
        part = re.sub(r"\s+", "", part)
        for limit in _LIMIT.finditer(part):
            subject = part[:limit.start()]
            if re.search(r"(?:指导教师|导师|指导老师)[^，]{0,10}(?:，人数)?$", subject):
                advisors = _number(limit[1])
            elif re.search(r"(?:队伍|团队|队员|成员|组员|每队|每组)[^，]{0,10}$", subject):
                team = _number(limit[1])
        for match in _DUE.finditer(part):
            # A heading can supply a missing stage, but a separate event
            # elsewhere in the paragraph must not qualify this date.
            segment = part[:match.end()].rsplit("，", 1)[-1]
            stage = _event(segment)
            if not stage and not re.search("申报|报名|申请", segment):
                stage = _event(source_ref)
            role = _role(segment)
            if not role and "系统" in segment and "指导教师填报" in part:
                role = _role(part)
            dates.append(Deadline(stage or "申报", role, match["after"] or match["before"],
                                  match["clock"] or match["time"] or "", bool(_PAPER.search(segment))))
    return PolicyFacts(tuple(dates), team, advisors)


# Cache only public, reviewed clauses. User uploads never enter this cache.
public_facts = lru_cache(maxsize=2048)(extract_facts)


@dataclass(frozen=True)
class DeadlineRequest:
    stage: str
    role: str
    paper: bool
    include_application: bool = False

    def accepts(self, facts: PolicyFacts) -> bool:
        for date in facts.deadlines:
            if self.stage and date.stage != self.stage and not (self.include_application and date.stage == "申报"):
                continue
            if self.paper and not date.paper:
                continue
            if self.role and (date.role or self.role in {"college", "advisor"}) and self.role != date.role:
                if date.role != "both" or self.role not in {"student", "advisor"}:
                    continue
            return True
        return False


def deadline_request(text: str) -> DeadlineRequest | None:
    if not DEADLINE_QUERY.search(text):
        return None
    stage = _event(text)
    if not stage and re.search(r"申报|报名|申请|立项|网报", text):
        stage = "申报"
    paired = bool(re.search(r"(?:申报|报名|立项)(?:和|与|、|及|跟|还有)(?:结题|验收|答辩)", text))
    return DeadlineRequest(stage, _role(text), bool(_PAPER.search(text)), paired)


def requested_categories(text: str) -> set[str]:
    """Preserve explicit program tracks such as 研究型 and 实践型 across ranking."""
    return set(re.findall(r"[\u4e00-\u9fff]{2}(?<![类模])型(?!号)", text))


def deadline_followup(query: str, history: list[dict]) -> str:
    """Carry only the requested field across an immediate, evidence-only turn."""
    follow = re.fullmatch(
        r"那?(导师|指导老师|老师|学生|学院|申报|报名|结题|答辩|报销|报账|中期检查|初赛|决赛)(?:的)?呢[？?]?",
        query.strip(),
    )
    if not follow or len(history) < 2:
        return query
    previous, reply = history[-2:]
    if previous.get("role") != "user" or reply.get("role") != "assistant":
        return query
    if not reply["content"].startswith("以下是已检索到的资料摘要"):
        return query
    prior = deadline_followup(previous["content"], history[:-2]) if len(history) > 2 else previous["content"]
    request = deadline_request(policy_text(prior))
    if not request:
        return query
    subject = follow[1].replace("老师", "教师")
    if subject == "教师":
        subject = "导师"
    stage = request.stage if subject in {"导师", "指导教师", "学生", "学院"} else ""
    return f"{subject}{stage}截止时间是什么时候？"
