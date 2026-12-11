"""Abstract command classes — WHAT-logic only, no execute().

Each class encapsulates the pipeline / state logic for one command,
leaving the HOW (terminal prompts vs Telegram messages) to concrete subclasses.
"""
from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from ..command import SharedUIState, UICommand, UICommandGroup
from ...link_summary import DEFAULT_MODEL
from ...types.app_state import AppStateData
from ...types.content import Content
from ...types.params import NewSourceParams

if TYPE_CHECKING:
    from ...state.app_state import AppState

logger = logging.getLogger(__name__)


# ── ShowContentCommand ─────────────────────────────────────────────────────────

class ShowContentCommand(UICommand, ABC):
    """Full read → pipeline → show flow."""

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    # ── Pipeline helpers ───────────────────────────────────────────────────────

    def _run_pipeline(self, category: str | None) -> list[Content]:
        """Execute the read → pipeline stages flow and return items to show."""
        assert self._app_state.config is not None
        assert self._app_state.input is not None
        assert self._app_state.pipeline is not None

        # Read common config
        initial_days: list[int] = [7]

        def on_common(ok: bool, err: str, val: object) -> None:
            if ok and isinstance(val, dict):
                initial_days[0] = int(val.get("initial_days_scan_interval", 7))

        self._app_state.config.read_value("common", on_common)
        self._app_state.initial_days_interval = initial_days[0]

        # Read sources config
        sources_val: list[dict] = [{}]

        def on_sources_cfg(ok: bool, err: str, val: object) -> None:
            if ok and isinstance(val, dict):
                sources_val[0] = val

        self._app_state.config.read_value("sources", on_sources_cfg)
        sources = sources_val[0]

        if not sources:
            logger.info("no sources configured")
            return []

        source_ids = _filter_by_category(sources, category)
        if not source_ids:
            logger.info("no sources match category=%s", category)
            return []

        self._app_state.active_source_ids = source_ids
        self._app_state.successful_source_ids = []

        # Collect per-source lastReadTs from state
        assert self._app_state._state is not None
        source_ts: dict[str, float] = {}
        for sid in source_ids:
            state_val: list[object] = [{}]

            def on_state(ok: bool, err: str, val: object, _sid: str = sid) -> None:
                state_val[0] = val if ok and isinstance(val, dict) else {}

            self._app_state._state.read_value(f"source_{sid}", on_state)
            raw_ts = float(state_val[0].get("lastReadTs", 0.0)) if isinstance(state_val[0], dict) else 0.0  # type: ignore[union-attr]
            if raw_ts == 0.0:
                source_ts[sid] = time.time() - self._app_state.initial_days_interval * 86400
                logger.info("source %r: first run, scanning last %d day(s)", sid, self._app_state.initial_days_interval)
            else:
                source_ts[sid] = raw_ts

        # Read sources
        all_items: list[Content] = []
        for sid, last_ts in source_ts.items():
            logger.info("reading source %r since ts=%.0f", sid, last_ts)
            items_result: list[list[Content]] = [[]]

            def on_read(ok: bool, err: str, items: list[Content], _sid: str = sid, _r: list[list[Content]] = items_result) -> None:
                if ok:
                    self._app_state.successful_source_ids.append(_sid)
                    _r[0] = items
                else:
                    logger.warning("source %r read failed: %s", _sid, err)

            self._app_state.input.read_sources(last_ts, "", sid, on_read)
            all_items.extend(items_result[0])

        if not all_items:
            logger.info("no new content")
            return []

        # Read existing stats and compute time estimate
        stats_raw: list[object] = [{}]

        def on_stats(ok: bool, err: str, val: object) -> None:
            stats_raw[0] = val if ok else {}

        self._app_state._state.read_value("pipeline_stats", on_stats)
        stats: list[dict] = []
        if isinstance(stats_raw[0], dict):
            stats = [e for e in stats_raw[0].get("entries", []) if isinstance(e, dict)]

        estimated_seconds: float | None = None
        if stats:
            total_elapsed = sum(float(e.get("elapsed", 0)) for e in stats)
            total_items = sum(int(e.get("items_in", 0)) for e in stats)
            if total_items > 0:
                estimated_seconds = (total_elapsed / total_items) * len(all_items)

        self._before_pipeline(len(all_items), estimated_seconds)

        logger.info("read %d item(s), starting pipeline", len(all_items))
        t0 = time.time()
        final_candidates = self._app_state.pipeline.process(all_items)
        elapsed = time.time() - t0
        logger.info("pipeline finished in %.1fs (%d→%d items)", elapsed, len(all_items), len(final_candidates))

        # Save stats entry (capped to max_entries)
        max_entries_val: list[int] = [100]

        def on_common_cfg(ok: bool, err: str, val: object) -> None:
            if ok and isinstance(val, dict):
                max_entries_val[0] = int(val.get("pipeline_stats_max_entries", 100))

        self._app_state.config.read_value("common", on_common_cfg)
        stats.append({
            "ts": time.time(),
            "elapsed": elapsed,
            "items_in": len(all_items),
            "items_out": len(final_candidates),
        })
        max_entries = max_entries_val[0]
        if len(stats) > max_entries:
            stats = stats[-max_entries:]
        self._app_state._state.write_value(
            "pipeline_stats",
            {"entries": stats},
            lambda ok, err: logger.error("pipeline_stats write: %s", err) if not ok else None,
        )

        final = sorted(final_candidates, key=lambda c: c.published_ts)
        self._app_state.shown_items = final
        return final

    def _before_pipeline(self, item_count: int, estimated_seconds: float | None) -> None:
        """Called after sources are read, before the pipeline runs.

        Override in concrete subclasses to surface the estimation to the user.
        """
        if estimated_seconds is not None:
            logger.info("pipeline estimate: %d item(s), ~%s", item_count, _fmt_seconds(estimated_seconds))

    def _update_source_states(self) -> None:
        """Write lastReadTs for all successfully-read sources."""
        assert self._app_state._state is not None
        now = time.time()
        for sid in self._app_state.successful_source_ids:
            self._app_state._state.write_value(
                f"source_{sid}",
                {"active": True, "lastReadTs": now},
                lambda ok, err: logger.error("state write error: %s", err) if not ok else None,
            )
        self._app_state._state.write_value(
            "sourceStates",
            {"ids": self._app_state.active_source_ids},
            lambda ok, err: logger.error("state write sourceStates: %s", err) if not ok else None,
        )

    def _process_feedback(self, feedback: list[tuple[str, bool]]) -> None:
        """Update interest scores based on user feedback."""
        assert self._app_state.pipeline is not None
        if not feedback:
            return
        logger.info("processing %d feedback item(s)", len(feedback))
        for item_id, upvote in feedback:
            content = next((c for c in self._app_state.shown_items if c.id == item_id), None)
            if content is None:
                logger.warning("feedback for unknown item id: %s", item_id)
                continue
            logger.info("updating interests for %r: upvote=%s", item_id, upvote)
            self._app_state.pipeline.update_score(
                content, upvote,
                lambda ok, err, _id=item_id: (
                    logger.error("update_score error for %s: %s", _id, err) if not ok else None
                ),
            )
            # Propagate to original items if merged
            for related in content.related_contents:
                self._app_state.pipeline.update_score(
                    related, upvote,
                    lambda ok, err: None,
                )


# ── Source helpers ─────────────────────────────────────────────────────────────

def _read_sources_dict(app_state: "AppState") -> dict:
    assert app_state.config is not None
    box: list[object] = [{}]

    def on_sources(ok: bool, err: str, val: object) -> None:
        box[0] = val if ok and isinstance(val, dict) else {}

    app_state.config.read_value("sources", on_sources)
    return box[0] if isinstance(box[0], dict) else {}


def _save_sources_and_rebuild(app_state: "AppState", data: dict, log_prefix: str) -> None:
    assert app_state.config is not None
    app_state.config.write_value(
        "sources", data,
        lambda ok, err: logger.error("%s: write_value error: %s", log_prefix, err) if not ok else None,
    )
    app_state.config.save(
        lambda ok, err: logger.error("%s: config save error: %s", log_prefix, err) if not ok else None,
    )
    logger.info("%s: config saved, reloading pipeline", log_prefix)
    app_state.rebuild_pipeline(
        lambda ok, err: logger.error("%s: reload error: %s", log_prefix, err) if not ok else None,
    )


def _source_entry_from_params(params: NewSourceParams) -> dict:
    entry: dict = {"type": params.source_type, "externalId": params.external_id}
    if params.category:
        entry["category"] = params.category
    return entry


# ── AddSourceCommand ───────────────────────────────────────────────────────────

class AddSourceCommand(UICommand, ABC):
    """Prompt for new source params, write to config, and restart."""

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    def _write_source_and_restart(self, params: NewSourceParams) -> None:
        """Append source entry to config and rebuild the pipeline in-place."""
        data = _read_sources_dict(self._app_state)
        data.setdefault(params.name, []).append(_source_entry_from_params(params))
        _save_sources_and_rebuild(self._app_state, data, "add_source")


# ── EditSourceCommand ──────────────────────────────────────────────────────────

class EditSourceCommand(UICommand, ABC):
    """Update an existing source entry in config and restart."""

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    def _list_source_names(self) -> list[str]:
        return sorted(_read_sources_dict(self._app_state).keys())

    def _read_source_entry(self, name: str) -> dict | None:
        """Return the first entry for *name*, or None if missing."""
        data = _read_sources_dict(self._app_state)
        entries = data.get(name)
        if not isinstance(entries, list) or not entries:
            return None
        first = entries[0]
        return dict(first) if isinstance(first, dict) else None

    def _update_source_and_restart(self, params: NewSourceParams) -> None:
        """Replace the first entry under *params.name* and rebuild the pipeline."""
        data = _read_sources_dict(self._app_state)
        entries = data.get(params.name)
        if not isinstance(entries, list) or not entries:
            logger.warning("edit_source: source %r not found", params.name)
            return
        # Preserve any extra keys from the existing first entry (e.g. custom)
        updated = dict(entries[0]) if isinstance(entries[0], dict) else {}
        updated["type"] = params.source_type
        updated["externalId"] = params.external_id
        if params.category:
            updated["category"] = params.category
        else:
            updated.pop("category", None)
        data[params.name] = [updated] + [
            e for e in entries[1:] if isinstance(e, dict)
        ]
        _save_sources_and_rebuild(self._app_state, data, "edit_source")


# ── RemoveSourceCommand ────────────────────────────────────────────────────────

class RemoveSourceCommand(UICommand, ABC):
    """Remove a source from config (and its state tracking) and restart."""

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    def _list_source_names(self) -> list[str]:
        return sorted(_read_sources_dict(self._app_state).keys())

    def _remove_source_and_restart(self, name: str) -> None:
        """Delete *name* from sources config and drop it from sourceStates."""
        data = _read_sources_dict(self._app_state)
        if name not in data:
            logger.warning("remove_source: source %r not found", name)
            return
        del data[name]
        _save_sources_and_rebuild(self._app_state, data, "remove_source")
        self._drop_source_state(name)

    def _drop_source_state(self, name: str) -> None:
        """Remove *name* from sourceStates.ids; leave orphan source_<id> keys."""
        state = self._app_state._state
        ids_box: list[list[str]] = [[]]

        def on_states(ok: bool, err: str, val: object) -> None:
            if not ok:
                logger.error("remove_source: read sourceStates error: %s", err)
                return
            if isinstance(val, dict):
                raw_ids = val.get("ids", [])
                ids_box[0] = list(raw_ids) if isinstance(raw_ids, list) else []
            elif isinstance(val, list):
                ids_box[0] = list(val)

        state.read_value("sourceStates", on_states)
        ids = [sid for sid in ids_box[0] if sid != name]
        state.write_value(
            "sourceStates",
            {"ids": ids},
            lambda ok, err: logger.error(
                "remove_source: write sourceStates error: %s", err
            ) if not ok else None,
        )


# ── SourcesGroupCommand ────────────────────────────────────────────────────────

class SourcesGroupCommand(UICommandGroup, ABC):
    """Groups ADD / EDIT / REMOVE source sub-commands under 'sources'."""

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    @property
    def control_title(self) -> str:
        return "sources"

    @property
    @abstractmethod
    def subcommands(self) -> list[UICommand]: ...


# ── ShowLogsCommand ────────────────────────────────────────────────────────────

class ShowLogsCommand(UICommand, ABC):
    """Read the last N log lines."""

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    def _read_log_lines(self, n: int = 100) -> list[str]:
        from ..._logging import get_log_file
        log_path = get_log_file()
        if log_path and log_path.exists():
            with open(log_path) as f:
                all_lines = f.readlines()
            return [ln.rstrip("\n") for ln in all_lines[-n:]]
        return ["No log file found."]


# ── ShowStateCommand ───────────────────────────────────────────────────────────

class ShowStateCommand(UICommand, ABC):
    """Read the typed AppStateData."""

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    def _read_state_data(self) -> AppStateData:
        result: list[AppStateData] = [AppStateData([], {}, {})]

        def on_data(ok: bool, err: str, data: AppStateData) -> None:
            result[0] = data if ok else AppStateData([], {}, {})

        self._app_state.read_all_typed(on_data)
        data = result[0]

        if self._app_state.config is not None:
            scoring_val: list[object] = [{}]

            def on_scoring(ok: bool, err: str, val: object) -> None:
                scoring_val[0] = val if ok and isinstance(val, dict) else {}

            self._app_state.config.read_value("scoring", on_scoring)
            scoring: dict = scoring_val[0] if isinstance(scoring_val[0], dict) else {}  # type: ignore[assignment]
            data.skip_words = list(scoring.get("skip", []))
            data.ban_words = list(scoring.get("ban", []))

        return data


# ── SkipWordCommand ────────────────────────────────────────────────────────────

class SkipWordCommand(UICommand, ABC):
    """Add words to scoring.skip config, remove from state interests, restart."""

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    def _add_skip_and_restart(self, words_str: str) -> None:
        """Accept one or more words separated by spaces, commas, or semicolons."""
        import re
        words = [w for w in re.split(r"[\s,;]+", words_str.lower()) if w]
        if not words:
            return
        assert self._app_state.config is not None
        scoring_val: list[object] = [{}]

        def on_scoring(ok: bool, err: str, val: object) -> None:
            scoring_val[0] = val if ok and isinstance(val, dict) else {}

        self._app_state.config.read_value("scoring", on_scoring)
        scoring: dict = scoring_val[0] if isinstance(scoring_val[0], dict) else {}  # type: ignore[assignment]
        skip_list: list = list(scoring.get("skip", []))
        for word in words:
            if word not in skip_list:
                skip_list.append(word)
        scoring["skip"] = skip_list

        def on_written(ok: bool, err: str) -> None:
            if not ok:
                logger.error("skip: write_value error: %s", err)
            for word in words:
                self._app_state.remove_keyword(word, lambda ok2, err2: None)
            self._save_and_restart(True, "")

        self._app_state.config.write_value("scoring", scoring, on_written)

    def _save_and_restart(self, ok: bool, err: str) -> None:
        if not ok:
            logger.error("skip: state write error: %s", err)
        assert self._app_state.config is not None
        self._app_state.config.save(
            lambda ok2, err2: logger.error("skip: config save error: %s", err2) if not ok2 else None
        )
        logger.info("skip words added, reloading pipeline")
        self._app_state.rebuild_pipeline(
            lambda ok2, err2: logger.error("skip: reload error: %s", err2) if not ok2 else None,
        )


# ── BanWordCommand ─────────────────────────────────────────────────────────────

class BanWordCommand(UICommand, ABC):
    """Add word to scoring.ban config and restart pipeline."""

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    def _add_ban_and_restart(self, words_str: str) -> None:
        """Accept one or more words separated by spaces, commas, or semicolons."""
        import re
        words = [w for w in re.split(r"[\s,;]+", words_str.lower()) if w]
        if not words:
            return
        assert self._app_state.config is not None
        scoring_val: list[object] = [{}]

        def on_scoring(ok: bool, err: str, val: object) -> None:
            scoring_val[0] = val if ok and isinstance(val, dict) else {}

        self._app_state.config.read_value("scoring", on_scoring)
        scoring: dict = scoring_val[0] if isinstance(scoring_val[0], dict) else {}  # type: ignore[assignment]
        ban_list: list = list(scoring.get("ban", []))
        skip_list: list = list(scoring.get("skip", []))
        for word in words:
            if word not in ban_list:
                ban_list.append(word)
            if word in skip_list:
                skip_list.remove(word)
        scoring["ban"] = ban_list
        scoring["skip"] = skip_list

        def on_written(ok: bool, err: str) -> None:
            if not ok:
                logger.error("ban: write_value error: %s", err)
            assert self._app_state.config is not None
            self._app_state.config.save(
                lambda ok2, err2: logger.error("ban: config save error: %s", err2) if not ok2 else None
            )
            logger.info("ban words added, reloading pipeline")
            self._app_state.rebuild_pipeline(
                lambda ok2, err2: logger.error("ban: reload error: %s", err2) if not ok2 else None,
            )

        self._app_state.config.write_value("scoring", scoring, on_written)


# ── SetPromptCommand ───────────────────────────────────────────────────────────

class SetPromptCommand(UICommand, ABC):
    """Write scoring.openai_prompt / category_prompts / channel_prompts and reload."""

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    def _read_scoring(self) -> dict:
        assert self._app_state.config is not None
        result: list[object] = [{}]

        def on_scoring(ok: bool, err: str, val: object) -> None:
            result[0] = val if ok and isinstance(val, dict) else {}

        self._app_state.config.read_value("scoring", on_scoring)
        return result[0] if isinstance(result[0], dict) else {}

    def _write_scoring_and_restart(self, scoring: dict, log_label: str) -> None:
        assert self._app_state.config is not None

        def on_written(ok: bool, err: str) -> None:
            if not ok:
                logger.error("set_prompt: write_value error: %s", err)
            assert self._app_state.config is not None
            self._app_state.config.save(
                lambda ok2, err2: logger.error("set_prompt: config save error: %s", err2) if not ok2 else None
            )
            logger.info("%s updated, reloading pipeline", log_label)
            self._app_state.rebuild_pipeline(
                lambda ok2, err2: logger.error("set_prompt: reload error: %s", err2) if not ok2 else None,
            )

        self._app_state.config.write_value("scoring", scoring, on_written)

    def _read_current_prompt(self) -> str:
        return str(self._read_scoring().get("openai_prompt", ""))

    def _set_prompt_and_restart(self, prompt: str) -> None:
        scoring = self._read_scoring()
        scoring["openai_prompt"] = prompt
        self._write_scoring_and_restart(scoring, "openai_prompt")

    def _read_prompt_map(self, map_key: str) -> dict[str, str]:
        raw = self._read_scoring().get(map_key, {})
        if not isinstance(raw, dict):
            return {}
        return {str(k): str(v) for k, v in raw.items() if str(v).strip()}

    def _set_mapped_prompt_and_restart(self, map_key: str, entry_key: str, prompt: str) -> None:
        """Set or clear a category/channel eval prompt. Empty prompt removes the key."""
        scoring = self._read_scoring()
        raw = scoring.get(map_key, {})
        prompts: dict = dict(raw) if isinstance(raw, dict) else {}
        text = prompt.strip()
        if text:
            prompts[entry_key] = text
        else:
            prompts.pop(entry_key, None)
        if prompts:
            scoring[map_key] = prompts
        else:
            scoring.pop(map_key, None)
        self._write_scoring_and_restart(scoring, f"{map_key}[{entry_key}]")

    def _list_categories(self) -> list[str]:
        cats: set[str] = set(self._read_prompt_map("category_prompts"))
        assert self._app_state.config is not None
        sources_box: list[object] = [{}]

        def on_sources(ok: bool, err: str, val: object) -> None:
            sources_box[0] = val if ok and isinstance(val, dict) else {}

        self._app_state.config.read_value("sources", on_sources)
        sources = sources_box[0] if isinstance(sources_box[0], dict) else {}
        for entries in sources.values():
            for entry in (entries if isinstance(entries, list) else [entries]):
                if isinstance(entry, dict):
                    cat = entry.get("category")
                    if cat:
                        cats.add(str(cat))
        return sorted(cats)

    def _list_channels(self) -> list[str]:
        names: set[str] = set(self._read_prompt_map("channel_prompts"))
        assert self._app_state.config is not None
        sources_box: list[object] = [{}]

        def on_sources(ok: bool, err: str, val: object) -> None:
            sources_box[0] = val if ok and isinstance(val, dict) else {}

        self._app_state.config.read_value("sources", on_sources)
        sources = sources_box[0] if isinstance(sources_box[0], dict) else {}
        for name in sources:
            names.add(str(name))
        return sorted(names)


# ── SetInterestsPromptCommand ──────────────────────────────────────────────────

class SetInterestsPromptCommand(UICommand, ABC):
    """Write scoring.openai_interests_prompt to config and restart."""

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    def _read_current_interests_prompt(self) -> str:
        assert self._app_state.config is not None
        result: list[object] = [{}]

        def on_scoring(ok: bool, err: str, val: object) -> None:
            result[0] = val if ok and isinstance(val, dict) else {}

        self._app_state.config.read_value("scoring", on_scoring)
        scoring = result[0] if isinstance(result[0], dict) else {}
        return str(scoring.get("openai_interests_prompt", ""))  # type: ignore[union-attr]

    def _set_interests_prompt_and_restart(self, prompt: str) -> None:
        assert self._app_state.config is not None
        scoring_val: list[object] = [{}]

        def on_scoring(ok: bool, err: str, val: object) -> None:
            scoring_val[0] = val if ok and isinstance(val, dict) else {}

        self._app_state.config.read_value("scoring", on_scoring)
        scoring: dict = scoring_val[0] if isinstance(scoring_val[0], dict) else {}  # type: ignore[assignment]
        scoring["openai_interests_prompt"] = prompt

        def on_written(ok: bool, err: str) -> None:
            if not ok:
                logger.error("set_interests_prompt: write_value error: %s", err)
            assert self._app_state.config is not None
            self._app_state.config.save(
                lambda ok2, err2: logger.error("set_interests_prompt: config save error: %s", err2) if not ok2 else None
            )
            logger.info("openai_interests_prompt updated, reloading pipeline")
            self._app_state.rebuild_pipeline(
                lambda ok2, err2: logger.error("set_interests_prompt: reload error: %s", err2) if not ok2 else None,
            )

        self._app_state.config.write_value("scoring", scoring, on_written)


# ── SetSummarizePromptCommand ──────────────────────────────────────────────────

class SetSummarizePromptCommand(UICommand, ABC):
    """Write scoring.openai_summarize_prompt to config and restart."""

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    def _read_current_summarize_prompt(self) -> str:
        assert self._app_state.config is not None
        result: list[object] = [{}]

        def on_scoring(ok: bool, err: str, val: object) -> None:
            result[0] = val if ok and isinstance(val, dict) else {}

        self._app_state.config.read_value("scoring", on_scoring)
        scoring = result[0] if isinstance(result[0], dict) else {}
        return str(scoring.get("openai_summarize_prompt", ""))  # type: ignore[union-attr]

    def _set_summarize_prompt_and_restart(self, prompt: str) -> None:
        assert self._app_state.config is not None
        scoring_val: list[object] = [{}]

        def on_scoring(ok: bool, err: str, val: object) -> None:
            scoring_val[0] = val if ok and isinstance(val, dict) else {}

        self._app_state.config.read_value("scoring", on_scoring)
        scoring: dict = scoring_val[0] if isinstance(scoring_val[0], dict) else {}  # type: ignore[assignment]
        scoring["openai_summarize_prompt"] = prompt

        def on_written(ok: bool, err: str) -> None:
            if not ok:
                logger.error("set_summarize_prompt: write_value error: %s", err)
            assert self._app_state.config is not None
            self._app_state.config.save(
                lambda ok2, err2: logger.error("set_summarize_prompt: config save error: %s", err2) if not ok2 else None
            )
            logger.info("openai_summarize_prompt updated, reloading pipeline")
            self._app_state.rebuild_pipeline(
                lambda ok2, err2: logger.error("set_summarize_prompt: reload error: %s", err2) if not ok2 else None,
            )

        self._app_state.config.write_value("scoring", scoring, on_written)


# ── SetClusterPromptCommand ────────────────────────────────────────────────────

class SetClusterPromptCommand(UICommand, ABC):
    """Write scoring.openai_cluster_prompt to config and restart."""

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    def _read_current_cluster_prompt(self) -> str:
        assert self._app_state.config is not None
        result: list[object] = [{}]

        def on_scoring(ok: bool, err: str, val: object) -> None:
            result[0] = val if ok and isinstance(val, dict) else {}

        self._app_state.config.read_value("scoring", on_scoring)
        scoring = result[0] if isinstance(result[0], dict) else {}
        return str(scoring.get("openai_cluster_prompt", ""))  # type: ignore[union-attr]

    def _set_cluster_prompt_and_restart(self, prompt: str) -> None:
        assert self._app_state.config is not None
        scoring_val: list[object] = [{}]

        def on_scoring(ok: bool, err: str, val: object) -> None:
            scoring_val[0] = val if ok and isinstance(val, dict) else {}

        self._app_state.config.read_value("scoring", on_scoring)
        scoring: dict = scoring_val[0] if isinstance(scoring_val[0], dict) else {}  # type: ignore[assignment]
        scoring["openai_cluster_prompt"] = prompt

        def on_written(ok: bool, err: str) -> None:
            if not ok:
                logger.error("set_cluster_prompt: write_value error: %s", err)
            assert self._app_state.config is not None
            self._app_state.config.save(
                lambda ok2, err2: logger.error("set_cluster_prompt: config save error: %s", err2) if not ok2 else None
            )
            logger.info("openai_cluster_prompt updated, reloading pipeline")
            self._app_state.rebuild_pipeline(
                lambda ok2, err2: logger.error("set_cluster_prompt: reload error: %s", err2) if not ok2 else None,
            )

        self._app_state.config.write_value("scoring", scoring, on_written)


# ── SetMergePromptCommand ──────────────────────────────────────────────────────

class SetMergePromptCommand(UICommand, ABC):
    """Write scoring.openai_merge_prompt to config and restart."""

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    def _read_current_merge_prompt(self) -> str:
        assert self._app_state.config is not None
        result: list[object] = [{}]

        def on_scoring(ok: bool, err: str, val: object) -> None:
            result[0] = val if ok and isinstance(val, dict) else {}

        self._app_state.config.read_value("scoring", on_scoring)
        scoring = result[0] if isinstance(result[0], dict) else {}
        return str(scoring.get("openai_merge_prompt", ""))  # type: ignore[union-attr]

    def _set_merge_prompt_and_restart(self, prompt: str) -> None:
        assert self._app_state.config is not None
        scoring_val: list[object] = [{}]

        def on_scoring(ok: bool, err: str, val: object) -> None:
            scoring_val[0] = val if ok and isinstance(val, dict) else {}

        self._app_state.config.read_value("scoring", on_scoring)
        scoring: dict = scoring_val[0] if isinstance(scoring_val[0], dict) else {}  # type: ignore[assignment]
        scoring["openai_merge_prompt"] = prompt

        def on_written(ok: bool, err: str) -> None:
            if not ok:
                logger.error("set_merge_prompt: write_value error: %s", err)
            assert self._app_state.config is not None
            self._app_state.config.save(
                lambda ok2, err2: logger.error("set_merge_prompt: config save error: %s", err2) if not ok2 else None
            )
            logger.info("openai_merge_prompt updated, reloading pipeline")
            self._app_state.rebuild_pipeline(
                lambda ok2, err2: logger.error("set_merge_prompt: reload error: %s", err2) if not ok2 else None,
            )

        self._app_state.config.write_value("scoring", scoring, on_written)


# ── SetCronCommand ─────────────────────────────────────────────────────────────

class SetCronCommand(UICommand, ABC):
    """Write common.cron_schedule / common.category_schedules and reload schedulers."""

    _CRON_HELP = (
        "Cron format: minute hour day-of-month month day-of-week\n"
        "Examples:\n"
        "  0 8 * * *     — every day at 08:00\n"
        "  0 */4 * * *   — every 4 hours\n"
        "  30 7 * * 1-5  — weekdays at 07:30\n"
        "Reference: https://crontab.guru/"
    )

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    def _read_common(self) -> dict:
        assert self._app_state.config is not None
        result: list[object] = [{}]

        def on_common(ok: bool, err: str, val: object) -> None:
            result[0] = val if ok and isinstance(val, dict) else {}

        self._app_state.config.read_value("common", on_common)
        return result[0] if isinstance(result[0], dict) else {}  # type: ignore[return-value]

    def _read_current_cron(self, category: str | None = None) -> str:
        """Return cron expr for ALL (category=None) or a specific category."""
        common = self._read_common()
        if category is None:
            return str(common.get("cron_schedule", "") or "")
        cat_sched = common.get("category_schedules", {})
        if isinstance(cat_sched, dict):
            return str(cat_sched.get(category, "") or "")
        return ""

    def _read_category_schedules(self) -> dict[str, str]:
        """Return enabled per-category schedules {category: expr}."""
        cat_sched = self._read_common().get("category_schedules", {})
        if not isinstance(cat_sched, dict):
            return {}
        out: dict[str, str] = {}
        for cat, expr in cat_sched.items():
            expr_s = str(expr or "").strip()
            if cat and expr_s:
                out[str(cat)] = expr_s
        return out

    def _schedule_target_categories(self) -> list[str]:
        """Categories available for scheduling (sources + already-scheduled)."""
        cats = set(self._app_state.categories)
        cats.update(self._read_category_schedules().keys())
        return sorted(cats)

    def _format_schedule_status_lines(self) -> list[str]:
        """Human-readable status lines for all configured schedules."""
        lines: list[str] = []
        global_expr = self._read_current_cron(None)
        if global_expr:
            lines.append(f"ALL: {global_expr} ({self._next_run_label(global_expr)})")
        else:
            lines.append("ALL: disabled")
        for cat, expr in self._read_category_schedules().items():
            lines.append(f"{cat}: {expr} ({self._next_run_label(expr)})")
        return lines

    @staticmethod
    def _now_label() -> str:
        """Return current UTC time as 'YYYY-MM-DD HH:MM UTC'."""
        import time
        return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())

    @staticmethod
    def _next_run_label(expr: str) -> str:
        """Return e.g. 'next in 3h 42m' for the given cron expression."""
        import datetime
        import time
        from croniter import croniter  # type: ignore[import-untyped]
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        delta = int(croniter(expr, now_utc).get_next(float) - time.time())
        h, rem = divmod(max(delta, 0), 3600)
        m = rem // 60
        if h:
            return f"next in {h}h {m:02d}m"
        return f"next in {m}m"

    @staticmethod
    def _validate_cron(expr: str) -> bool:
        try:
            from croniter import croniter  # type: ignore[import-untyped]
        except ImportError:
            logger.error("croniter is not installed — run: pip install croniter")
            raise
        return bool(croniter.is_valid(expr))

    def _set_cron_and_restart(self, expr: str, category: str | None = None) -> None:
        """Write schedule for ALL or a category (empty expr = disable) and reload."""
        assert self._app_state.config is not None
        common = dict(self._read_common())

        if category is None:
            if expr:
                common["cron_schedule"] = expr
            else:
                common.pop("cron_schedule", None)
        else:
            cat_sched_raw = common.get("category_schedules", {})
            cat_sched: dict = dict(cat_sched_raw) if isinstance(cat_sched_raw, dict) else {}
            if expr:
                cat_sched[category] = expr
            else:
                cat_sched.pop(category, None)
            if cat_sched:
                common["category_schedules"] = cat_sched
            else:
                common.pop("category_schedules", None)

        target = category if category is not None else "ALL"

        def on_written(ok: bool, err: str) -> None:
            if not ok:
                logger.error("set_cron: write_value error: %s", err)
            assert self._app_state.config is not None
            self._app_state.config.save(
                lambda ok2, err2: logger.error("set_cron: config save error: %s", err2) if not ok2 else None
            )
            logger.info(
                "cron schedule for %s updated to %r, reloading schedulers",
                target, expr or "(disabled)",
            )
            self._app_state.update_cron()

        self._app_state.config.write_value("common", common, on_written)


# ── RestartCommand ─────────────────────────────────────────────────────────────

class RestartCommand(UICommand, ABC):
    """Exit the process so retry_run.sh can restart it."""

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state


# ── ExplainCommand ─────────────────────────────────────────────────────────────

class ExplainCommand(UICommand, ABC):
    """Generate and surface an HTML pipeline report from the latest data.json."""

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    def _generate_report(self) -> "Path | None":
        from pathlib import Path  # noqa: PLC0415
        from ...pipeline.report import find_latest_data, generate_report
        data_path = find_latest_data()
        if data_path is None:
            return None
        return generate_report(data_path)


# ── SetPromptGroupCommand ──────────────────────────────────────────────────────

class SetPromptGroupCommand(UICommandGroup, ABC):
    """Groups EVAL, INTEREST, SUMMARIZE, MERGE sub-commands under 'prompt'."""

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    @property
    def control_title(self) -> str:
        return "prompt"

    @property
    @abstractmethod
    def subcommands(self) -> list[UICommand]: ...


# ── ShowConfigCommand ──────────────────────────────────────────────────────────

class ShowConfigCommand(UICommand, ABC):
    """General-purpose hierarchical config editor."""

    SECTION_FIELDS: dict[str, list[tuple[str, str]]] = {
        "common": [
            ("initial_days_scan_interval", "int"),
            ("cron_schedule", "str"),
            ("pipeline_stats_max_entries", "int"),
            ("max_openai_request_repeat_count", "int"),
        ],
        "scoring": [
            ("upvote_power", "float"),
            ("downvote_power", "float"),
            ("openai_prompt", "str"),
            ("openai_interests_prompt", "str"),
            ("openai_summarize_prompt", "str"),
            ("openai_merge_prompt", "str"),
            ("openai_cluster_prompt", "str"),
        ],
        "telegram_ui": [
            ("active", "bool"),
            ("upvote_reaction", "str"),
            ("downvote_reaction", "str"),
        ],
        "telegram": [
            ("active", "bool"),
            ("read_source_min_interval", "int"),
            ("read_source_max_interval", "int"),
        ],
        "link_summary": [
            ("model", "str"),
        ],
    }

    SECTION_DEFAULTS: dict[str, dict[str, object]] = {
        "link_summary": {"model": DEFAULT_MODEL},
    }

    STAGE_PARAMS: dict[str, list[tuple[str, object]]] = {
        "keyword_score": [("common_weight", 1.0), ("category_weight", 1.5)],
        "openai_score": [("score_factor", 1.0), ("model", "gpt-6-luna"), ("prompt", ""), ("interests_prompt", "")],
        "shuffle": [("noise_factor", 1.0)],
        "summarize": [],
        "openai_summarize": [("model", "gpt-6-luna"), ("prompt", "")],
        "trim": [("lines", 0), ("chars", 0)],
        "top_n": [("n", 5)],
        "threshold": [("threshold", 0.0)],
        "normalize_score": [("normalized_min", 0.0), ("normalized_max", 1.0)],
        "ban": [],
        "merge_content": [("model", "gpt-6-luna"), ("prompt", ""), ("cluster_prompt", "")],
    }

    def __init__(self, app_state: "AppState", shared_ui_state: SharedUIState) -> None:
        self._app_state = app_state
        self._shared = shared_ui_state

    def _read_section(self, section: str) -> dict:
        assert self._app_state.config is not None
        result: list[object] = [{}]

        def on_val(ok: bool, err: str, val: object) -> None:
            result[0] = val if ok and isinstance(val, dict) else {}

        self._app_state.config.read_value(section, on_val)
        return result[0] if isinstance(result[0], dict) else {}  # type: ignore[return-value]

    def _write_section_and_restart(self, section: str, data: dict, is_cron_change: bool = False) -> None:
        assert self._app_state.config is not None
        self._app_state.config.write_value(
            section, data,
            lambda ok, err: logger.error("show_config: write_value error: %s", err) if not ok else None,
        )
        self._app_state.config.save(
            lambda ok, err: logger.error("show_config: config save error: %s", err) if not ok else None,
        )
        if is_cron_change:
            self._app_state.update_cron()
        logger.info("show_config: section %r saved, reloading pipeline", section)
        self._app_state.rebuild_pipeline(
            lambda ok, err: logger.error("show_config: reload error: %s", err) if not ok else None,
        )

    def _read_pipeline(self) -> list[dict]:
        assert self._app_state.config is not None
        result: list[object] = [{}]

        def on_val(ok: bool, err: str, val: object) -> None:
            result[0] = val if ok else {}

        self._app_state.config.read_value("pipeline", on_val)
        val = result[0]
        if isinstance(val, dict):
            return val.get("pipeline", [])  # type: ignore[return-value]
        return []

    def _write_pipeline_and_restart(self, stages: list[dict]) -> None:
        assert self._app_state.config is not None
        self._app_state.config.write_value(
            "pipeline", stages,
            lambda ok, err: logger.error("show_config: pipeline write error: %s", err) if not ok else None,
        )
        self._app_state.config.save(
            lambda ok, err: logger.error("show_config: pipeline save error: %s", err) if not ok else None,
        )
        logger.info("show_config: pipeline saved, reloading")
        self._app_state.rebuild_pipeline(
            lambda ok, err: logger.error("show_config: reload error: %s", err) if not ok else None,
        )

    def _field_value(self, section: str, data: dict, key: str) -> object:
        val = data.get(key)
        if val is None or (isinstance(val, str) and not val.strip()):
            default = self.SECTION_DEFAULTS.get(section, {}).get(key)
            if default is not None:
                return default
        return val

    @staticmethod
    def _coerce(value_str: str, type_hint: str) -> object:
        if type_hint == "int":
            return int(value_str)
        if type_hint == "float":
            return float(value_str)
        if type_hint == "bool":
            return value_str.strip().lower() in ("true", "1", "yes", "on")
        return value_str  # str

    @staticmethod
    def _infer_type(value: object) -> str:
        if isinstance(value, bool):
            return "bool"
        if isinstance(value, int):
            return "int"
        if isinstance(value, float):
            return "float"
        return "str"


# ── Helpers ────────────────────────────────────────────────────────────────────

def _fmt_seconds(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    m, sec = divmod(s, 60)
    return f"{m}m {sec:02d}s"


def _filter_by_category(sources_val: dict, category: str | None) -> list[str]:
    if category is None:
        return list(sources_val.keys())
    result: list[str] = []
    for sid, entries in sources_val.items():
        for entry in (entries if isinstance(entries, list) else [entries]):
            if isinstance(entry, dict) and entry.get("category") == category:
                result.append(sid)
                break
    return result
