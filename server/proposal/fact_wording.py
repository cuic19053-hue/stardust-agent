"""Compare complete, single-event Chinese statements. Unparsed context stays unknown."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from .student_intake_guard import number

# Reject ambiguous spoken numerals such as 一万二 and mixed strings such as 一2.
NUMBER = r"(?:[0-9]{1,9}(?:\.[0-9]{1,4})?万?|[一二两三四五六七八九][百千万]|[一二三四五六七八九]?十[一二三四五六七八九]?|[零一二两三四五六七八九])"
OWNER = r"(?P<owner>本团队|项目团队|团队|我本人|本人|申请人本人|我)?"
INTERVIEW = re.compile(OWNER + r"(?P<stage>计划|拟|准备|将|已经完成|已完成|已经|已|尚未|还未|未曾|尚未开展|尚未进行)"
    r"(?:对(?P<before>" + NUMBER + r")[位名个](?P<people_before>教师|老师|学生|居民)进行访谈|访谈(?:了)?"
    r"(?P<after>" + NUMBER + r")[位名个](?P<people_after>教师|老师|学生|居民))")
COST = re.compile(r"(?P<scope>耗材|设备|差旅|材料|本项目|项目)?(?:的)?(?P<stage>总预算|预算总额|预算|实际支出|已支出|已经支出)"
    r"(?:为|是|[：:])?(?P<approx>约为|约|大约)?(?P<n>" + NUMBER + r")元")
AWARD = re.compile(OWNER + r"(?:已经|已)?(?:获得|荣获|获)(?:了)?"
    r"(?P<award>(?:[\u4e00-\u9fffA-Za-z0-9·]{0,28}(?:赛|杯))?(?:校级|省级|国家级)?(?:一等奖|二等奖|三等奖|特等奖|优秀奖|金奖|银奖|铜奖))")
DATE = re.compile(r"(?P<event>项目启动|项目结题|访谈|调研)(?:日期|时间)(?:为|是|[：:])?"
    r"(?P<year>20[0-9]{2})(?:年(?P<cm>[0-9]{1,2})月(?P<cd>[0-9]{1,2})[日号]|"
    r"(?P<sep>[-/])(?P<m>[0-9]{1,2})(?P=sep)(?P<d>[0-9]{1,2}))")


@dataclass(frozen=True)
class Wording:
    kind: str
    topic: str
    # Labels double as the student-facing names of differences.
    values: tuple[tuple[str, str | Decimal | bool], ...]

    def differences(self, other):
        return [key for (key, value), (_, original) in zip(self.values, other.values) if value != original]


def owner(value):
    if value in {"本团队", "项目团队", "团队"}:
        return "团队"
    return "本人" if value else ""


def parse(text):
    if not text or len(text) > 140:
        return None
    text = text.strip().removesuffix("。").strip()
    match = INTERVIEW.fullmatch(text)
    if match:
        stage = match["stage"]
        if stage in {"计划", "拟", "准备", "将"}:
            stage = "计划"
        elif stage.startswith(("尚未", "还未", "未曾")):
            stage = "未开展"
        else:
            stage = "已开展"
        # Completing an interview and merely starting one are different claims.
        if match["stage"] in {"已经完成", "已完成"}:
            stage = "已完成"
        people = match["people_before"] or match["people_after"]
        count = number(match["before"] or match["after"])
        if count < 1 or count != count.to_integral_value():
            return None
        return Wording("interview", people.replace("老师", "教师"), (
            ("访谈进度", stage), ("访谈人数", count),
            ("访谈主体", owner(match["owner"]))))
    match = COST.fullmatch(text)
    if match:
        scope = match["scope"] or ""
        return Wording("expense", scope.replace("本项目", "项目"), (
            ("款项性质", "预算" if "预算" in match["stage"] else "支出"),
            ("金额", number(match["n"])), ("金额是否为估算", bool(match["approx"]))))
    match = AWARD.fullmatch(text)
    if match and match["owner"]:
        return Wording("award", match["award"], (("获奖主体", owner(match["owner"])),))
    match = DATE.fullmatch(text)
    if match:
        try:
            value = date(int(match["year"]), int(match["cm"] or match["m"]), int(match["cd"] or match["d"]))
        except ValueError:
            return None
        return Wording("event_date", match["event"], (("日期", value.isoformat()),))
    return None
