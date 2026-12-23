from clipforge.pipeline.validator import validate_storyboard_timing
from tests.conftest import make_shots, make_storyboard


def test_validator_green_line() -> None:
    report = validate_storyboard_timing(make_storyboard(audio_duration=3.0), make_shots())
    assert report.green is True
    assert report.lines[0].speed_ratio == 1.0


def test_validator_flags_short_visual() -> None:
    report = validate_storyboard_timing(make_storyboard(audio_duration=6.0), make_shots())
    assert report.green is False
    assert "画面时长不足" in report.lines[0].issues[0].reason
    assert "追加 1 个镜头" in report.lines[0].issues[0].suggestion


def test_validator_flags_missing_and_text_card_shots() -> None:
    shots = make_shots()
    shots[1] = shots[1].model_copy(update={"is_text_card": True})
    storyboard = make_storyboard(shot_ids=["S99", "S02"], audio_duration=3.0)
    report = validate_storyboard_timing(storyboard, shots)
    reasons = "\n".join(issue.reason for issue in report.red_issues)
    assert "绑定镜头不存在" in reasons
    assert "纯文字卡镜头" in reasons


def test_validator_flags_too_short_audio() -> None:
    report = validate_storyboard_timing(make_storyboard(audio_duration=0.8), make_shots())
    assert report.green is False
    assert any("短于" in issue.reason for issue in report.red_issues)
