from clipforge.schemas import (
    Line,
    LineValidation,
    Shot,
    Storyboard,
    ValidationIssue,
    ValidationReport,
)

GREEN_MIN_RATIO = 0.85
GREEN_MAX_RATIO = 1.25
MIN_AUDIO_SECONDS = 1.2


def line_visual_duration(line: Line, shots: list[Shot]) -> float:
    shot_map = {shot.id: shot for shot in shots}
    return sum(
        shot_map[shot_id].duration
        for shot_id in line.shot_ids
        if shot_id in shot_map and not shot_map[shot_id].is_text_card
    )


def validate_line(line: Line, shots: list[Shot]) -> LineValidation:
    shot_map = {shot.id: shot for shot in shots}
    issues: list[ValidationIssue] = []
    visual_duration = 0.0

    if not 1 <= len(line.shot_ids) <= 2:
        issues.append(
            ValidationIssue(
                line_id=line.id,
                reason="每行必须绑定 1-2 个镜头",
                suggestion="调整绑定镜头数量",
            )
        )

    for shot_id in line.shot_ids:
        shot = shot_map.get(shot_id)
        if shot is None:
            issues.append(
                ValidationIssue(
                    line_id=line.id,
                    reason=f"绑定镜头不存在: {shot_id}",
                    suggestion="调用 list_available_shots 后改用有效镜头",
                )
            )
        elif shot.is_text_card:
            issues.append(
                ValidationIssue(
                    line_id=line.id,
                    reason=f"绑定了纯文字卡镜头: {shot_id}",
                    suggestion="换成非字卡产品画面",
                )
            )
        else:
            visual_duration += shot.duration

    audio_duration = float(line.audio_duration or 0)
    if audio_duration <= 0:
        issues.append(
            ValidationIssue(
                line_id=line.id,
                reason="缺少音频或音频时长为 0",
                suggestion="重新生成该句配音",
            )
        )
    elif audio_duration < MIN_AUDIO_SECONDS:
        issues.append(
            ValidationIssue(
                line_id=line.id,
                reason=f"音频时长 {audio_duration:.2f}s 短于 {MIN_AUDIO_SECONDS:.1f}s",
                suggestion="适当增加口播字数后重新配音",
            )
        )

    speed_ratio = visual_duration / audio_duration if audio_duration > 0 else 0.0
    if audio_duration > 0 and visual_duration > 0:
        if speed_ratio < GREEN_MIN_RATIO:
            issues.append(
                ValidationIssue(
                    line_id=line.id,
                    reason=f"画面时长不足,音画倍速 {speed_ratio:.2f} 低于 {GREEN_MIN_RATIO:.2f}",
                    suggestion="删减字数或追加 1 个镜头",
                    speed_ratio=round(speed_ratio, 3),
                )
            )
        elif speed_ratio > GREEN_MAX_RATIO:
            issues.append(
                ValidationIssue(
                    line_id=line.id,
                    reason=f"画面时长过长,音画倍速 {speed_ratio:.2f} 高于 {GREEN_MAX_RATIO:.2f}",
                    suggestion="减少 1 个镜头或适当增加口播字数",
                    speed_ratio=round(speed_ratio, 3),
                )
            )
    elif visual_duration <= 0:
        issues.append(
            ValidationIssue(
                line_id=line.id,
                reason="没有可用于计算的有效非字卡画面",
                suggestion="绑定至少 1 个有效非字卡镜头",
            )
        )

    return LineValidation(
        line_id=line.id,
        visual_duration=round(visual_duration, 3),
        audio_duration=round(audio_duration, 3),
        speed_ratio=round(speed_ratio, 3),
        green=not issues,
        issues=issues,
    )


def validate_storyboard_timing(storyboard: Storyboard, shots: list[Shot]) -> ValidationReport:
    lines = [validate_line(line, shots) for line in storyboard.lines]
    return ValidationReport(green=all(line.green for line in lines), lines=lines)
