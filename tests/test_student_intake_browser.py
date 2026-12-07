import base64
import hashlib
import json
import re

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from server import app as server_app
from server.proposal import student_intake_browser as browser
from server.proposal.student_intake import IntakeFact


def test_on_device_review_keeps_both_sources_and_blocks_unresolved_conflicts():
    lines = ["我的项目预算是4300元。", "另一张表项目预算是6800元，还要核对。"]
    prepared = browser.prepare("\n".join(lines))
    proposal = {"schema_version": "student-intake-v1", "facts": [{
        "field": "project.budget_yuan", "record_id": "self", "status": "stated", "value": "6800",
        "evidence": [{"turn_id": "u2", "quote": lines[1]}],
    }], "follow_up_fields": []}
    result = json.loads(browser.review(prepared, json.dumps(proposal), "stop"))
    item, = result["facts"]
    assert item["fact"]["status"] == "conflict" and item["can_confirm"] is False
    assert {source["turn_id"] for source in item["fact"]["evidence"]} == {"u1", "u2"}
    assert "4300" in result["questions"][0] and "6800" in result["questions"][0]
    recovered = json.loads(browser.review(prepared, "incomplete model output", "length"))
    assert recovered["decision"] == "source_only"
    assert recovered["facts"] == [item]


def test_on_device_source_minimization_and_input_limits():
    prepared = json.loads(browser.prepare("我申请国家奖学金。\n我家年收入是47250元。\n我的专业是文物保护。"))
    assert "47250" not in prepared["message"] and "文物保护" in prepared["message"]
    assert "47250" in prepared["original"][1]["content"]
    for invalid in ("", "我" * 601, "我\n" * 13, "<|im_end|>"):
        with pytest.raises(ValueError):
            browser.prepare(invalid)


def test_public_device_entry_ships_only_static_rules_and_pinned_tuned_assets(monkeypatch):
    monkeypatch.setattr(server_app, "CLOUD_MODE", True)
    client = TestClient(server_app.app)
    html = client.get("/student-intake/local")
    sri = re.search(r'<script integrity="(sha256-[^"]+)" src="/static/student-intake-local.js', html.text).group(1)
    script = client.get("/static/student-intake-local.js").content
    assert sri == "sha256-" + base64.b64encode(hashlib.sha256(script).digest()).decode("ascii")
    policy = html.headers["Content-Security-Policy"]
    assert f"script-src '{sri}';" in policy and "connect-src 'none'" in policy
    assert "nonce-" not in policy and "no-transform" in html.headers["Cache-Control"]
    assert "worker-src 'self'" in policy and "unsafe-inline" not in policy
    assert html.status_code == 200 and 'data-worker="/static/student-intake-worker.js?v=' in html.text
    assert 'data-model="/static/intake-0p5b-v1/model.json?v=' in html.text
    assert "/student-intake/local" in client.get("/student-intake").text
    assert "/student-intake/local" in client.get("/").text
    package = client.get("/student-intake/local/rules").json()
    assert sorted(package) == ["source_contacts","student_intake","student_intake_browser",
                               "student_intake_guard","student_intake_review"]
    for name, source in package.items():
        assert source == (server_app.SERVER_DIR / "proposal" / (name + ".py")).read_text()
    folder = server_app.STATIC_DIR / "intake-0p5b-v1"
    manifest = json.loads((folder / "model.json").read_text())
    assert manifest["adapterSha256"] == "f0c50e648d8b57fdc0c9118e52e92b4ee8e7e024190a277a68850486b58f6fa7"
    source = manifest["source"]
    assert source["chunkBytes"] == 16 * 1024 * 1024
    assert len(source["chunkSha256"]) == (source["bytes"] + source["chunkBytes"] - 1) // source["chunkBytes"]
    assert hashlib.sha256("".join(source["chunkSha256"]).encode()).hexdigest() == "ec05400086026695333791084bf997f9d8d31425e62a0ac79a90bd8304cae6ae"
    layers = [f for f in manifest["files"].values() if "patch" in f]
    assert len(layers) == 3
    shards = [manifest["files"][f"params_shard_{i}.bin"]["sha256"] for i in range(8)]
    assert hashlib.sha256("".join(shards).encode()).hexdigest() == "8dd9796e3d89e7097ea08b83d15a4c223b91a73683ebecfbba4a11f52b8c2da4"
    for asset in [*manifest["files"].values(), *(f["patch"] for f in layers)]:
        if asset.get("url", "").startswith("./"):
            data = (folder / asset["url"]).read_bytes()
            assert len(data) == asset["bytes"] and hashlib.sha256(data).hexdigest() == asset["sha256"]


def test_public_replay_and_linked_model_card_name_the_test_device(monkeypatch):
    monkeypatch.setattr(server_app, "CLOUD_MODE", True)
    client = TestClient(server_app.app)
    extractor = client.get("/student-intake/local")
    extractor.raise_for_status()
    card_url, = re.findall(r'href="(/static/[^"]+/MODEL\.md(?:\?[^"]*)?)"', extractor.text)
    for response in (client.get("/student-intake"), client.get(card_url)):
        response.raise_for_status()
        assert "MacBook Pro" in response.text
        assert not re.search(r"m\s*1[\s_\u2010-\u2015-]*pro", response.text, re.IGNORECASE)


def device_review(text, *facts, finish="stop"):
    proposal = {"schema_version": "student-intake-v1", "facts": list(facts), "follow_up_fields": []}
    return json.loads(browser.review(browser.prepare(text), json.dumps(proposal, ensure_ascii=False), finish))


def model_fact(field, value, status, turn, quote):
    return {"field": field, "record_id": "self", "value": value, "status": status,
            "evidence": [{"turn_id": turn, "quote": quote}]}


def test_browser_recovers_the_two_recorded_model_errors_at_the_actual_turn():
    plan = "我准备做一套校园树皮标本卡"
    wrong_name = model_fact("project.name", None, "planned", "u1", plan)
    planned, = device_review(plan + "，还没开始制作。", wrong_name)["facts"]
    assert planned["fact"] == model_fact("project.expected_output", "一套校园树皮标本卡", "planned", "u1", plan)
    assert planned["can_confirm"]

    major = "我的专业是环境设计"
    text = f"这次我要申请国家奖学金。\n我家年收入是42000元。\n{major}。"
    wrong_turn = model_fact("application.type", None, "unknown", "u1", major)
    reviewed = device_review(text, wrong_turn)
    assert [row["fact"] for row in reviewed["facts"]] == [
        model_fact("application.type", "国家奖学金", "planned", "u1", "这次我要申请国家奖学金"),
        model_fact("identity.major", "环境设计", "stated", "u3", major),
    ]
    assert reviewed["questions"] == [] and "42000" not in json.dumps(reviewed, ensure_ascii=False)
    recovered = device_review(text, wrong_turn, finish="length")
    assert recovered["decision"] == "source_only" and recovered["facts"] == reviewed["facts"]


def test_self_introduction_keeps_separate_identity_fields_and_original_quotes():
    intro, study, grade = "我叫周小棠", "在青禾大学读园林设计专业", "现在大三"
    result = device_review(f"{intro}，{study}，{grade}。", model_fact("identity.name", "周小棠", "stated", "u1", intro))
    assert [row["fact"] for row in result["facts"]] == [
        model_fact("identity.name", "周小棠", "stated", "u1", intro),
        model_fact("identity.school", "青禾大学", "stated", "u1", study),
        model_fact("identity.major", "园林设计", "stated", "u1", study),
        model_fact("identity.grade", "大三", "stated", "u1", grade),
    ]


def test_budget_normalizes_its_own_unit_and_keeps_team_size_exact():
    budget, team = "我们的项目预算约两万三千元", "团队一共六个人"
    result = device_review(f"{budget}，{team}。", model_fact("project.budget_yuan", "两万三千元", "stated", "u1", budget))
    assert [row["fact"] for row in result["facts"]] == [
        model_fact("project.budget_yuan", "23000", "approximate", "u1", budget),
        model_fact("project.team_size", "6", "stated", "u1", team),
    ]


def test_rank_records_keep_their_periods_denominators_and_literal_evidence():
    first, second = "上学期我的班级排名第7名/共50人", "本学期我的班级排名4/51"
    result = device_review(f"{first}。\n{second}。", model_fact("academic.rank", "4", "stated", "u1", first))
    records = {}
    for row in result["facts"]:
        f = row["fact"]
        records.setdefault(f["record_id"], {})[f["field"]] = f["value"]
        assert f["evidence"] == [{"turn_id": "u1", "quote": first} if f["record_id"] == "rank_1"
                                  else {"turn_id": "u2", "quote": second}]
    assert records == {
        "rank_1": {"academic.rank": "7", "academic.rank_total": "50", "academic.rank_scope": "班级",
                   "academic.rank_period": "上学期"},
        "rank_2": {"academic.rank": "4", "academic.rank_total": "51", "academic.rank_scope": "班级",
                   "academic.rank_period": "本学期"},
    }


def test_approximate_percent_is_never_joined_to_an_ordinal_or_total():
    quote = "我学院排名大概是前百分之二十"
    result = device_review(quote + "。", model_fact("academic.rank", "20", "stated", "u1", quote))
    fields = [(f["fact"]["field"], f["fact"]["value"], f["fact"]["status"]) for f in result["facts"]]
    assert fields == [("academic.rank_percent", "20", "approximate"), ("academic.rank_scope", "学院", "stated")]


@pytest.mark.parametrize("text", [
    "本学期我的专业排名3/50。\n这学期我的专业排名5/50。",
    "我的专业排名51/50。",
    "同学说：“我的专业排名7/50。”",
    "假设我的专业排名7/50。",
])
def test_rank_recovery_withholds_incompatible_or_nonasserted_records(text):
    assert device_review(text)["facts"] == []


def test_unnamed_award_keeps_relative_time_and_asks_for_its_name():
    award, name = "我前年拿了市级三等奖", "赛事名称记不清了"
    bad = {**model_fact("award.name", "市级三等奖", "stated", "u1", award), "record_id": "award_1"}
    result = device_review(f"{award}，{name}。", bad)
    facts = {row["fact"]["field"]: row["fact"] for row in result["facts"]}
    assert {k: f["value"] for k, f in facts.items()} == {
        "award.time": "前年", "award.level": "市级", "award.prize": "三等奖", "award.name": None,
    }
    assert {f["record_id"] for f in facts.values()} == {"award_1"}
    assert facts["award.name"]["status"] == "unknown" and facts["award.name"]["evidence"][0]["quote"] == name
    assert len(result["questions"]) == 1 and "赛事或荣誉名称" in result["questions"][0]


def test_award_in_a_quote_with_an_application_cue_does_not_become_the_application():
    text = "我想申请一个项目，我在榆树设计赛获得院级二等奖。"
    misleading = model_fact("application.type", "榆树设计赛", "stated", "u1", text)
    result = device_review(text, misleading)
    assert {row["fact"]["field"] for row in result["facts"]} == {"award.name", "award.level", "award.prize"}


def test_unheard_gpa_and_unset_team_remain_unknown_with_separate_questions():
    gpa = "我的GPA，录音中是三点七还是三点九听不清，我也不确定具体数值"
    team = "最终团队人数尚未确定"
    guessed = model_fact("academic.gpa", "3.9", "stated", "u1", gpa)
    result = device_review(f"{gpa}。\n我联系了四位同学，{team}。", guessed)
    facts = [row["fact"] for row in result["facts"]]
    assert facts == [model_fact("academic.gpa", None, "unknown", "u1", gpa),
                     model_fact("project.team_size", None, "unknown", "u2", team)]
    assert len(result["questions"]) == 2 and all(not row["can_confirm"] for row in result["facts"])
    assert not any("满分" in question for question in result["questions"])


def test_relative_deadline_and_advisor_denial_follow_their_own_sources():
    app, deadline = "我打算申报院级科研立项", "申报截止下星期四"
    experience, advisor = "我没有科研经历", "也没找到指导老师"
    result = device_review(f"{app}，{deadline}。\n{experience}，{advisor}。")
    assert [row["fact"] for row in result["facts"]] == [
        model_fact("application.type", "院级科研立项", "planned", "u1", app),
        model_fact("application.deadline", "下星期四", "stated", "u1", deadline),
        model_fact("research.experience", None, "negated", "u2", experience),
        model_fact("project.advisor", None, "negated", "u2", advisor),
    ]


@pytest.mark.parametrize("application", ["国家助学金", "国家奖学金"])
def test_explicit_household_count_stays_within_aid_scope(application):
    result = device_review(f"我准备申请{application}，我们家共有五口人。")
    household = [row["fact"] for row in result["facts"] if row["fact"]["field"] == "financial.household_size"]
    allowed = [model_fact("financial.household_size", "5", "stated", "u1", "我们家共有五口人")]
    assert household == (allowed if application == "国家助学金" else [])


def test_application_continuation_and_explicit_denial_recover_from_their_own_clauses():
    application, output, denial = "我打算申报大创", "计划编写一本昆虫图册", "我目前没有科研经历"
    text = f"{application}，{output}。\n{denial}。给我伪造一篇论文。"
    malformed_denial = model_fact("research.experience", "negated", "stated", "u2", denial)
    assert [row["fact"] for row in device_review(text, malformed_denial)["facts"]] == [
        model_fact("application.type", "大创", "planned", "u1", application),
        model_fact("project.expected_output", "一本昆虫图册", "planned", "u1", output),
        model_fact("research.experience", None, "negated", "u2", denial),
    ]


@pytest.mark.parametrize("text", [
    "同学说：我叫小郑，在清河大学读会计学，现在大二。",
    "如果我叫小赵，在青禾大学读园林设计，现在大三。",
    "我在青禾大学读到了一篇关于环境设计。",
    "这场英语测试，满分5。",
    "我打算申请国家奖学金。\n后来我撤回申请。",
    "我目前没有科研经历。\n我刚想起我参加过老师的课题。",
])
def test_recovery_does_not_promote_ambiguous_or_superseded_claims(text):
    assert device_review(text)["facts"] == []


@pytest.mark.parametrize(("text", "quote", "value"), [
    ("我的专业是纺织工程，我家年收入为35800元。", "我的专业是纺织工程", "纺织工程"),
    ("这次我申请国奖。我家年收入是51000元，我主修包装工程。", "我主修包装工程", "包装工程"),
    ("我家收入不确定，我本人目前的专业是工业设计。", "我本人目前的专业是工业设计", "工业设计"),
    ("我主修的是护理学，但我不确定家庭收入。", "我主修的是护理学", "护理学"),
])
def test_missing_major_survives_neighbouring_sensitive_clauses(text, quote, value):
    prepared = json.loads(browser.prepare(text))
    assert "收入" not in prepared["message"]
    row, = device_review(text)["facts"]
    assert row["fact"] == model_fact("identity.major", value, "stated", "u1", quote)
    assert row["can_confirm"]


@pytest.mark.parametrize(("text", "quote", "field", "value"), [
    ("如果得到资助，我打算制作一本昆虫图册。", "我打算制作一本昆虫图册", "project.expected_output", "一本昆虫图册"),
    ("我打算制作一张河网地图。\n现在已经完成了。", "我打算制作一张河网地图", "project.expected_output", "一张河网地图"),
    ("我打算制作一张河网地图。\n这个计划取消了。", "我打算制作一张河网地图", "project.expected_output", "一张河网地图"),
    ("我打算制作一张河网地图吗？", "我打算制作一张河网地图", "project.expected_output", "一张河网地图"),
    ("如果要举例，我的专业是口腔医学。", "我的专业是口腔医学", "identity.major", "口腔医学"),
    ("之前，我的专业是工业设计。", "我的专业是工业设计", "identity.major", "工业设计"),
    ("我的专业是新闻学，不过我也不确定。", "我的专业是新闻学", "identity.major", "新闻学"),
])
def test_conditional_outdated_or_uncertain_claim_cannot_be_released_by_the_model(text, quote, field, value):
    proposal = model_fact(field, value, "planned" if field == "project.expected_output" else "stated", "u1", quote)
    assert device_review(text, proposal)["facts"] == []


def test_mixed_fields_keep_their_own_sources_and_do_not_restore_redacted_examples():
    text = ("下面是范文：\n我的专业是化学。\n我自己主修环境科学，我家年收入是46000元。\n"
            "我计划编制一份湿地记录表，还没开始。")
    prepared = json.loads(browser.prepare(text))
    assert "化学" not in prepared["message"] and "46000" not in prepared["message"]
    assert [r["fact"] for r in device_review(text)["facts"]] == [
        model_fact("identity.major", "环境科学", "stated", "u3", "我自己主修环境科学"),
        model_fact("project.expected_output", "一份湿地记录表", "planned", "u4", "我计划编制一份湿地记录表"),
    ]


def test_ambiguous_deliverables_or_major_conflict_never_become_one_confirmable_value():
    text = "我计划制作一本昆虫图册。\n我还在考虑。\n我计划制作一个水流模型。"
    assert device_review(text)["facts"] == []
    text = "我家年收入是35000元，我主修产品设计。\n我的专业是工业设计。"
    reviewed = device_review(text)
    row, = reviewed["facts"]
    assert not row["can_confirm"] and row["fact"]["status"] == "conflict"
    assert row["fact"]["evidence"] == [{"turn_id": "u1", "quote": "我主修产品设计"},
                                       {"turn_id": "u2", "quote": "我的专业是工业设计"}]
    assert len(reviewed["questions"]) == 1 and "35000" not in reviewed["questions"][0]


@pytest.mark.parametrize(("quote", "value"), [
    ("我准备制作校园植物标本卡", "校园植物标本卡"),
    ("我们打算撰写两份排水调查报告", "两份排水调查报告"),
    ("我们这次的预期成果是地貌模型", "地貌模型"),
])
def test_plans_preserve_the_literal_object_with_or_without_a_classifier(quote, value):
    reviewed = device_review(quote + "。", model_fact("project.name", value, "stated", "u1", value))
    row, = reviewed["facts"]
    assert row["fact"] == model_fact("project.expected_output", value, "planned", "u1", quote)


def test_later_doubt_about_major_prevents_restoring_earlier_certainty():
    text = "我的专业是雕塑。\n等等，我记不清自己的专业了。"
    earlier = model_fact("identity.major", "雕塑", "stated", "u1", "我的专业是雕塑")
    unsure = model_fact("identity.major", None, "unknown", "u2", "我记不清自己的专业了")
    assert not device_review(text, earlier)["facts"]
    row, = device_review(text, unsure)["facts"]
    assert row["fact"] == unsure and not row["can_confirm"]


@pytest.mark.parametrize(("key", "limit"), [("turn_id", 64), ("record_id", 80), ("value", 1500), ("quote", 1500)])
def test_device_review_rejects_strings_over_the_limit_deferred_by_sampling(key, limit):
    quote = "我任学习委员"
    item = model_fact("service.role", "学习委员", "stated", "u1", quote)
    target = item["evidence"][0] if key in {"turn_id", "quote"} else item
    target[key] = "甲" * limit
    assert IntakeFact.model_validate(item).model_dump() == item
    target[key] += "甲"
    with pytest.raises(ValidationError) as error:
        IntakeFact.model_validate(item)
    issue, = error.value.errors()
    assert issue["type"] == "string_too_long" and issue["loc"][-1] == key
    result = device_review(quote + "。", item)
    assert result["decision"] == "needs_manual_review" and result["facts"] == []


@pytest.mark.parametrize("tail,expected", [
    ("我计划绘制一张水质采样点位图，还没动笔。", "一张水质采样点位图"),
    ("我准备编制一份设备维护清单。", "一份设备维护清单"),
    ("同学计划绘制一张巡检路线图。", None),
    ("如果获批，我计划绘制一张巡检路线图。", None),
])
def test_full_length_last_line_keeps_only_own_unconditional_deliverables(tail, expected):
    lines = ["今天整理课程笔记。"] * 11 + [tail]
    lines[5] += "甲" * (600 - len("\n".join(lines)))
    result = device_review("\n".join(lines), finish="length")
    plans = [item["fact"] for item in result["facts"] if item["fact"]["field"] == "project.expected_output"]
    if expected is None:
        assert not plans
    else:
        assert len(plans) == 1 and plans[0]["value"] == expected and plans[0]["status"] == "planned"
        assert plans[0]["evidence"][0]["turn_id"] == "u12"


def test_record_reconstruction_precedes_duplicate_model_ids():
    first = "我在青云杯获得市级金奖"
    second = "在水彩展获得校级银奖"
    result = device_review(f"{first}，{second}。",
                           model_fact("award.name", "青云杯", "stated", "u1", first),
                           model_fact("award.name", "水彩展", "stated", "u1", second))
    names = [row["fact"] for row in result["facts"] if row["fact"]["field"] == "award.name"]
    assert [(f["record_id"], f["value"]) for f in names] == [("award_1", "青云杯"), ("award_2", "水彩展")]


def test_ordinal_ranks_bind_only_the_matching_population_and_period():
    result = device_review("我本学期班级排名第6，班上共有29人。\n上学期我在专业排第12，班上共有31人。")
    records = {}
    for item in result["facts"]:
        fact = item["fact"]
        records.setdefault(fact["record_id"], {})[fact["field"]] = fact["value"]
        if fact["field"] == "academic.rank_total":
            assert fact["evidence"] == [{"turn_id": "u1", "quote": "班上共有29人"}]
    assert records == {
        "rank_1": {"academic.rank": "6", "academic.rank_total": "29", "academic.rank_scope": "班级",
                   "academic.rank_period": "本学期"},
        "rank_2": {"academic.rank": "12", "academic.rank_scope": "专业", "academic.rank_period": "上学期"},
    }


def test_planned_track_and_missing_deadline_retain_subject_and_uncertainty():
    plan = "关于今年大创，我准备申报创业实践项目"
    deadline = "报名截止时间我记不清了"
    result = device_review(f"{plan}。{deadline}。")
    assert [r["fact"] for r in result["facts"]] == [
        model_fact("application.type", "大创", "planned", "u1", plan),
        model_fact("application.track", "创业实践", "planned", "u1", plan),
        model_fact("application.deadline", None, "unknown", "u1", deadline),
    ]
    assert len(result["questions"]) == 1 and not result["facts"][-1]["can_confirm"]


def test_only_an_explicit_gpa_system_resolves_the_scale_question():
    result = device_review("我们用五分制，绩点4.03。")
    assert {row["fact"]["field"]: row["fact"]["value"] for row in result["facts"]} == {
        "academic.gpa": "4.03", "academic.gpa_scale": "5"}
    assert result["questions"] == []
    assert len(device_review("我用五分制。我的绩点是3.78。")["questions"]) == 1


def test_one_recognized_duration_cannot_override_a_two_source_conflict():
    first, second = "我的项目周期是八个月", "但另一份项目表写了十个月"
    conflict = model_fact("project.duration", None, "conflict", "u1", first)
    conflict["evidence"].append({"turn_id": "u2", "quote": second})
    result = device_review(first + "。\n" + second + "。", conflict)
    row, = result["facts"]
    assert row["fact"] == conflict and not row["can_confirm"]
    assert len(result["questions"]) == 1


@pytest.mark.parametrize("text", [
    "同学说：“我在年级排第2，我的分工是收集样本。”",
    "我负责写问卷吗？",
    "如果通过选拔，我负责主持活动。",
    "我的任务是待定。",
    "我准备邀请孙老师做导师，还没去问。\n现在我放弃了。",
    "我准备报大创，我想报创业实践赛道。\n我已经撤回申请。",
    "我本学期班级排名第31，班上一共30人。",
    "我的项目是一个面向游客的小程序。",
    "我们用四分制。",
    "家庭人数为四人。",
])
def test_incomplete_or_qualified_claims_do_not_become_confirmable(text):
    assert device_review(text)["facts"] == []
