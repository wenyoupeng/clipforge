import json
from collections import Counter
from collections.abc import Callable, Iterator
from heapq import nsmallest
from pathlib import Path

from openai.types.chat import ChatCompletionSystemMessageParam, ChatCompletionUserMessageParam

from clipforge.config import get_settings
from clipforge.db import append_agent_log
from clipforge.llm_client import LLMBudgetExceeded, LLMClient
from clipforge.pipeline.tts import synthesize_line
from clipforge.pipeline.validator import (
    GREEN_MAX_RATIO,
    GREEN_MIN_RATIO,
    MIN_AUDIO_SECONDS,
    validate_storyboard_timing,
)
from clipforge.schemas import (
    Line,
    Shot,
    Storyboard,
    ValidationReport,
    dump_storyboard,
    load_shots,
    load_storyboard,
)

RegenerateCallback = Callable[[Line, str, int], Line]


class HealingAgent:
    def __init__(
        self,
        job_id: str,
        storyboard: Storyboard,
        shots: list[Shot],
        regenerate_callback: RegenerateCallback,
    ) -> None:
        self.job_id = job_id
        self.storyboard = storyboard
        self.shots = shots
        self.regenerate_callback = regenerate_callback

    def _line_index(self, line_id: str) -> int:
        for index, line in enumerate(self.storyboard.lines):
            if line.id == line_id:
                return index
        raise KeyError(f"line not found: {line_id}")

    def _log(self, round_num: int, tool_name: str, args: dict[str, object], result: str) -> None:
        append_agent_log(
            self.job_id,
            round_num,
            tool_name,
            json.dumps(args, ensure_ascii=False),
            result,
        )

    def _persist(self) -> None:
        path = get_settings().jobs_dir / self.job_id / "storyboard.json"
        if path.exists():
            dump_storyboard(path, self.storyboard)

    def list_available_shots(self, round_num: int = 0) -> list[str]:
        available = [shot.id for shot in self.shots if not shot.is_text_card]
        self._log(round_num, "list_available_shots", {}, ",".join(available))
        return available

    def rewrite_line(self, line_id: str, new_text: str, round_num: int) -> str:
        if not new_text.strip():
            raise ValueError("new_text cannot be empty")
        index = self._line_index(line_id)
        updated = self.regenerate_callback(
            self.storyboard.lines[index], new_text.strip(), index + 1
        )
        self.storyboard.lines[index] = updated
        self._persist()
        result = f"{line_id} 已重写并重新配音,音频 {updated.audio_duration or 0:.2f}s"
        self._log(round_num, "rewrite_line", {"line_id": line_id, "new_text": new_text}, result)
        return result

    def update_line_shots(self, line_id: str, shot_ids: list[str], round_num: int) -> str:
        if not 1 <= len(shot_ids) <= 2:
            raise ValueError("shot_ids must contain 1-2 items")
        shot_map = {shot.id: shot for shot in self.shots}
        invalid = [shot_id for shot_id in shot_ids if shot_id not in shot_map]
        if invalid:
            raise ValueError(f"unknown shot ids: {','.join(invalid)}")
        text_cards = [shot_id for shot_id in shot_ids if shot_map[shot_id].is_text_card]
        if text_cards:
            raise ValueError(f"text-card shots cannot be used: {','.join(text_cards)}")
        index = self._line_index(line_id)
        line = self.storyboard.lines[index]
        self.storyboard.lines[index] = line.model_copy(update={"shot_ids": shot_ids})
        self._persist()
        result = f"{line_id} 绑定镜头更新为 {','.join(shot_ids)}"
        self._log(
            round_num,
            "update_line_shots",
            {"line_id": line_id, "shot_ids": shot_ids},
            result,
        )
        return result

    def heal(self, max_rounds: int = 2) -> ValidationReport:
        report = validate_storyboard_timing(self.storyboard, self.shots)
        for round_num in range(1, max_rounds + 1):
            if report.green:
                break
            self._run_llm_round(round_num, report)
            interim_report = validate_storyboard_timing(self.storyboard, self.shots)
            if not interim_report.green:
                self._run_heuristic_round(round_num, interim_report)
            report = validate_storyboard_timing(self.storyboard, self.shots)
        return report

    def _run_llm_round(self, round_num: int, report: ValidationReport) -> bool:
        settings = get_settings()
        if settings.llm_provider != "openai_compat" or not settings.llm_api_key:
            return False

        system_message: ChatCompletionSystemMessageParam = {
            "role": "system",
            "content": (
                "你是短视频节奏修复 Agent。只允许输出 JSON,格式为 "
                '{"tool_calls":[{"tool":"rewrite_line","line_id":"L01","new_text":"..."}]}'
                "可用工具只有 rewrite_line(line_id,new_text)、"
                "update_line_shots(line_id,shot_ids)、list_available_shots()。"
                "目标是把每行 speed_ratio 调整到 0.85-1.25,最多修改 3 行。"
            ),
        }
        user_message: ChatCompletionUserMessageParam = {
            "role": "user",
            "content": json.dumps(
                {
                    "validation": report.model_dump(),
                    "lines": [line.model_dump() for line in self.storyboard.lines],
                    "available_shots": [shot.model_dump() for shot in self.shots],
                },
                ensure_ascii=False,
            ),
        }
        try:
            client = LLMClient(self.job_id)
            text = client.chat_text(
                [dict(system_message), dict(user_message)],
                stage="heal",
                json_response=True,
            )
            payload = json.loads(text)
        except LLMBudgetExceeded:
            raise
        except Exception:
            return False

        calls = payload.get("tool_calls")
        if not isinstance(calls, list):
            return False
        changed = False
        for call in calls[:4]:
            if not isinstance(call, dict):
                continue
            tool = call.get("tool")
            try:
                if tool == "rewrite_line":
                    self.rewrite_line(str(call["line_id"]), str(call["new_text"]), round_num)
                    changed = True
                elif tool == "update_line_shots":
                    raw_ids = call["shot_ids"]
                    if not isinstance(raw_ids, list):
                        continue
                    self.update_line_shots(
                        str(call["line_id"]), [str(item) for item in raw_ids], round_num
                    )
                    changed = True
                elif tool == "list_available_shots":
                    self.list_available_shots(round_num)
            except (KeyError, ValueError, TypeError):
                continue
        return changed

    def _run_heuristic_round(self, round_num: int, report: ValidationReport) -> None:
        available = self.list_available_shots(round_num)
        if not available:
            return
        for line_report in report.lines:
            if line_report.green:
                continue
            index = self._line_index(line_report.line_id)
            line = self.storyboard.lines[index]
            valid_current = [shot_id for shot_id in line.shot_ids if shot_id in available]
            has_invalid_reference = len(valid_current) != len(line.shot_ids) or not valid_current

            if has_invalid_reference:
                self.update_line_shots(line.id, [available[0]], round_num)
                continue

            speed_out_of_range = not GREEN_MIN_RATIO <= line_report.speed_ratio <= GREEN_MAX_RATIO
            audio_duration = float(line.audio_duration or 0)
            if speed_out_of_range:
                best_shot_ids = None
                if audio_duration >= MIN_AUDIO_SECONDS:
                    best_shot_ids = self._best_green_shot_ids(line, available)
                if best_shot_ids is not None:
                    self.update_line_shots(line.id, best_shot_ids, round_num)
                    continue

                visual_duration = self._move_to_feasible_shots(line, available, round_num)
                if visual_duration is None:
                    visual_duration = line_report.visual_duration
                self._rewrite_toward_visual(line, visual_duration, round_num)
            elif audio_duration < MIN_AUDIO_SECONDS:
                visual_duration = self._move_to_feasible_shots(line, available, round_num)
                if visual_duration is None:
                    visual_duration = line_report.visual_duration
                self._rewrite_toward_visual(line, visual_duration, round_num)

    def _rewrite_toward_visual(self, line: Line, visual_duration: float, round_num: int) -> None:
        audio_duration = max(float(line.audio_duration or 0), 0.1)
        target_audio = max(MIN_AUDIO_SECONDS, visual_duration / 1.05)
        if target_audio < audio_duration:
            new_text = self._shortened_text_for_ratio(line, visual_duration)
            if new_text != line.text:
                self.rewrite_line(line.id, new_text, round_num)
        else:
            new_text = self._extended_text(line, visual_duration)
            self.rewrite_line(line.id, new_text, round_num)

    def _move_to_feasible_shots(
        self, line: Line, available: list[str], round_num: int
    ) -> float | None:
        shot_ids = self._best_feasible_shot_ids(line, available)
        if shot_ids is None:
            return None
        if Counter(shot_ids) != Counter(line.shot_ids):
            self.update_line_shots(line.id, shot_ids, round_num)
        return self._visual_duration(shot_ids)

    def _visual_duration(
        self, shot_ids: list[str], durations: dict[str, float] | None = None
    ) -> float:
        if durations is None:
            durations = {shot.id: shot.duration for shot in self.shots}
        return sum(durations[shot_id] for shot_id in shot_ids)

    def _shot_options(self, line: Line, available: list[str]) -> Iterator[list[str]]:
        # Keep the fallback linear in shot count; rewriting can compensate for imperfect durations.
        seen: set[tuple[str, ...]] = set()

        def emit(shot_ids: list[str]) -> Iterator[list[str]]:
            key = tuple(shot_ids)
            if key not in seen:
                seen.add(key)
                yield shot_ids

        for shot_id in available:
            yield from emit([shot_id])
            yield from emit([shot_id, shot_id])

        current_ids = list(
            dict.fromkeys(shot_id for shot_id in line.shot_ids if shot_id in available)
        )
        for current in current_ids:
            for shot_id in available:
                yield from emit([current, shot_id])

        durations = {shot.id: shot.duration for shot in self.shots}
        by_duration = nsmallest(2, available, key=lambda shot_id: (-durations[shot_id], shot_id))
        longest = by_duration[0]
        yield from emit([longest, longest])
        if len(by_duration) > 1:
            yield from emit([longest, by_duration[1]])

    @staticmethod
    def _change_count(current_counts: Counter[str], shot_ids: list[str]) -> int:
        candidate_counts = Counter(shot_ids)
        return sum((candidate_counts - current_counts).values()) + sum(
            (current_counts - candidate_counts).values()
        )

    def _closest_green_pair_shot_ids(
        self, line: Line, available: list[str], audio_duration: float
    ) -> list[str] | None:
        durations = {shot.id: shot.duration for shot in self.shots}
        entries: list[tuple[float, str]] = []
        for shot_id in available:
            entries.append((durations[shot_id], shot_id))
        entries.sort(key=lambda item: (item[0], item[1]))

        current_counts = Counter(line.shot_ids)
        target_visual = audio_duration * 1.05
        min_visual = audio_duration * GREEN_MIN_RATIO
        max_visual = audio_duration * GREEN_MAX_RATIO
        best: tuple[int, int, float, list[str]] | None = None
        left = 0
        right = len(entries) - 1
        while left < right:
            first_duration, first_id = entries[left]
            second_duration, second_id = entries[right]
            visual = first_duration + second_duration
            if min_visual <= visual <= max_visual:
                shot_ids = [first_id, second_id]
                candidate = (
                    len(shot_ids) - len(set(shot_ids)),
                    self._change_count(current_counts, shot_ids),
                    abs(visual / audio_duration - 1.05),
                    shot_ids,
                )
                if best is None or candidate < best:
                    best = candidate
            if visual < target_visual:
                left += 1
            else:
                right -= 1
        return best[3] if best is not None else None

    def _best_green_shot_ids(self, line: Line, available: list[str]) -> list[str] | None:
        audio_duration = float(line.audio_duration or 0)
        if audio_duration <= 0:
            return None
        durations = {shot.id: shot.duration for shot in self.shots}
        current_counts = Counter(line.shot_ids)
        best: tuple[int, int, float, list[str]] | None = None

        def consider(shot_ids: list[str]) -> None:
            nonlocal best
            visual = self._visual_duration(shot_ids, durations)
            ratio = visual / audio_duration
            if GREEN_MIN_RATIO <= ratio <= GREEN_MAX_RATIO:
                candidate = (
                    len(shot_ids) - len(set(shot_ids)),
                    self._change_count(current_counts, shot_ids),
                    abs(ratio - 1.05),
                    shot_ids,
                )
                if best is None or candidate < best:
                    best = candidate

        for shot_ids in self._shot_options(line, available):
            consider(shot_ids)
        pair_shot_ids = self._closest_green_pair_shot_ids(line, available, audio_duration)
        if pair_shot_ids is not None:
            consider(pair_shot_ids)
        return best[3] if best is not None else None

    def _best_feasible_shot_ids(self, line: Line, available: list[str]) -> list[str] | None:
        current_visual = self._visual_duration(
            [shot_id for shot_id in line.shot_ids if shot_id in available]
        )
        durations = {shot.id: shot.duration for shot in self.shots}
        current_counts = Counter(line.shot_ids)
        best: tuple[int, int, float, list[str]] | None = None
        for shot_ids in self._shot_options(line, available):
            visual = self._visual_duration(shot_ids, durations)
            if visual / MIN_AUDIO_SECONDS < GREEN_MIN_RATIO:
                continue
            candidate = (
                len(shot_ids) - len(set(shot_ids)),
                self._change_count(current_counts, shot_ids),
                abs(visual - current_visual),
                shot_ids,
            )
            if best is None or candidate < best:
                best = candidate
        return best[3] if best is not None else None

    @staticmethod
    def _extended_text(line: Line, visual_duration: float) -> str:
        plain = line.text.rstrip("。\uff01\uff1f!?")
        audio_duration = max(float(line.audio_duration or 0), 0.1)
        chars_per_second = max(1.0, len(plain) / audio_duration)
        target_audio = max(MIN_AUDIO_SECONDS, visual_duration / 1.05)
        target_chars = max(len(plain) + 2, round(target_audio * chars_per_second))
        extension_len = target_chars - len(plain) - 1
        filler = "用起来也更安心\uff0c关键时候真的能省不少事"
        repeated = (filler * (extension_len // len(filler) + 1))[:extension_len]
        extension = ("\uff0c" + repeated)[:extension_len]
        return plain + extension + "。"

    @staticmethod
    def _shortened_text_for_ratio(line: Line, visual_duration: float) -> str:
        plain = line.text.rstrip("。\uff01\uff1f!?")
        audio_duration = max(float(line.audio_duration or 0), 0.1)
        chars_per_second = max(1.0, len(plain) / audio_duration)
        target_audio = max(MIN_AUDIO_SECONDS, visual_duration / 1.05)
        target = max(8, round(target_audio * chars_per_second))
        if target >= len(plain):
            return line.text
        body = plain[: max(1, target - 1)].rstrip(",、\uff0c;\uff1b:\uff1a")
        return body + "。"


def default_regenerate_callback(job_dir: Path) -> RegenerateCallback:
    def regenerate(line: Line, new_text: str, line_index: int) -> Line:
        replacement = line.model_copy(update={"text": new_text})
        return synthesize_line(job_dir, replacement, line_index)

    return regenerate


def heal_job(job_id: str) -> ValidationReport:
    job_dir = get_settings().jobs_dir / job_id
    shots_path = job_dir / "shots.json"
    storyboard_path = job_dir / "storyboard.json"
    shots = load_shots(shots_path)
    storyboard = load_storyboard(storyboard_path)
    initial = validate_storyboard_timing(storyboard, shots)
    if initial.green:
        return initial

    agent = HealingAgent(job_id, storyboard, shots, default_regenerate_callback(job_dir))
    final_report = agent.heal(max_rounds=2)
    dump_storyboard(storyboard_path, storyboard)
    return final_report
