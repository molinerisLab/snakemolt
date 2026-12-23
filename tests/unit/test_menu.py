import pytest

from snakemolt import cli, guide, menu


@pytest.fixture
def commands():
    return guide.command_parsers(cli.parser())


def screen(segments):
    """The segments as the rows of text they make."""
    rows = {}
    for segment in sorted(segments, key=lambda segment: (segment.row, segment.column)):
        rows[segment.row] = rows.get(segment.row, "").ljust(segment.column) + segment.text
    return "\n".join(rows.get(row, "") for row in range(max(rows, default=-1) + 1))


def listed_names(segments):
    return [
        segment.text.split()[-1]
        for segment in segments
        if segment.style in ("command", "selected", "unavailable") and segment.column < menu.LIST_WIDTH
    ]


def test_every_command_fits_a_default_terminal(commands):
    assert set(listed_names(menu.layout(commands, "derive", {}, 80, 24))) == set(commands)


def test_logo_appears_when_there_is_room(commands):
    segments = menu.layout(commands, "derive", {}, 80, menu.LOGO_HEIGHT)
    assert [segment.text for segment in segments if segment.style == "logo"] == menu.LOGO.splitlines()
    assert set(listed_names(segments)) == set(commands)


def test_selected_command_shows_its_guide(commands):
    text = screen(menu.layout(commands, "derive", {}, 80, 24))
    assert "derive PARENT CHILD" in text and "snakemolt derive base top10" in text and "--copy" in text


def test_long_guide_points_to_the_full_help(commands):
    assert "Full guide: snakemolt promote --help" in screen(menu.layout(commands, "promote", {}, 70, menu.MIN_HEIGHT))


def test_unavailable_command_is_marked_and_gives_its_reason(commands):
    unavailable = {"derive": "Needs an analysis: start with new.", "run": "Needs an analysis: start with new."}
    text = screen(menu.layout(commands, "derive", unavailable, 80, 24))
    assert "  > derive" in text and "  - run" in text and "Needs an analysis: start with new." in text


@pytest.mark.parametrize("name", guide.GUIDES)
@pytest.mark.parametrize("size", [(70, menu.MIN_HEIGHT), (80, 24), (80, menu.LOGO_HEIGHT), (200, 60), (69, 24), (80, 19), (20, 3), (1, 1)])
def test_nothing_is_drawn_outside_the_window(commands, name, size):
    width, height = size
    for segment in menu.layout(commands, name, {}, width, height):
        assert 0 <= segment.row < height and segment.column + len(segment.text) <= width


def test_small_window_asks_for_a_larger_one(commands):
    assert f"70x{menu.MIN_HEIGHT}" in screen(menu.layout(commands, "new", {}, 60, 15))


def test_unavailable_commands_outside_a_project_and_without_analyses(commands, make_project):
    assert set(menu.unavailable_commands(commands, None)) == set(commands) - {"init"}
    assert set(menu.unavailable_commands(commands, make_project())) == {
        "derive", "run", "show-config", "freeze", "promote", "delete", "override", "diff"}
    assert menu.unavailable_commands(commands, make_project({"config/base.yaml": "{}\n"})) == {}
