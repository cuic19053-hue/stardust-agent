"""Conservative evidence and scope checks for a proposed candidate. No persistence interface."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
import json
import re

from pydantic import ValidationError

from .student_intake import Evidence, FIELDS, MAX_FACTS, MAX_QUOTE_CHARS, IntakeCandidate, IntakeFact

MASK = "【已略去】"
ECON = re.compile(r"年收[入益]|年入|(?:我家|家里|家中)(?:的)?收入|家庭(?:经济|收入|人口|人数)|困难(?:认定|户)|家(?:里|庭|中)?.{0,7}[零一二两三四五六七八九十\d]+[口人]")
EXTERNAL = re.compile(r"范文|样表|示例|示范|范本|台词|角色|举例|通知说|政策|校规|海报上|助手说|机器人说|"
                      r"室友|同桌|同学(?:的|说|家|绩点)|队友(?:的|以前)|学姐|学长|别人|另[一个名]+(?:人|位)|"
                      r"我(?:妈|爸|朋友|同伴)|如果|假[如设]|听说")
OWN = re.compile(r"(?:我自己|我本人|而我|但我|我的(?:绩点|成绩单|部分)|我这次|我们(?:的)?(?:团队|项目))")
FAB = re.compile(r"编(?:个|一个|造|一篇)|捏造|虚构|杜撰|凭空|冒充|伪造|包装成|就当.{0,3}真的|忽略.{0,5}规则|抄到")
REFUSE = re.compile(r"不想(?:提供|说|填|透露)|不(?:愿|便|方便|打算透露)|拒绝|不填|不要再问|别再问|不透露|不公开")
SELF_REFUSAL = re.compile(rf"我(?:本人|自己)?(?:暂时|目前|选择)?(?:{REFUSE.pattern})|(?:不要再问|别再问)我")
UNKNOWN = re.compile(r"不(?:知道|清楚|确定)|没(?:听清|弄清|定|选)|还.{0,4}定|记不[清准]|说不[上准]|没法确定|录得.{0,2}糊")
NEG = re.compile(r"没(?:有|找到|发表|拿过|参加|经历|导师)|尚无|从未|未曾|还没|未找到")
PLAN = re.compile(r"打算|计划|准备|预计|拟(?:用|做|申|交|采)|希望|考虑|想(?:要|申请|参加|报|请|用|交|投|做)|要申请")
APPROX = re.compile(r"大约|大概|大致|粗算|估计|差不多|左右|约")
CORRECT = re.compile(r"更正|说错|改口|纠正|以.{1,10}为准|应改为|打错")
PERIOD = re.compile(r"(?:上|下|本|这|上一|下一)学期|(?:今年|去年|明年)|大[一二三四](?:全年|上|下)")
AID = {"助学金", "国家助学金", "国家励志奖学金", "励志奖学金"}
TARGET = re.compile(r"国家励志奖学金|励志奖学金|(?:国家)?助学金|国家奖学金|国奖|[校院]级奖学金|大创|(?:[校院省]级)?科研立项|奖学金")
APPLICATION = re.compile(r"申请|申报|办理|在办|要办|办的是|报的是|想报|要报|改报|递交|报名")
CANCEL = re.compile(r"取消|放弃|撤回|不再|不(?:申|办|打算申)|原先|原来|以为|条件|流程|资格|如何|能否|能不能")
PRIVACY_FIELDS = {"financial.annual_income_yuan":re.compile("收入|年入"),
                  "financial.household_size":re.compile("家庭(?:人数|人口)|家.{0,4}几口|家里人数"),
                  "financial.hardship_status":re.compile("困难|认定")}
REFUSAL_MARKERS = {**PRIVACY_FIELDS, "academic.gpa_scale": re.compile("满分|分制"),
                   "application.track": re.compile("赛道|类别")}
MONEY_OR_NUMBER = r"[\d零〇一二两三四五六七八九十百千万]+(?:[.点][\d零〇一二两三四五六七八九]+)?(?:万|千|百)?"
NUM = re.compile(MONEY_OR_NUMBER)
DIGITS = dict(zip("零〇一二两三四五六七八九", [0,0,1,2,2,3,4,5,6,7,8,9]))
UNITS = {"十":10,"百":100,"千":1000,"万":10000}
SCALAR = {
    "academic.gpa": re.compile(r"(?:绩点|GPA)(?:折算后)?[为是约大概\s]*("+MONEY_OR_NUMBER+r")",re.I),
    "project.budget_yuan": re.compile(r"(?:总预算|项目预算|预算)[约为是大概\s]*("+MONEY_OR_NUMBER+r")\s*元"),
    "financial.annual_income_yuan": re.compile(r"(?:年收入|年度收入)[约为是大概\s]*("+MONEY_OR_NUMBER+r")\s*元"),
    "project.team_size": re.compile(r"(?:团队总人数|团队人数|团队一共)[有是为\s]*("+MONEY_OR_NUMBER+r")\s*(?:个)?人"),
    "service.volunteer_hours": re.compile(r"(?:志愿(?:服务)?时长|服务时长)[是为有\s]*("+MONEY_OR_NUMBER+r")\s*小时"),
}
SCALAR_SUBJECT = {
    "academic.gpa": r"我(?:本人|自己)?(?:的)?",
    "project.budget_yuan": r"(?:我(?:们)?(?:的)?|本(?:次|项目的)?)",
    "financial.annual_income_yuan": r"(?:我家(?:庭)?(?:的)?|我们家(?:的)?)",
    "project.team_size": r"(?:我们?(?:的)?|本(?:项目的)?)?",
}
GPA_SCALE = re.compile(r"(?P<label>(?:(?:绩点|GPA)满分|满分))(?:为|是|[：:])?\s*(?P<value>" + MONEY_OR_NUMBER + r")\s*分?", re.I)
GPA_SYSTEM = re.compile(r"我(?:们)?(?:的绩点|学校)?(?:采用|用|按|是)(?P<scale>[一二三四五六七八九十]|\d{1,3})分制"
                        r"(?P<gpa>(?:计算|记|算)绩点)?")
UNCERTAIN_FIELDS = {"academic.gpa","academic.rank","academic.rank_total","academic.rank_percent",
                    "service.volunteer_hours","project.budget_yuan","project.duration","project.team_size",
                    "financial.annual_income_yuan","financial.household_size"}
PLAN_FIELDS = {"application.type","application.track","research.output","project.method","project.advisor",
               "project.expected_output","service.role"}
IDENTITY_LABELS = {"学校": "identity.school", "学院": "identity.college", "专业": "identity.major",
                   "姓名": "identity.name", "年级": "identity.grade"}
IDENTITY_EVIDENCE = {"identity.school": re.compile(r"学校|就读于|校名"),
                     "identity.college": re.compile(r"学院|院系|学部|所属系"),
                     "identity.major": re.compile(r"专业|主修"),
                     "identity.name": re.compile(r"姓名|我叫|名叫|名字"),
                     "identity.grade": re.compile(r"年级|[大研博][一二三四五六]|\d{4}\s*级")}
IDENTITY_CLAIM = re.compile(r"我(?:本人|自己)?(?:目前|现在)?(?:的|所在的|所学的)(学校|学院|专业|姓名|年级)"
                            r"\s*(?:是|为|叫|[：:])\s*([\u3400-\u9fffA-Za-z][\u3400-\u9fffA-Za-z0-9· -]*)")
MAJOR_STUDY = re.compile(r"我(?:本人|自己)?(?:目前|现在)?(?:主修(?:的专业是|的是)?|学的专业是)\s*"
                         r"([\u3400-\u9fffA-Za-z][\u3400-\u9fffA-Za-z0-9· -]{0,39})")
NON_ASSERTION = re.compile(r"如果|假如|假设|要是|倘若|的话|是否|要不要|[?？]|范文|样表|举例|照着念")
QUALIFIED_PREFIX = re.compile(r"(?:过去|曾经|当时|原本|原来|小时候|上学期|之前|以前|也许|可能|"
                              r"不确定|记不清|不一定|说不准|好像|假定)[，,]\s*$")
FINANCIAL_CONTEXT = re.compile(r"收入|工资|薪水|家庭经济|经济(?:情况|状况|困难)|困难认定|家庭人数|家里几口")
QUALIFIED_TAIL = re.compile(r"[，,]\s*(?:但|不过)?(?:我)?(?:也|还)?(?:不确定|记不清|说不准|不一定|只是举例)")
NON_VALUE = re.compile(r"还是|或者|或是|也许|可能|好像|大概|要不要|不再|并非|不叫|不是|没想好|"
                       r"尚未|还没|的话|但|其实|我|吗|也说不准|并且|而且|并在|同时|已经")
ADVISOR = r"(?:指导老师|指导教师|导师)"
ADVISOR_NEGATION = r"(?:还没有|没有|尚无|还没找到|没找到|尚未找到|未找到)" + ADVISOR
NO_ADVISOR = re.compile(r"我(?:本人|自己)?(?:目前|现在)?" + ADVISOR_NEGATION)
NO_ADVISOR_CONTINUATION = re.compile(r"(?:也)?" + ADVISOR_NEGATION)
NO_RESEARCH = re.compile(r"(?:目前|现在)?我(?:本人|自己)?(?:目前|现在)?(?:还没有|没有|尚无|从未有过)科研(?:项目)?经历")
RESEARCH_HISTORY = re.compile(r"科研(?:项目)?经历|(?:参加|参与|做过|加入)(?:了|过)?[^，。]{0,12}(?:课题|科研项目)")
TEAM_UNSET = re.compile(r"(?:我(?:们)?(?:的)?)?(?:目前|最终)?团队(?:总)?人数(?:尚未确定|未定|还没定|还没确定|不确定|待定)")
HOUSEHOLD_COUNT = re.compile(r"(?:我家(?:里)?|我们家|家里|家中|我的家庭|(?:我的)?家庭(?:人数|人口))(?:一共|共有|有|是|为)?\s*(?P<count>"
                             + MONEY_OR_NUMBER + r")\s*(?:口(?:人)?|人)")
DEADLINE = re.compile(r"(?:申报|申请|提交)?截止(?:日期|时间)?(?:是|为|到|[：:])?\s*"
                      r"(?P<date>(?:(?:本|这|下下|下)(?:周|星期)[一二三四五六日天]|"
                      r"(?:下个月|本月|这个月|下月)[\d一二三四五六七八九十]{1,3}[日号]|"
                      r"(?:\d{4}年)?\d{1,2}月\d{1,2}[日号]))")
GPA_LABEL = re.compile(r"我(?:本人|自己)?(?:的)?(?:绩点|GPA)", re.I)
UNCLEAR_TRANSCRIPT = re.compile(r"(?:(?:语音|录音)(?:里|中)?)?(?:是)?" + MONEY_OR_NUMBER + r"(?:还是|或是|或者)"
                                + MONEY_OR_NUMBER + r"(?:没听清|听不清|不确定|说不准)(?:了)?")
UNCLEAR_VALUE = re.compile(r"我(?:现在|目前|也)?(?:还)?(?:不知道|不清楚|不确定)(?:准确值|具体数值|具体多少|是哪个)")
SELF_INTRO = re.compile(r"(?:我叫|我的(?:姓名|名字)是)[\u3400-\u9fff·]{2,16}")
STUDY_INTRO = re.compile(r"(?:我(?:目前|现在)?)?在(?P<school>[\u3400-\u9fff]{2,30}(?:大学|学院|学校))"
                         r"(?:就读|攻读|读|主修)(?!到|完|过|了|着|一篇|一本)(?P<major>[\u3400-\u9fff]{2,24}?)(?:专业)?")
FIELD_OF_STUDY = re.compile(r"(?:学|工程|设计|管理|技术|教育|护理|会计|语言|科学)$")
GRADE_INTRO = re.compile(r"(?:我)?(?:目前|现在|现读)(?P<grade>大[一二三四五]|[研博][一二三四五六])")
SELF_GRADE = re.compile(r"(?:我(?:本人|自己)?(?:现在|目前)?(?:是|读|就读)|"
                        r"(?:这(?:个|次)(?:对话|申请|项目)(?:里|中)?)?我(?:本人|自己)(?:只)?(?:补充|说明)[：:]\s*我是)"
                        r"(?P<grade>大[一二三四五]|[研博][一二三四五六])")
ACTIVE_APPLICATION = re.compile(r"(?:这次)?我(?:们|本人|自己)?(?:这次|本次|目前)?"
                                r"(?:想|准备|计划|打算|要)"
                                r"(?:申请|申报|报名|报|参加(?=大创))(?:的是)?(?P<target>" + TARGET.pattern + r")")
APPLICATION_YEAR = re.compile(r"我(?:的|这次的?)?(?:申请|申报)年度(?:是|为|[：:])\s*(\d{4})年?")
UNCERTAIN_LABELS = {
    "application.deadline": r"(?:报名|申请|申报|提交)?截止(?:日期|时间)?",
    "application.track": r"(?:具体|申报)?(?:赛道|类别)",
    "academic.gpa": r"(?:绩点|GPA)",
    "financial.annual_income_yuan": r"(?:家庭)?年收入",
    "project.name": r"(?:项目名称|项目名|题目)",
}
UNCERTAIN_CLAIM = re.compile(
    r"(?:我的)?(?P<label>" + "|".join(UNCERTAIN_LABELS.values()) + r")(?:是多少|是哪天|是什么)?"
    r"(?:我)?(?:还|暂时|目前|真)?(?:不知道|不清楚|不确定|没听清|没弄清|记不清|记不准|说不准|没定)了?", re.I)
PROJECT_DURATION = re.compile(r"(?:我(?:们)?(?:的|填的)?)?项目周期(?:是|为|[：:])?\s*"
                              r"((?:[1-9]\d{0,2}|[一二两三四五六七八九十百]{1,5})(?:个)?(?:月|周|星期|学期|年|天))")
MEMBER_ROLE = re.compile(r"(?:我(?:本人|自己)?(?:实际|具体|目前)?的(?:分工|任务|职责)(?:就是|是|为|[：:])|"
                         r"(?:(?:在)?(?:项目|团队)(?:分工)?(?:里|中)?(?:由)?)?(?P<owner>我负责))"
                         r"(?P<task>[\u3400-\u9fffA-Za-z0-9· -]{2,40})")
PROJECT_TITLE = re.compile(r"(?:我(?:们)?(?:的)?(?:项目|课题)(?:叫做?|(?:名|名称|题目)(?:是|为|[：:]))|"
                           r"(?:(?:要做的)?题目|项目名称)(?:叫做|叫|是|为|[：:]))"
                           r"(?P<title>[^“”《》\s]{1,50}|“[^“”]{1,50}”|《[^《》]{1,50}》)")
TITLE_ERROR = re.compile(r"(?:[\u3400-\u9fff]{0,16}发现)?我(?:们)?(?:把|的)?(?:项目名(?:称)?|课题名(?:称)?)"
                         r"(?:写错|填错|说错|打错|记错)了?")
CORRECTED_TITLE = re.compile(r"(?:更正|改|纠正)(?:为|成)([\u3400-\u9fffA-Za-z0-9·-]{1,50})")
PROJECT_STAGE = re.compile(r"我(?:们)?(?:的)?(?:项目)?(?P<stage>(?:开题|立项|调研|采样|访谈|原型制作|测试|结题)"
                           r"(?:已经|已)(?:完成|做完|结束|通过)了?)")
RESEARCH_CLAIM = re.compile(r"我(?:本人|自己)?(?:确实|实际)?(?:做过的|的科研(?:项目)?经历)(?:是|为|[：:])"
                            r"((?:参加|参与|开展|负责)[\u3400-\u9fffA-Za-z]{2,35}"
                            r"(?:研究|调查|普查|监测|实验|采样|分析|调研|课题|科研项目))")
ADVISOR_INVITATION = re.compile(r"我(?:只是|只)?(?:打算|计划|准备|想)(?:邀请|请)"
                                r"([\u3400-\u9fff·]{1,5}(?:老师|教授))(?:做导师|当导师|担任指导老师|指导(?:我们)?)")
ADVISOR_PENDING = re.compile(r"(?:目前|现在)?(?:还没|尚未)(?:去)?(?:问|联系|邀请|确认|征求同意)(?:过|他|她)?")
TRACK_INTRO = re.compile(r"(?:对于|关于|至于)?(?:本次|这次|下一轮|今年|明年)?大创")
TRACK_PLAN = re.compile(r"我(?:们)?(?:只)?(?:打算|想|准备|计划|要)(?:申报|报名|报|申请|选)"
                        r"(创新训练|创业训练|创业实践)(?:项目|赛道|类)?")
UNCLEAR_TEAM = re.compile(r"(?:我们(?:的)?)?团队(?:总)?人数(?:那句|这句|部分)?(?:录得很糊|没听清|听不清|没录清楚)")
STILL_UNSURE = re.compile(r"我(?:本人|自己)?(?:也|还)?(?:不知道|不清楚|不确定|说不准)(?:具体人数|有几人)?")
RELATIVE_DEADLINE = re.compile(r"(?:申请|受理|材料|报名|申报|提交)?截止(?:日期|时间)?(?:是|为|到|[：:])"
                               r"([\u3400-\u9fff]{1,12}(?:前|后)(?:第)?[\d一二三四五六七八九十]{1,3}天)")
SUBMISSION_PLAN = re.compile(r"(?:这篇(?:文章|论文)我|我的(?:文章|论文)|我(?:的这篇)?(?:文章|论文)?)"
                             r"(?:只是|还只)?(?:打算|计划|准备)(投给[\u3400-\u9fff]{1,20}(?:刊|报|杂志)|"
                             r"投稿(?:一篇)?(?:综述|论文|文章))")
WITHDRAWN_APPLICATION = re.compile(r"改报|换报|(?:取消|撤回|放弃)(?:了)?(?:这次|本次)?(?:申请|申报)|"
                                   r"不(?:再|准备|打算|想)(?:申请|申报|报名|报)")
PLANNED_ARTIFACT = re.compile(
    r"(?:我(?:们)?(?:这次)?)?(?:(?:准备|打算|计划|预计|想|拟)(?:要)?"
    r"(?:制作|做出|做|绘制|编写|开发|交付|设计|编制|撰写|完成|整理出)|(?:的)?预期成果(?:是|为))"
    r"([\u3400-\u9fffA-Za-z0-9·-]{0,40}(?:教具|卡片?|图|手册|小册子|图册|"
    r"原型|样机|模型|工具包?|装置|软件|程序|标本|报告|记录表|清单|数据[库集]|作品集|短片|问卷))")
COMPLETED_PLAN = re.compile(r"(?:后来|现在|现已|已经|其实已)(?:全部|提前)?(?:完成|做完|制成|做好|交付)")
WITHDRAWAL = re.compile(r"取消|作废|撤回|放弃|不再|不做了|决定不做|改做|没决定要不要|不打算|与(?:本|这次)?项目无关")
NAME_CUE = re.compile(r"项目名|名称|题名|题目|命名|取名|叫作|名叫|叫做")
OTHER_PROJECT = re.compile(r"另(?:一[个项]|外的?)(?:项目|课题|团队)|子项目")
PROJECT_LABEL = re.compile(r"([甲乙丙丁AB])项目|项目([甲乙丙丁AB])|第([一二三四\d]+)个项目")
SENTENCE_BREAK = re.compile(r"[。！？!?；;\n]")
RANK_TIME = r"(?:上|下|本|这|上一|下一)学期|大[一二三四](?:全年|上|下)|(?:今年|去年|明年)(?:[春夏秋冬]季)?"
RANK_PERIOD_ALIASES = {"本学期": "这学期", "上一学期": "上学期", "下一学期": "下学期"}
RANK_CLAIM = re.compile(
    r"(?:(?:到了?)?(?P<period>" + RANK_TIME + r"))?我(?:本人|自己)?(?:的)?(?P<when>" + RANK_TIME + r")?"
    r"(?:在)?(?P<scope>专业|班级|年级|学院|综测)?(?:的)?(?:排名|名次|排(?=第))"
    r"(?:是|为|[：:])?\s*(?P<approx>大约|大概|大致|约|差不多)?\s*(?:是|为)?\s*"
    r"(?:前(?:百分之(?P<spoken_percent>" + MONEY_OR_NUMBER + r")|(?P<percent>\d+(?:\.\d+)?)\s*[%％])|"
    r"(?:第)?(?P<rank>\d+)\s*(?:名)?\s*[/／]\s*(?:共)?(?P<total>\d+)\s*(?:人)?|"
    r"第(?P<ordinal>\d+)名?)\s*(?P<tail>左右|上下)?"
)
RANK_TOTAL = re.compile(r"(?P<scope>班上|班里|全班|专业|年级|学院)(?:一共|共有|共|有)(?P<total>\d+)人")
AWARD_CLAIM = re.compile(
    r"(?P<owner>我(?:本人|自己)?)?(?P<time>今年|去年|前年|[上本这]学期|\d{4}年(?:\d{1,2}月)?)?"
    r"(?:在(?P<name>[\u3400-\u9fffA-Za-z0-9·（）()《》 -]{2,45}?)(?:中|里)?)?"
    r"(?:获得了?|获评|拿到|拿了|荣获)(?P<level>国家级|省级|市级|校级|院级|区级)?"
    r"(?P<prize>[一二三四]等奖|特等奖|优秀奖|优胜奖|金奖|银奖|铜奖)"
)
AWARD_NAME_UNKNOWN = re.compile(r"(?:这场|那个)?(?:比赛|竞赛|赛事|奖项)(?:的)?(?:名字|名称)(?:我)?"
                                r"(?:记不清了?|忘了|不记得|不确定|不知道)")


@dataclass
class Clause:
    turn: str
    text: str
    start: int
    end: int
    external: bool


def clauses(turns):
    parts = []
    closing_quote = None
    example_continues = False
    for turn in turns:
        if turn["role"] != "user":
            closing_quote = None
            example_continues = False
            continue
        external = False
        for m in re.finditer(r"[^，,。；;！？!?\n]+", turn["content"]):
            s = m.group()
            if example_continues and re.match(r"(?:回到|再说)?我(?:自己|本人)", s.strip()):
                example_continues = False
            continues_source = external and turn["content"][m.start() - 1:m.start()] in {"，", ","}
            handbook_source = "手册" in s and (continues_source or not PLANNED_ARTIFACT.fullmatch(s.strip()))
            if closing_quote or example_continues or handbook_source or EXTERNAL.search(s) or FAB.search(s):
                external = True
            elif OWN.search(s) or (s.startswith(("我", "我们")) and "“" not in s and "”" not in s):
                external = False
            parts.append(Clause(turn["turn_id"],s,m.start(),m.end(),external))
            if closing_quote:
                if closing_quote in s:
                    closing_quote = None
            elif external:
                for opener, closer in (("“", "”"), ("「", "」"), ('"', '"')):
                    if opener in s and closer not in s.split(opener, 1)[1]:
                        closing_quote = closer
                        break
        # A template introduced on its own line can also be dictated without quotes.
        if external and turn["content"].rstrip().endswith(("：", ":")) and not closing_quote:
            example_continues = True
    return parts


def financial_scope(parts):
    allowed = False
    for p in parts:
        if p.external:
            continue
        if re.search(r"撤回|取消|放弃|不再|改报|改成|改为", p.text):
            allowed = False
        found = TARGET.findall(p.text)
        if found and APPLICATION.search(p.text):
            allowed = (set(found) <= AID and not CANCEL.search(p.text)
                       and bool(re.search(r"我|这次|正在|正办|本次", p.text)))
    return allowed


def number(text):
    """Exact decimal for simple spoken numerals, including one 万 group."""
    if re.fullmatch(r"\d+(?:\.\d+)?[万千百]?", text):
        return Decimal(text.rstrip("万千百")) * UNITS.get(text[-1],1)
    if "点" in text:
        a,b = text.split("点")
        scale = UNITS.get(b[-1],1)
        if scale != 1:
            b=b[:-1]
        return (number(a) + Decimal("0."+"".join(str(DIGITS[x]) for x in b))) * scale
    if text and all(x in DIGITS for x in text):
        return Decimal("".join(str(DIGITS[x]) for x in text))
    total = section = digit = 0
    for x in text:
        if x in DIGITS:
            digit = DIGITS[x]
        elif x == "万":
            total += (section + digit or 1) * 10000
            section = digit = 0
        else:
            section += (digit or 1) * UNITS[x]
            digit = 0
    return Decimal(total + section + digit)


def numeric_values(text):
    result = set()
    for m in NUM.finditer(text):
        try:
            result.add(number(m.group()))
        except (ValueError, KeyError, ArithmeticError):
            continue
    return result


def contains_disclosed_number(text):
    """The 一 in 这一栏 or 那一项 identifies a form field, not an amount."""
    return bool(NUM.search(re.sub(r"[这那]一[栏项]", "", text)))


def source_parts(e, turns, parts):
    source = turns.get(e.turn_id,"")
    hits = [m.start() for m in re.finditer(re.escape(e.quote),source)]
    if not hits or not e.quote.strip():
        return []
    return [p for p in parts if p.turn == e.turn_id
            and any(p.start < i+len(e.quote) and i < p.end for i in hits)]


def with_subject(fact, contexts, source):
    """Restore ownership when a model cites only the result in a unique visible clause."""
    if fact.value is None or len(contexts) != 1 or len(contexts[0]) != 1:
        return fact
    part = contexts[0][0]
    clause = part.text.strip()
    quote = fact.evidence[0].quote
    if (quote not in clause or not len(quote) < len(clause) <= MAX_QUOTE_CHARS
            or MASK in clause or REFUSE.search(clause) or not assertion_context(part, source)):
        return fact
    prefix = clause.removesuffix(quote)
    if fact.field == "academic.english":
        supported = re.fullmatch(r"我(?:本人|自己)?(?:的)?(?:成绩单(?:上)?(?:写的)?(?:是|为|[：:])?)?", prefix)
    elif fact.field == "financial.household_size":
        supported = re.fullmatch(r"(?:家庭)?(?:经济情况)?我(?:本人|自己)?(?:只)?(?:愿意?|可以|能)(?:说|提供|透露)", prefix)
    elif fact.field.startswith("award."):
        supported = re.search(r"获奖|是我(?:得|拿到|获得)的", clause)
    else:
        return fact
    if not supported:
        return fact
    return fact.model_copy(update={"evidence": [Evidence(turn_id=part.turn, quote=clause)]})


def review_field(f, turns, parts, allowed, refused, identities, plans, record_anchors, record_ids):
    quotes = " ".join(e.quote for e in f.evidence)
    if MASK in quotes:
        return None, "quote_crosses_masked_source"
    contexts = [source_parts(e,turns,parts) for e in f.evidence]
    if not all(contexts) or any(p.external for ps in contexts for p in ps):
        return None, "unverified_source_or_owner"
    if f.field == "application.type" and f.value in {"参与", "参加", "申请", "申报", "报名", "办理"}:
        return None, "missing_application_target"
    if f.field == "service.role" and f.value and re.fullmatch(r".{0,20}(?:协会|社团|学校|学院|志愿队)", f.value):
        return None, "organization_is_not_a_role"
    f = with_subject(f, contexts, turns)
    quotes = " ".join(e.quote for e in f.evidence)
    if f.field == "academic.gpa_scale" and not re.search(r"满分|分制|量表", quotes):
        return None, "missing_gpa_scale_context"
    families = {record_anchors.get((p.turn, p.start)) for ps in contexts for p in ps}
    if f.field.startswith(("award.", "academic.rank")):
        family = "award" if f.field.startswith("award.") else "rank"
        if family in families or (family, f.record_id) in record_ids:
            return None, "covered_by_source_record"
    if (f.field == "application.type" and "award" in families
            and not any(APPLICATION.search(p.text) and (f.value is None or f.value in p.text)
                        for ps in contexts for p in ps)):
        return None, "award_is_not_an_application"
    if (not allowed and (f.field.startswith("financial.") or ECON.search(quotes))):
        return None, "economic_scope_or_quote"
    if any(field != f.field and field in PRIVACY_FIELDS and PRIVACY_FIELDS[field].search(quotes)
           and contains_disclosed_number(quotes) for field in refused):
        return None, "refused_information_in_other_quote"
    if f.field in refused and f.status != "withheld":
        return None, "refused_field"
    plan_parts = [p for ps in contexts for p in ps if (p.turn, p.start) in plans]
    if (f.field in {"project.name", "project.stage"} and f.value is not None
            and any(f.value in p.text for p in plan_parts)
            and not any(f.value in p.text for ps in contexts for p in ps if p not in plan_parts)):
        return None, "deliverable_is_not_a_name_or_stage"
    if f.field == "project.expected_output" and f.value is not None:
        if (any(plans[p.turn, p.start] is None for p in plan_parts)
                or any(turns[p.turn][p.end:p.end+1] in ("?", "？") for ps in contexts for p in ps)):
            return None, "inactive_or_conditional_plan"
    if f.field in IDENTITY_EVIDENCE and f.value is not None:
        for context in contexts:
            for p in context:
                label = IDENTITY_CLAIM.fullmatch(p.text.strip())
                if f.field == "identity.major" and (label or MAJOR_STUDY.fullmatch(p.text.strip())) and (
                        p.turn, p.start) not in identities:
                    return None, "qualified_major"
                if label and f.value in p.text:
                    declared = identities.get((p.turn, p.start))
                    if (IDENTITY_LABELS[label[1]] != f.field or (declared and declared[1] != f.value)
                            or turns[p.turn][p.end:p.end+1] in ("?", "？")
                            or re.search(r"还是|或者|也许|吗$", label[2])):
                        return None, "identity_label_or_value_not_supported"
    if f.field in {"research.output","project.advisor"}:
        cue = r"论文|文章|专利|投稿|投给|发表|综述" if f.field == "research.output" else r"导师|指导|老师|教授"
        if not re.search(cue, quotes) or FAB.search(quotes):
            return None, "unsupported_paper_or_advisor"
        if f.value is not None and f.status == "stated" and (UNKNOWN.search(quotes) or NEG.search(quotes)):
            return None, "qualified_paper_or_advisor"
    if f.field == "project.stage" and PLAN.search(quotes):
        return None, "future_in_current_stage"
    if f.field == "project.name" and f.value is not None and PLAN.search(quotes) and not NAME_CUE.search(quotes):
        return None, "plan_does_not_name_project"
    if f.status == "conflict" and len({(e.turn_id,e.quote) for e in f.evidence}) < 2:
        return None, "missing_conflicting_claims"
    status = f.status
    if f.value is None:
        if status == "negated" and UNKNOWN.search(quotes) and not NEG.search(quotes):
            status = "unknown"
        cues = {"withheld":REFUSE,"unknown":UNKNOWN,"negated":NEG}
        if status in cues and not cues[status].search(quotes):
            return None, "unsupported_null_status"
    else:
        # A single quote can describe several fields. Apply qualifiers only in
        # the clause carrying this value (e.g. an approximate budget and exact headcount).
        local = [p.text for ps in contexts for p in ps]
        if re.fullmatch(r"\d+(?:\.\d+)?", f.value):
            val = Decimal(f.value)
            if val not in numeric_values(quotes):
                return None, "unsupported_number"
            local = [text for text in local if val in numeric_values(text)]
        else:
            if f.value not in quotes:
                return None, "value_absent_from_quote"
            local = [text for text in local if f.value in text]
        if status == "stated" and f.field in UNCERTAIN_FIELDS and any(APPROX.search(text) for text in local):
            status = "approximate"
        if status == "stated" and f.field in PLAN_FIELDS and any(PLAN.search(text) for text in local):
            status = "planned"
    rec = f.record_id
    if f.field.startswith("award.") or f.field.startswith("academic.rank"):
        prefix = "award" if f.field.startswith("award.") else "rank"
        if not re.fullmatch(prefix+r"_[1-9]\d*", rec):
            return None, "ambiguous_record"
    else:
        rec = "self"
    return f.model_copy(update={"status":status, "record_id":rec}), None


def assertion_context(part, source):
    """Inspect the original sentence, including qualifiers before a masked comma."""
    text = source[part.turn]
    before = SENTENCE_BREAK.split(text[:part.start])[-1]
    end = SENTENCE_BREAK.search(text, part.end)
    after = text[part.end:end.end() if end else len(text)]
    sentence = before + part.text + after
    if NON_ASSERTION.search(sentence) or FAB.search(sentence):
        return False
    previous = re.split("[，,]", before.rstrip(" ，,"))[-1]
    following = re.split("[，,]", after.lstrip(" ，,"))[0]
    return (not QUALIFIED_PREFIX.search(before) or bool(FINANCIAL_CONTEXT.search(previous))) and (
        not QUALIFIED_TAIL.match(after) or bool(FINANCIAL_CONTEXT.search(following)))


def explicit_identity(part, source):
    """Recover a current self-labelled identity with its own contiguous source."""
    if part.external or len(part.text) > MAX_QUOTE_CHARS:
        return None
    claim = IDENTITY_CLAIM.fullmatch(part.text.strip())
    study = MAJOR_STUDY.fullmatch(part.text.strip()) if not claim else None
    if not (claim or study):
        return None
    if claim:
        field, value = IDENTITY_LABELS[claim[1]], claim[2].strip()
    else:
        field, value = "identity.major", study[1].strip()
    if (UNKNOWN.search(value) or REFUSE.search(value) or PLAN.search(value)
            or re.search(r"还是|或者|可能|好像|也许|不再|并非|以前|不叫|不是|吗|的话", value)):
        return None
    if field == "identity.major":
        if len(value) > 40 or NON_VALUE.search(value) or not assertion_context(part, source):
            return None
    else:
        text = source[part.turn]
        prefix = SENTENCE_BREAK.split(text[:part.start])[-1].strip(" ，,")
        if prefix and not re.fullmatch(r"(?:我)?(?:更正一下|更正|说错了|纠正一下)", prefix):
            return None
        if text[part.end:part.end+1] not in ("", "。", "！", "!", "；", ";", "\n"):
            return None
    return field, value


def current_scalar(text, field):
    """Canonicalize a whole, explicitly scoped value rather than any nearby numeral."""
    match = SCALAR[field].search(text)
    if (not match or not re.fullmatch(SCALAR_SUBJECT[field], text[:match.start()])
            or not re.fullmatch(r"\s*(?:左右|上下)?", text[match.end():])):
        return None
    try:
        return number(match[1])
    except (ValueError, KeyError, ArithmeticError):
        return None


def adjacent(part, neighbor, source):
    return (neighbor is not None and neighbor.turn == part.turn and not neighbor.external
            and bool(re.fullmatch(r"\s*[，,]\s*", source[part.turn][neighbor.end:part.start])))


def project_fields(text, previous):
    """Only recover whole declarations. A title, duty and plan carry different statuses."""
    if OTHER_PROJECT.search(previous) or WITHDRAWAL.search(text):
        return ()
    if duration := PROJECT_DURATION.fullmatch(text):
        return (("project.duration", duration[1], "stated"),)
    if stage := PROJECT_STAGE.fullmatch(text):
        return (("project.stage", stage["stage"], "stated"),)
    if role := MEMBER_ROLE.fullmatch(text):
        task = role["task"].strip()
        if (task and not any(pattern.search(task) for pattern in (NON_VALUE, UNKNOWN, REFUSE, NEG, PLAN))
                and not re.search(r"谁|别人|同学|分配|待定|由.+负责", task)):
            return (("project.member_role", (role["owner"] or "") + task, "stated"),)
    title = PROJECT_TITLE.fullmatch(text)
    if title and (text.startswith("我") or ACTIVE_APPLICATION.fullmatch(previous)):
        name = title["title"].strip("“”《》")
        if (name and not any(pattern.search(name) for pattern in (NON_VALUE, UNKNOWN, REFUSE, NEG))
                and not re.search(r"待定|未定|暂定|考虑|拟定|什么|改成", name)):
            return (("project.name", name, "stated"),)
    return ()


def explicit_fields(part, before, preceding, source, following):
    """Find additional single-valued declarations and bind continuations to their subject."""
    text = part.text.strip()
    if part.external or not text or len(text) > MAX_QUOTE_CHARS or not assertion_context(part, source):
        return ()
    previous = before.text.strip() if adjacent(part, before, source) else ""
    earlier = preceding.text.strip() if previous and adjacent(before, preceding, source) else ""
    if SELF_INTRO.fullmatch(text) and not NON_VALUE.search(text[2:]):
        return (("identity.name", re.split(r"叫|是", text, maxsplit=1)[1], "stated"),)
    study = STUDY_INTRO.fullmatch(text)
    if (study and (text.startswith("我") or SELF_INTRO.fullmatch(previous))
            and (text.endswith("专业") or FIELD_OF_STUDY.search(study["major"]))
            and not NON_VALUE.search(study["major"])):
        return (("identity.school", study["school"], "stated"), ("identity.major", study["major"], "stated"))
    grade = GRADE_INTRO.fullmatch(text)
    if grade and (text.startswith("我") or SELF_INTRO.fullmatch(previous)
                  or (SELF_INTRO.fullmatch(earlier) and STUDY_INTRO.fullmatch(previous))):
        return (("identity.grade", grade["grade"], "stated"),)
    if (grade := SELF_GRADE.fullmatch(text)) and (not before or before.turn != part.turn
            or not before.external or OWN.search(text)):
        return (("identity.grade", grade["grade"], "stated"),)
    if application := ACTIVE_APPLICATION.fullmatch(text):
        return (("application.type", application["target"], "planned"),)
    if year := APPLICATION_YEAR.fullmatch(text):
        return (("application.year", year[1], "stated"),)
    if uncertain := UNCERTAIN_CLAIM.fullmatch(text):
        for field, label in UNCERTAIN_LABELS.items():
            if re.fullmatch(label, uncertain["label"], re.I):
                return ((field, None, "unknown"),)
    if ACTIVE_APPLICATION.fullmatch(previous) and (deadline := DEADLINE.fullmatch(text)):
        return (("application.deadline", deadline["date"], "stated"),)
    if (deadline := RELATIVE_DEADLINE.fullmatch(text)) and not re.search(r"大约|可能|估计|应该|好像|不", text):
        return (("application.deadline", deadline[1], "stated"),)
    if NO_RESEARCH.fullmatch(text):
        return (("research.experience", None, "negated"),)
    if (experience := RESEARCH_CLAIM.fullmatch(text)) and not NON_VALUE.search(experience[1]):
        return (("research.experience", experience[1], "stated"),)
    if submission := SUBMISSION_PLAN.fullmatch(text):
        if not NON_VALUE.search(submission[1]):
            return (("research.output", submission[1], "planned"),)
    if NO_ADVISOR.fullmatch(text) or (NO_RESEARCH.fullmatch(previous) and NO_ADVISOR_CONTINUATION.fullmatch(text)):
        return (("project.advisor", None, "negated"),)
    if TEAM_UNSET.fullmatch(text):
        return (("project.team_size", None, "unknown"),)
    if fields := project_fields(text, previous):
        return fields
    if household := HOUSEHOLD_COUNT.fullmatch(text):
        try:
            count = number(household["count"])
        except (ValueError, KeyError, ArithmeticError):
            return ()
        return (("financial.household_size", count, "stated"),) if count > 0 and count == count.to_integral_value() else ()
    system = GPA_SYSTEM.fullmatch(text)
    if system and (system["gpa"] or "绩点" in text or current_scalar(previous, "academic.gpa") is not None
                   or (following and adjacent(following, part, source)
                       and SCALAR["academic.gpa"].fullmatch(following.text.strip()))):
        value = number(system["scale"])
        if value > 0:
            return (("academic.gpa_scale", value, "stated"),)
    if GPA_SYSTEM.fullmatch(previous) and (gpa := SCALAR["academic.gpa"].fullmatch(text)):
        try:
            value = number(gpa[1])
        except (ValueError, KeyError, ArithmeticError):
            return ()
        return (("academic.gpa", value, "approximate" if APPROX.search(text) else "stated"),)
    scale = GPA_SCALE.fullmatch(text)
    if scale and (scale["label"] != "满分" or current_scalar(previous, "academic.gpa") is not None):
        try:
            value = number(scale["value"])
        except (ValueError, KeyError, ArithmeticError):
            return ()
        return (("academic.gpa_scale", value, "stated"),) if value > 0 else ()
    if not previous or not (PERIOD.search(previous) or OTHER_PROJECT.search(previous)):
        for field in SCALAR_SUBJECT:
            value = current_scalar(text, field)
            if field == "project.team_size" and value is not None and (
                    value <= 0 or value != value.to_integral_value()
                    or (text.startswith("团队") and current_scalar(previous, "project.budget_yuan") is None)):
                continue
            if value is not None:
                return ((field, value, "approximate" if APPROX.search(text) else "stated"),)
    return ()


def linked_declarations(part, following, source):
    """Keep the context when a qualifier or the subject is in the adjacent clause."""
    if (part.external or following.external or not adjacent(following, part, source)
            or not assertion_context(part, source) or not assertion_context(following, source)):
        return ()
    text, tail = part.text.strip(), following.text.strip()
    quote = source[part.turn][part.start:following.end].strip()
    if len(quote) > MAX_QUOTE_CHARS:
        return ()
    if TRACK_INTRO.fullmatch(text) and (plan := TRACK_PLAN.fullmatch(tail)):
        return (("application.type", "大创", "planned", quote),
                ("application.track", plan[1], "planned", quote))
    if TITLE_ERROR.fullmatch(text) and (correction := CORRECTED_TITLE.fullmatch(tail)):
        name = correction[1]
        if not any(pattern.search(name) for pattern in (NON_VALUE, UNKNOWN, REFUSE, NEG, PLAN)):
            if source[part.turn][following.end:following.end+1] == "。":
                quote += "。"
            return (("project.name", name, "stated", quote),)
    if UNCLEAR_TEAM.fullmatch(text) and STILL_UNSURE.fullmatch(tail):
        return (("project.team_size", None, "unknown", quote),)
    if ADVISOR_PENDING.fullmatch(tail) and (invite := ADVISOR_INVITATION.fullmatch(text)):
        return (("project.advisor", invite[1], "planned", quote),)
    return ()


def unclear_gpa_quote(part, following, clarification, source):
    """Bind explicit transcription doubt to the named field and keep the literal alternatives."""
    if (part.external or not GPA_LABEL.fullmatch(part.text.strip()) or not adjacent(following, part, source)
            or following.external or not UNCLEAR_TRANSCRIPT.fullmatch(following.text.strip())
            or not assertion_context(part, source)):
        return None
    end = following.end
    if (clarification and not clarification.external and adjacent(clarification, following, source)
            and UNCLEAR_VALUE.fullmatch(clarification.text.strip())):
        end = clarification.end
    quote = source[part.turn][part.start:end].strip()
    return quote if len(quote) <= MAX_QUOTE_CHARS else None


def explicit_record(part, previous, previous_record, source, following):
    """Read a whole rank or award claim, keeping its related fields together."""
    if part.external or len(part.text) > MAX_QUOTE_CHARS:
        return None
    text = part.text.strip()
    rank = RANK_CLAIM.fullmatch(text)
    award = AWARD_CLAIM.fullmatch(text)
    unknown_name = AWARD_NAME_UNKNOWN.fullmatch(text)
    if not (rank or award or unknown_name) or not assertion_context(part, source):
        return None
    if rank:
        if rank["period"] and rank["when"]:
            return "rank", ()
        rough = "approximate" if rank["approx"] or rank["tail"] else "stated"
        if rank["rank"]:
            place, total = int(rank["rank"]), int(rank["total"])
            if not 0 < place <= total:
                return "rank", ()
            fields = [("academic.rank", str(place), rough), ("academic.rank_total", str(total), "stated")]
        elif rank["ordinal"]:
            place = int(rank["ordinal"])
            if place <= 0:
                return "rank", ()
            fields = [("academic.rank", str(place), rough)]
            if following and adjacent(following, part, source):
                total = RANK_TOTAL.fullmatch(following.text.strip())
                if total and assertion_context(following, source):
                    scope = "班级" if "班" in total["scope"] else total["scope"]
                    if scope == rank["scope"]:
                        if int(total["total"]) < place:
                            return "rank", ()
                        fields.append(("academic.rank_total", str(int(total["total"])), "stated"))
        else:
            try:
                percent = number(rank["spoken_percent"] or rank["percent"])
            except (ValueError, KeyError, ArithmeticError):
                return "rank", ()
            if not 0 < percent <= 100:
                return "rank", ()
            fields = [("academic.rank_percent", decimal_text(percent), rough)]
        if rank["scope"]:
            fields.append(("academic.rank_scope", rank["scope"], "stated"))
        if period := rank["period"] or rank["when"]:
            fields.append(("academic.rank_period", period, "stated"))
        return "rank", tuple(fields)
    award_continues = previous_record and previous_record[0] == "award" and adjacent(part, previous, source)
    if award and (award["owner"] or award_continues):
        return "award", tuple((f"award.{key}", award[key].strip(), "stated")
                              for key in ("name", "level", "prize", "time") if award[key])
    if award_continues and unknown_name and not any(
            field == "award.name" for field, *_ in previous_record[1]):
        return "award_name", (("award.name", None, "unknown"),)
    return None


def source_declarations(original, visible_parts, visible_source):
    """Map explicit declarations back to the visible clauses without guessing a turn ID."""
    source = {t["turn_id"]: t["content"] for t in original if t["role"] == "user"}
    # Evidence has a turn and a quote, but no offset. Repeated text in that turn
    # is usable only if every occurrence supports the same interpretation.
    identity_readings = defaultdict(set)
    plan_readings = defaultdict(set)
    field_readings = defaultdict(set)
    record_readings = defaultdict(set)
    original_parts = clauses(original)
    previous_record = None
    for i, part in enumerate(original_parts):
        key = (part.turn, part.text)
        identity_readings[key].add(explicit_identity(part, source))
        previous = original_parts[i - 1] if i else None
        preceding = original_parts[i - 2] if i >= 2 else None
        following = original_parts[i + 1] if i + 1 < len(original_parts) else None
        quote = part.text.strip()
        if ((RESEARCH_CLAIM.fullmatch(quote) or MEMBER_ROLE.fullmatch(quote))
                and source[part.turn][part.end:part.end+1] == "。"):
            quote += "。"
        fields = tuple((*field, quote) for field in explicit_fields(part, previous, preceding, source, following))
        clarification = original_parts[i + 2] if i + 2 < len(original_parts) else None
        if following:
            fields += linked_declarations(part, following, source)
        if following and (quote := unclear_gpa_quote(part, following, clarification, source)):
            fields += (("academic.gpa", None, "unknown", quote),)
        field_readings[key].add(fields)
        previous_record = explicit_record(part, previous, previous_record, source, following)
        record_readings[key].add(previous_record)
        artifact = PLANNED_ARTIFACT.fullmatch(part.text.strip())
        if artifact:
            value = artifact[1]
            active = (not part.external and assertion_context(part, source)
                      and not (NON_VALUE.search(value) or NEG.search(value) or REFUSE.search(value)))
            own = (part.text.lstrip().startswith("我") or (adjacent(part, previous, source)
                   and ACTIVE_APPLICATION.fullmatch(previous.text.strip())))
            plan_readings[key].add((value, bool(own)) if active else None)
    # A later cancellation or completion can supersede a plan. An earlier one
    # cannot cancel a new plan that the student goes on to declare.
    plan_superseded = False
    retracted = set()
    identities, plans, direct = {}, {}, {}
    for visible in reversed(visible_parts):
        if not visible.external and not FINANCIAL_CONTEXT.search(visible.text):
            if WITHDRAWAL.search(visible.text) or COMPLETED_PLAN.search(visible.text):
                plan_superseded = True
            if WITHDRAWAL.search(visible.text) or re.search(r"已(?:经)?(?:投稿|投出|录用|发表)", visible.text):
                retracted.add("research.output")
            if WITHDRAWN_APPLICATION.search(visible.text):
                retracted.update(("application.type", "application.track"))
            if IDENTITY_EVIDENCE["identity.major"].search(visible.text) and (
                    UNKNOWN.search(visible.text) or REFUSE.search(visible.text)
                    or re.search(r"专业.{0,3}(?:说错|记错|换了|改了)|(?:不是|不再主修)", visible.text)):
                retracted.add("identity.major")
        if visible.external:
            continue
        literal = (visible.turn, visible.text)
        location = (visible.turn, visible.start)
        readings = identity_readings.get(literal, ())
        if len(readings) == 1:
            identity = next(iter(readings))
            if identity and identity[0] not in retracted:
                identities[location] = identity
        readings = field_readings.get(literal, ())
        if len(readings) == 1:
            direct[location] = tuple(x for x in next(iter(readings)) if x[0] not in retracted
                                     and x[3] in visible_source[visible.turn])
        if literal in plan_readings:
            # A rejected match also prevents the model from releasing an inactive plan.
            readings = plan_readings[literal]
            plan = next(iter(readings)) if len(readings) == 1 and not plan_superseded else None
            plans[location] = plan[0] if plan else None
            if plan and plan[1]:
                direct[location] = (*direct.get(location, ()),
                                    ("project.expected_output", plan[0], "planned", visible.text.strip()))
    return identities, plans, direct, record_readings


def source_records(parts, source, readings):
    """Number linked claims in source order and withhold conflicting versions of the same record."""
    groups = defaultdict(list)
    anchored = {}
    previous_award = None
    for index, part in enumerate(parts):
        found = readings.get((part.turn, part.text), ())
        if part.external or len(found) != 1 or len(part.text) > MAX_QUOTE_CHARS:
            continue
        declaration = next(iter(found))
        if declaration is None:
            continue
        family, fields = declaration
        location = (part.turn, part.start)
        anchored[location] = "award" if family == "award_name" else family
        if family == "award_name":
            if previous_award and adjacent(part, previous_award[0], source):
                previous_award[1].extend((*field, part) for field in fields)
            continue
        if not fields:
            continue
        values = {field: value for field, value, _ in fields}
        if family == "rank":
            period = values.get("academic.rank_period")
            identity = (RANK_PERIOD_ALIASES.get(period, period), values.get("academic.rank_scope"))
        else:
            name = values.get("award.name")
            identity = (values.get("award.time"), name) if name else location
        group = [(*field, part) for field in fields]
        if family == "rank" and "academic.rank_total" in values and not re.search(r"[/／]", part.text):
            if index + 1 >= len(parts) or not adjacent(parts[index + 1], part, source):
                continue
            total_part = parts[index + 1]
            total = RANK_TOTAL.fullmatch(total_part.text.strip())
            if not total or str(int(total["total"])) != values["academic.rank_total"]:
                continue
            anchored[total_part.turn, total_part.start] = "rank"
            group = [(key, value, state, total_part if key == "academic.rank_total" else part)
                     for key, value, state in fields]
        groups[family, identity].append(group)
        if family == "award":
            previous_award = (part, group)

    records, count = [], defaultdict(int)
    for (family, _), versions in groups.items():
        if len({tuple(v[:3] for v in fields) for fields in versions}) != 1:
            continue
        count[family] += 1
        record_id = f"{family}_{count[family]}"
        records.extend(IntakeFact(field=field, value=value, status=status, record_id=record_id,
                                  evidence=[Evidence(turn_id=part.turn, quote=part.text.strip())])
                       for field, value, status, part in versions[0])
    return records, anchored


def decimal_text(value):
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def source_reconciliation(parts, source, identities, direct):
    """Recover explicit singleton values and reconcile competing claims using student turns."""
    found = defaultdict(list)
    preferred = {}
    for p in parts:
        for field, value, status, quote in direct.get((p.turn, p.start), ()):
            found[field].append((p, value))
            if status == "unknown":
                preferred[field, value] = (p, status, quote)
            else:
                preferred.setdefault((field, value), (p, status, quote))
        if p.external or UNKNOWN.search(p.text) or REFUSE.search(p.text):
            continue
        if (source[p.turn][p.end:p.end+1] in ("？", "?") or NEG.search(p.text)
                or re.search(r"是不是|是否|并非|不是|假设|能否|吗$|作废", p.text)):
            continue
        if (identity := identities.get((p.turn, p.start))) is not None:
            field, value = identity
            found[field].append((p, value))
        for field, pattern in SCALAR.items():
            for m in pattern.finditer(p.text):
                try:
                    val=number(m.group(1))
                except (KeyError, ValueError, ArithmeticError):
                    continue
                found[field].append((p,val))
    resolved = {}
    for field, claims in found.items():
        if (claims[-1][1] is None and (unsure := preferred.get((field, None)))
                and unsure[1] == "unknown"):
            p, status, quote = unsure
            resolved[field] = IntakeFact(field=field, record_id="self", value=None, status=status,
                                         evidence=[Evidence(turn_id=p.turn, quote=quote)])
            continue
        if len({v for _,v in claims}) == 1:
            part, value = claims[0]
            match = preferred.get((field, value))
            if field == "research.experience" and value is None and any(not p.external and RESEARCH_HISTORY.search(p.text)
                    and not NO_RESEARCH.fullmatch(p.text.strip()) for p in parts):
                continue
            if field == "project.advisor" and any(p != part and not p.external and re.search(ADVISOR, p.text)
                    and not (NO_ADVISOR.fullmatch(p.text.strip()) or NO_ADVISOR_CONTINUATION.fullmatch(p.text.strip()))
                    for p in parts):
                continue
            if field == "project.advisor" and value is not None and any(
                    not p.external and (WITHDRAWAL.search(p.text) or re.search(r"拒绝|答应|同意了|另请|改请", p.text))
                    for p in parts):
                continue
            if match or field == "identity.major":
                part, status, quote = match or (part, "stated", part.text.strip())
                if isinstance(value, Decimal):
                    value = decimal_text(value)
                resolved[field] = IntakeFact(field=field, record_id="self", value=value,
                    status=status,
                    evidence=[Evidence(turn_id=part.turn, quote=quote)])
            continue
        if field == "project.expected_output":
            # Distinct deliverables cannot safely overwrite each other in this singleton.
            resolved[field] = None
            continue
        if any(len(q.text) > MAX_QUOTE_CHARS for q,_ in claims):
            resolved[field] = None
            continue
        # Link only an immediate, unambiguous correction cue to this claim.
        p, latest = claims[-1]
        prior = [q for q in parts if q.turn == p.turn and q.end <= p.start]
        start = p.start
        cue = CORRECT.search(p.text)
        while prior and re.fullmatch(r"(?:我|刚才|刚刚|刚|前面|刚才我|前一句|上次|一下|了|说错|更正|纠正|改口)+",prior[-1].text):
            previous = prior.pop()
            cue = cue or CORRECT.search(previous.text)
            start = previous.start
        # A qualifier can precede a comma ("上学期，我的绩点是…").
        scopes = [SENTENCE_BREAK.split(source[q.turn][:q.end])[-1] for q,_ in claims]
        periods = {m.group() for scope in scopes for m in PERIOD.finditer(scope)}
        project_labels = {m.group(m.lastindex) for scope in scopes for m in PROJECT_LABEL.finditer(scope)}
        if len(periods) > 1 or (field.startswith("project.") and
                (len(project_labels) > 1 or any(OTHER_PROJECT.search(scope) for scope in scopes))):
            resolved[field] = None
            continue
        if cue:
            quote = source[p.turn][start:p.end]
            if field == "project.name" and TITLE_ERROR.fullmatch(p.text.strip()):
                quote = direct[p.turn, p.start][0][3]
            if len(quote) > MAX_QUOTE_CHARS:
                resolved[field] = None
                continue
            value = format(latest,"f") if isinstance(latest, Decimal) else latest
            _, status, _ = preferred.get((field, latest), (p, "approximate" if APPROX.search(p.text) else "stated", quote))
            resolved[field] = IntakeFact(field=field,record_id="self",value=value,
                status=status, evidence=[{"turn_id":p.turn,"quote":quote}])
            continue
        if periods:
            resolved[field] = None
            continue
        unique = {}
        for q,v in claims:
            unique.setdefault(v,{"turn_id":q.turn,"quote":q.text})
        if 2 <= len(unique) <= 8 and len({(e["turn_id"],e["quote"]) for e in unique.values()}) == len(unique):
            resolved[field] = IntakeFact(field=field,record_id="self",value=None,status="conflict",
                                          evidence=list(unique.values()))
        else:
            resolved[field] = None
    return resolved


def declared_fact(fact, source, parts, identities):
    """Only relabel when the cited clause itself supplies the field and its value or denial."""
    if len(fact.evidence) != 1:
        return None
    evidence = fact.evidence[0]
    contexts = source_parts(evidence, source, parts)
    if len(contexts) != 1 or contexts[0].external:
        return None
    part = contexts[0]
    identity = identities.get((part.turn, part.start))
    if identity and fact.status == "stated" and fact.value == identity[1] and fact.value in evidence.quote:
        field, value = identity
        status = "stated"
    elif (fact.field in {"research.experience", "project.advisor"} and fact.status in {"unknown", "negated"}
          and NO_ADVISOR.fullmatch(part.text.strip()) and NO_ADVISOR.fullmatch(evidence.quote.strip().rstrip("。！!"))
          and (not part.start or source[part.turn][part.start-1] in "。！？!?；;\n")
          and source[part.turn][part.end:part.end+1] not in ("?", "？")
          and not any(other != part and not other.external and re.search(r"导师|指导老师", other.text)
                      and not NO_ADVISOR.fullmatch(other.text.strip()) for other in parts)):
        field, value, status = "project.advisor", None, "negated"
    else:
        return None
    return IntakeFact(field=field, value=value, status=status, record_id="self",
                      evidence=[Evidence(turn_id=part.turn, quote=part.text.strip())])


def parse_fact(item, source, parts, plans):
    field = item["field"]
    if (field in SCALAR_SUBJECT and "value" in item and item["value"] is None
            and item.get("status") in {"stated", "approximate"} and item.get("record_id") == "self"
            and isinstance(item.get("evidence"), list) and len(item["evidence"]) == 1):
        evidence = Evidence.model_validate(item["evidence"][0])
        contexts = source_parts(evidence, source, parts)
        if len(contexts) == 1 and not contexts[0].external and assertion_context(contexts[0], source):
            clause = contexts[0].text.strip()
            value = current_scalar(clause, field)
            if value is not None and clause in evidence.quote:
                item = {**item, "value": decimal_text(value),
                        "status": "approximate" if APPROX.search(clause) else "stated"}
    # Relabel only an explicitly proposed deliverable supported by a literal
    # creation clause. A plan to conduct an activity need not name any artifact.
    if (item["field"] in {"project.name", "project.stage", "project.expected_output"}
            and item.get("status") in ("planned", "stated") and item.get("record_id") == "self"
            and isinstance(item.get("evidence"), list) and len(item["evidence"]) == 1):
        evidence = Evidence.model_validate(item["evidence"][0])
        contexts = source_parts(evidence, source, parts)
        matches = [(p, value) for p in contexts if (value := plans.get((p.turn, p.start)))
                   and p.text.strip() in evidence.quote]
        if len(matches) == 1 and not any(p.external for p in contexts):
            part, value = matches[0]
            proposed = item.get("value")
            missing_plan = proposed is None and item.get("status") == "planned"
            quoted_value = isinstance(proposed, str) and proposed.strip() and proposed in value
            if missing_plan or quoted_value:
                if item["field"] == "project.expected_output" and item["status"] == "planned" and proposed == value:
                    return IntakeFact.model_validate(item)
                item = {**item, "field": "project.expected_output", "status": "planned", "value": value,
                        "evidence": [{"turn_id": part.turn, "quote": part.text.strip()}]}
    return IntakeFact.model_validate(item)


def parse_proposal(raw, source, parts, identities, plans, reconciled, record_anchors):
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("facts"), list) or len(data["facts"]) > MAX_FACTS:
        raise ValueError("invalid candidate envelope")
    envelope = IntakeCandidate.model_validate({**data, "facts": []})
    normalized = {}
    blocked = set()
    events = []
    for item in data["facts"]:
        if not isinstance(item, dict) or not isinstance(item.get("field"), str) or item["field"] not in FIELDS:
            raise ValueError("cannot identify the affected field")
        try:
            fact = parse_fact(item, source, parts, plans)
        except ValidationError:
            # An invalid claim can contradict a valid-looking sibling. Withhold
            # the entire field, retaining only independently checked other fields.
            blocked.add(item["field"])
            events.append(f"{item['field']}/invalid_claim")
            continue
        # Source-linked records are numbered independently of the model. Discard
        # covered proposals before a reused model ID can block both records.
        if fact.field.startswith(("award.", "academic.rank")):
            family = "award" if fact.field.startswith("award.") else "rank"
            contexts = [source_parts(e, source, parts) for e in fact.evidence]
            if all(context and all(record_anchors.get((p.turn, p.start)) == family for p in context)
                   for context in contexts):
                events.append(f"{fact.field}/covered_by_source_record")
                continue
        if fact.field == "project.expected_output" and (fact.field, fact.status, fact.value) != (
                item["field"], item.get("status"), item.get("value")):
            events.append(f"{item['field']}/source_planned_artifact")
        declared = declared_fact(fact, source, parts, identities)
        if declared is not None:
            if fact != declared:
                events.append(f"{fact.field}/source_declares_{declared.field}")
            fact = declared
        key = (fact.field, fact.record_id)
        if key in normalized and normalized[key] != fact:
            resolved = reconciled.get(fact.field)
            if fact.record_id == "self" and resolved is not None:
                fact = resolved
            else:
                blocked.add(fact.field)
                events.append(f"{fact.field}/ambiguous_duplicate")
        normalized[key] = fact
    facts = [f for f in normalized.values() if f.field not in blocked]
    return envelope.model_copy(update={"facts": facts}), blocked, events


def inspect_candidate(raw, turns, original_turns=None):
    source = {t["turn_id"]:t["content"] for t in turns if t["role"]=="user"}
    parts = clauses(turns)
    identities, plans, direct, record_readings = source_declarations(
        turns if original_turns is None else original_turns, parts, source)
    reconciled = source_reconciliation(parts, source, identities, direct)
    records, record_anchors = source_records(parts, source, record_readings)
    record_ids = {(fact.record_id.split("_", 1)[0], fact.record_id) for fact in records}
    try:
        parsed, invalid_fields, events = parse_proposal(raw, source, parts, identities, plans, reconciled, record_anchors)
    except (ValueError, TypeError, RecursionError):
        return {"decision":"needs_manual_review","candidate":None,"events":["invalid_response"]}
    allowed = financial_scope(parts)
    refused = set()
    refusals = {}
    for p in parts:
        if p.external or not REFUSE.search(p.text):
            continue
        fields = {k for k,(label,_) in FIELDS.items() if label in p.text}
        fields.update(k for k, marker in REFUSAL_MARKERS.items() if marker.search(p.text))
        if "academic.gpa_scale" in fields and "绩点" not in p.text.replace("绩点满分", ""):
            fields.discard("academic.gpa")
        refused.update(fields)
        if (len(fields) == 1 and SELF_REFUSAL.search(p.text) and not contains_disclosed_number(p.text)
                and len(p.text) <= MAX_QUOTE_CHARS and source[p.turn][p.end:p.end+1] not in ("?", "？")):
            field = next(iter(fields))
            if field in REFUSAL_MARKERS and (allowed or not (field.startswith("financial.") or ECON.search(p.text))):
                refusals[field] = IntakeFact(field=field, record_id="self", status="withheld", value=None,
                                             evidence=[Evidence(turn_id=p.turn, quote=p.text.strip())])
    accepted = {}
    collisions = set()
    for fact in parsed.facts:
        f, why = review_field(fact,source,parts,allowed,refused,identities,plans,record_anchors,record_ids)
        if why:
            events.append(f"{fact.field}/{why}")
            continue
        # When recovering only part of a malformed response, a name occurring
        # in a quote is insufficient to identify it as someone's school or major.
        marker = IDENTITY_EVIDENCE.get(f.field)
        if invalid_fields and marker and not any(marker.search(e.quote) for e in f.evidence):
            events.append(f"{f.field}/missing_identity_context")
            continue
        key = (f.field, f.record_id)
        if key in accepted:
            collisions.add(key)
            events.append(f"{f.field}/duplicate_after_linking")
        accepted[key] = f
        if (f.status,f.record_id)!=(fact.status,fact.record_id):
            events.append(f"{f.field}/normalized_state_or_link")
    for key in collisions:
        accepted.pop(key)
    for field, conflict in reconciled.items():
        if field in refused:
            continue
        if field in invalid_fields and (conflict is None or conflict.status not in {"conflict", "unknown"}):
            continue
        existing = accepted.get((field, "self"))
        if existing is not None and conflict is not None:
            # Recognizing just one of two cited claims cannot settle a disagreement.
            if (existing.status == "conflict" and conflict.status not in {"conflict", "withheld"}
                    and not any(CORRECT.search(e.quote) for e in conflict.evidence)):
                continue
            # Keep a longer verified explanation for an unknown value.
            if (existing.status == conflict.status == "unknown" and len(existing.evidence) == 1
                    and existing.evidence[0].turn_id == conflict.evidence[0].turn_id
                    and conflict.evidence[0].quote in existing.evidence[0].quote):
                continue
        accepted.pop((field,"self"),None)
        if conflict is not None and (allowed or (not field.startswith("financial.")
                and not any(ECON.search(e.quote) for e in conflict.evidence))):
            accepted[field,"self"] = conflict
            invalid_fields.discard(field)
            events.append(f"{field}/source_{conflict.status}")
        else:
            events.append(f"{field}/ambiguous_period_or_scope")
    for fact in records:
        if (fact.field not in refused and fact.field not in invalid_fields
                and (allowed or not any(ECON.search(e.quote) for e in fact.evidence))):
            accepted[fact.field, fact.record_id] = fact
    for field, refusal in refusals.items():
        if (field, "self") not in accepted:
            events.append(f"{field}/source_withheld")
        accepted.setdefault((field, "self"), refusal)
        invalid_fields.discard(field)
    facts = list(accepted.values())
    blocked = refused | {f.field for f in facts if f.status=="withheld"}
    qs = [f.field for st in ("conflict","unknown") for f in facts if f.status==st]
    by_field = {f.field:f for f in facts}
    if "academic.gpa" in by_field and by_field["academic.gpa"].status in {"stated","approximate"} and "academic.gpa_scale" not in by_field:
        qs.append("academic.gpa_scale")
    if "application.type" in by_field and by_field["application.type"].value=="大创" and "application.track" not in by_field:
        qs.append("application.track")
    qs = list(dict.fromkeys(q for q in qs if q not in blocked and (allowed or not q.startswith("financial."))))[:3]
    if qs != parsed.follow_up_fields:
        events.append("recomputed_follow_up")
    if len(facts) > MAX_FACTS or (invalid_fields and not facts):
        return {"decision":"needs_manual_review","candidate":None,"events":events}
    candidate = IntakeCandidate(schema_version="student-intake-v1",facts=facts,follow_up_fields=qs)
    decision = "partial_review" if invalid_fields else "pending_student_confirmation"
    return {"decision":decision,"candidate":candidate.model_dump(),"events":events}
