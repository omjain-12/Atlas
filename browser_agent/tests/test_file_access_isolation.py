from unittest.mock import Mock

from browser_agent.execution import BrowserExecutionController
from browser_agent.models import BrowserAgentState, BrowserObservation, BrowserTask, ToolCall
from browser_agent.tools.base import ToolRuntime
from browser_agent.tools.registry import BrowserToolRegistry


def _make_registry(tmp_path, context=None):
    page = Mock()
    page.url = "https://trusted.example/form"
    page.title.return_value = "Trusted"
    page.is_closed.return_value = False
    session = Mock()
    session.get_active_page.return_value = page
    session.get_pages.return_value = [page]
    attempt_dir = tmp_path / "attempt_1"
    registry = BrowserToolRegistry(session, attempt_dir=attempt_dir, context=context)
    return registry, session, page


def test_replace_and_write_cannot_modify_inputs_or_retained(tmp_path):
    staged_src = tmp_path / "source.txt"
    staged_src.write_text("Immutable input text", encoding="utf-8")
    context = {
        "input_grants": [
            {
                "grant_id": "grant_1",
                "artifact_id": "art_1",
                "delivery_mode": "staged_readonly_file",
                "allowed_operations": ["read_local"],
                "display_name": "source.txt",
                "staged_rel_path": "inputs/s1_v1_source.txt",
                "staged_path": str(staged_src),
            }
        ]
    }
    registry, _, _ = _make_registry(tmp_path, context=context)

    # Reading staged input succeeds
    read_res = registry.execute(
        ToolCall(tool_name="read_file", arguments={"file_name": "inputs/s1_v1_source.txt"})
    )
    assert read_res.success and read_res.output["text"] == "Immutable input text"

    # replace_file MUST fail on inputs/ (and by bare filename resolving to inputs/)
    rep_input = registry.execute(
        ToolCall(
            tool_name="replace_file",
            arguments={"file_name": "inputs/s1_v1_source.txt", "old_text": "Immutable", "new_text": "Hacked"},
        )
    )
    assert not rep_input.success
    rep_bare = registry.execute(
        ToolCall(
            tool_name="replace_file",
            arguments={"file_name": "s1_v1_source.txt", "old_text": "Immutable", "new_text": "Hacked"},
        )
    )
    assert not rep_bare.success

    # replace_file MUST fail on retained/ content
    retained_id = registry.runtime.retain({"hello": "world"})
    rep_ret = registry.execute(
        ToolCall(
            tool_name="replace_file",
            arguments={"file_name": f"{retained_id}.json", "old_text": "world", "new_text": "evil"},
        )
    )
    assert not rep_ret.success

    # write_file rejects inputs/ and runtime plumbing files
    assert not registry.execute(
        ToolCall(tool_name="write_file", arguments={"file_name": "inputs/new.txt", "content": "x"})
    ).success
    assert not registry.execute(
        ToolCall(tool_name="write_file", arguments={"file_name": "actions.jsonl", "content": "x"})
    ).success

    # Writable scratch/ file can be written and replaced cleanly
    assert registry.execute(
        ToolCall(tool_name="write_file", arguments={"file_name": "scratch/draft.md", "content": "alpha beta"})
    ).success
    assert registry.execute(
        ToolCall(
            tool_name="replace_file",
            arguments={"file_name": "scratch/draft.md", "old_text": "beta", "new_text": "gamma"},
        )
    ).success
    assert (registry.runtime.scratch_dir / "draft.md").read_text(encoding="utf-8") == "alpha gamma"


def test_source_id_inserts_exact_unicode_and_paragraph_breaks(tmp_path):
    exact_text = "Agenda — Zoë ✓\n\n1. Confirm room\n2. Check ₹750 budget"
    context = {
        "text_grants": {
            "art_t08": {"text": exact_text, "display_name": "calendar-agenda.txt"}
        }
    }
    registry, _, page = _make_registry(tmp_path, context=context)

    obs = BrowserObservation(observation_id="obs-1", url=page.url, title="Calendar")
    registry.bind(obs)
    handle = Mock()
    handle.evaluate.side_effect = lambda js: (
        True
        if "isConnected" in js
        else {"isPassword": False, "previous": "", "editable": True, "nativeOnly": False}
        if "isPassword" in js
        else exact_text
    )
    registry.runtime.handles[1] = handle

    res = registry.execute(
        ToolCall(
            tool_name="input",
            arguments={"element_ref": 1, "observation_id": "obs-1", "source_id": "art_t08"},
        )
    )
    assert res.success
    page.keyboard.insert_text.assert_called_once_with(exact_text)
    assert registry.runtime.evidence[res.output["evidence_id"]]["source_id"] == "art_t08"

    # Rejects unknown source_id
    bad = registry.execute(
        ToolCall(
            tool_name="insert_text",
            arguments={"source_id": "unknown_id"},
        )
    )
    assert not bad.success


def test_upload_handle_enforces_origin_and_supports_chooser_and_milestones(tmp_path):
    staged_src = tmp_path / "sheet.csv"
    staged_src.write_bytes(b"col\nval\n")
    context = {
        "input_grants": [
            {
                "grant_id": "grant_up_1",
                "artifact_id": "art_sheet",
                "delivery_mode": "upload_handle",
                "allowed_operations": ["read_local", "upload_to_origin"],
                "display_name": "sheet.csv",
                "media_type": "text/csv",
                "staged_rel_path": "inputs/s1_v1_sheet.csv",
                "staged_path": str(staged_src),
                "target_origin": "https://trusted.example",
            }
        ]
    }
    registry, _, page = _make_registry(tmp_path, context=context)
    obs = BrowserObservation(observation_id="obs-up", url=page.url, title="Upload")
    registry.bind(obs)

    file_input = Mock()
    file_input.evaluate.side_effect = lambda js: (
        True
        if "isConnected" in js
        else {"tag": "input", "type": "file"}
        if "tagName" in js
        else ["sheet.csv"]
    )
    registry.runtime.handles[3] = file_input

    # Authorized origin succeeds with separated milestones
    ok = registry.execute(
        ToolCall(
            tool_name="upload_file",
            arguments={"element_ref": 3, "observation_id": "obs-up", "upload_handle": "grant_up_1", "in_memory": True},
        )
    )
    assert ok.success
    assert ok.output["milestones"] == {
        "file_selected": True,
        "import_completed": False,
        "workbook_verified": False,
    }
    payload_sent = file_input.set_input_files.call_args[0][0]
    assert payload_sent["name"] == "sheet.csv"
    assert payload_sent["buffer"] == b"col\nval\n"

    # Changed origin rejects transfer
    page.url = "https://other-site.example/upload"
    obs2 = BrowserObservation(observation_id="obs-up-2", url=page.url, title="Other")
    registry.bind(obs2)
    registry.runtime.handles[3] = file_input
    bad_origin = registry.execute(
        ToolCall(
            tool_name="upload_file",
            arguments={"element_ref": 3, "observation_id": "obs-up-2", "upload_handle": "grant_up_1"},
        )
    )
    assert not bad_origin.success
    assert "origin mismatch" in bad_origin.error.message

    # Dynamic file chooser support on non-file-input button
    page.url = "https://trusted.example/upload"
    obs3 = BrowserObservation(observation_id="obs-up-3", url=page.url, title="Upload")
    registry.bind(obs3)
    button_handle = Mock()
    button_handle.evaluate.side_effect = lambda js: (
        True if "isConnected" in js else {"tag": "button", "type": "button"}
    )
    registry.runtime.handles[4] = button_handle
    chooser = Mock()
    cm = Mock()
    cm.__enter__ = Mock(return_value=Mock(value=chooser))
    cm.__exit__ = Mock(return_value=False)
    page.expect_file_chooser.return_value = cm

    chooser_res = registry.execute(
        ToolCall(
            tool_name="upload_file",
            arguments={"element_ref": 4, "observation_id": "obs-up-3", "upload_handle": "grant_up_1"},
        )
    )
    assert chooser_res.success
    assert chooser_res.output["milestones"]["file_selected"] is True
    chooser.set_files.assert_called_once()


def test_step_scoped_downloads_sync_only_completed_bytes(tmp_path):
    dl_file = tmp_path / "attempt_1" / "downloads" / "export.csv"
    dl_file.parent.mkdir(parents=True, exist_ok=True)
    dl_file.write_text("a,b\n1,2\n", encoding="utf-8")

    registry, session, _ = _make_registry(tmp_path)
    session.get_download_records.return_value = [
        {"path": str(tmp_path / "incomplete.tmp"), "completed": False},
        {
            "path": str(dl_file),
            "suggested_filename": "../../evil/export.csv",
            "url": "https://trusted.example/export.csv",
            "bytes": dl_file.stat().st_size,
            "sha256": ToolRuntime._sha256_file(dl_file),
            "completed": True,
        },
    ]
    state = BrowserAgentState(task=BrowserTask(objective="Download export"))
    BrowserExecutionController._sync_browser_downloads(state, registry)

    assert str(dl_file) in registry.runtime.artifacts
    assert all("incomplete" not in p for p in registry.runtime.artifacts)
    ev = list(registry.runtime.evidence.values())[0]
    assert ev["suggested_filename"] == "../../evil/export.csv"
    assert ev["sha256"] == ToolRuntime._sha256_file(dl_file)
