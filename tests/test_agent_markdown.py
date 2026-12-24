from dataclasses import replace

import pytest

from brindle import config, model_catalog, profiles
from brindle.agents import Definition, export_markdown, import_markdown, preview_markdown, save_definition


def test_round_trip_and_update_preview(tmp_path):
    draft = Definition("proofreader", 'Check "style" #3', "reviewer", "First paragraph.\n---\nSecond.")
    assert import_markdown(export_markdown(draft)) == draft
    update = replace(draft, instructions="Read the revised draft.")
    path = config.user_profiles_dir() / f"{draft.name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(export_markdown(draft), encoding="utf-8")
    with pytest.raises(ValueError):
        preview_markdown(str(tmp_path), export_markdown(update))
    preview = preview_markdown(str(tmp_path), export_markdown(update), update=draft.name)
    assert preview.expected_version and import_markdown(path.read_text(encoding="utf-8")) == draft
    assert preview.changes == {
        "instructions": (draft.instructions, update.instructions)}


def test_update_from_a_file_without_a_model_keeps_the_provider(tmp_path):
    codex = next(key for key, item in model_catalog.CATALOG.items() if item.provider == "codex")
    path = config.user_profiles_dir() / "coder.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: coder\nextends: developer\ndescription: Codes\nmodel: {codex}\nprovider: codex\n---\nCode.\n",
                    encoding="utf-8")
    preview = preview_markdown(str(tmp_path), "---\nname: coder\nextends: developer\ndescription: Codes\n---\nCode well.",
                               update="coder")
    saved = save_definition(str(tmp_path), preview.draft, expected_version=preview.expected_version,
                            resolve_policy=lambda: None, source="update")
    assert saved.saved
    profile = profiles.load_profile("coder", str(tmp_path))
    assert (profile.provider, profile.model) == ("codex", None)


@pytest.mark.parametrize("extra", [
    pytest.param("tools: Bash", marks=pytest.mark.variant("an unsupported header key must be rejected, not silently dropped")),
    "name: duplicate",
])
def test_reject_unsupported_or_ambiguous_header(extra):
    with pytest.raises(ValueError):
        import_markdown(f"---\nname: demo\ndescription: Demo\nrole: Reviews\n{extra}\n---\nRead.")


@pytest.mark.variant("A credential in the body, not the frontmatter, must not reach the draft or its export")
def test_credentials_in_body_do_not_travel_with_draft():
    draft = import_markdown("---\nname: demo\ndescription: Demo\nextends: developer\n---\n"
                            "Authorization: Bearer sample1234567890\nSummarize the report.")
    assert "sample1234567890" not in draft.instructions
    assert "sample1234567890" not in export_markdown(draft)
    assert "Summarize the report." in draft.instructions
