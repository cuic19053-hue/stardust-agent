package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import java.util.Locale;
import java.util.Set;

final class MaterialSkills {
    static final String INNOVATION = "innovation-research";
    static final Set<String> PERSONAL = Set.of(
        "motivation-scholarship", "university-scholarship", "enterprise-scholarship",
        "single-scholarship", "grant-application", "outstanding-student", "outstanding-graduate",
        "outstanding-cadre", "civilized-student", "class-collective", "youth-league-application",
        "graduate-recommendation", "selected-graduate", "major-transfer", "military-enlistment",
        "csc-scholarship", "exchange-program", "outstanding-thesis", "national-scholarship",
        "summary-report", "youth-league-conversion");
    private static final Set<String> OTHERS = Set.of(
        "national-project-eval", "innovation-research", "entrepreneurship-training",
        "entrepreneurship-practice", "university-research", "college-research", "challenge-cup",
        "internet-plus", "social-survey", "volunteer-teaching", "policy-lecture", "tech-service",
        "western-plan", "internet-plus-red-tour");

    private MaterialSkills() {}

    static String registered(JsonNode state) {
        CloudTasksInput.require(state.isObject());
        JsonNode id = state.path("skill_id");
        if (id.isMissingNode()) return INNOVATION;
        CloudTasksInput.require(id.isTextual());
        String skill = id.textValue().strip().replace('_', '-').toLowerCase(Locale.ROOT);
        CloudTasksInput.require(PERSONAL.contains(skill) || OTHERS.contains(skill));
        return skill;
    }
}
