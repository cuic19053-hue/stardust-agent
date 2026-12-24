"""Text citations retain their original file locations when blank lines are omitted."""
import pytest

from server.proposal.documents import extract_file


DEADLINE = "截止日期：2026年12月20日"


@pytest.mark.parametrize("filename", ["notice.txt", "notice.md"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize(
    ("source_lines", "expected_pages", "expected_text"),
    [
        (
            ["项目通知", DEADLINE],
            [("行 1", "项目通知"), ("行 2", DEADLINE)],
            f"[行 1] 项目通知\n[行 2] {DEADLINE}",
        ),
        (
            ["项目通知", "", DEADLINE],
            [("行 1", "项目通知"), ("行 3", DEADLINE)],
            f"[行 1] 项目通知\n[行 3] {DEADLINE}",
        ),
        (
            ["", "项目通知", " \t", "", DEADLINE, ""],
            [("行 2", "项目通知"), ("行 5", DEADLINE)],
            f"[行 2] 项目通知\n[行 5] {DEADLINE}",
        ),
        (
            [" \t", "", ""],
            [],
            "",
        ),
        (
            ["  项目通知  ", "", f"  {DEADLINE}  "],
            [("行 1", "  项目通知  "), ("行 3", f"  {DEADLINE}  ")],
            f"[行 1]   项目通知\n[行 3]   {DEADLINE}",
        ),
    ],
    ids=["no-blanks", "middle-blank", "leading-and-whitespace-blanks", "all-blank", "original-spaces"],
)
def test_text_locations_match_original_file_lines(filename, newline, source_lines, expected_pages, expected_text):
    extraction = extract_file(filename, newline.join(source_lines).encode("utf-8"))

    assert extraction.source_pages == expected_pages
    assert extraction.text == expected_text
    assert extraction.status == "ready"
    assert extraction.warning == ""


def test_confirmation_limit_accounts_for_location_labels_without_truncating():
    exact = extract_file("notice.txt", b"A" * 199_994)
    assert len(exact.text) == 200_000 and exact.status == "ready"
    over = extract_file("notice.txt", b"A" * 199_994 + b"Z")
    assert over.text == exact.text + "Z"
    assert over.status == "needs_review" and "200,000" in over.warning
