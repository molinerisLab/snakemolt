import pytest

from snakemolt import cli
from snakemolt.command_form import ask_command


@pytest.fixture
def project(make_project):
    return make_project({"config/base.yaml": "", "config/kid.yaml": ""})


def ask(*answers, name, project, global_options=(), prompts=None):
    """Run the questions of one command, ending the input when the answers run out."""
    remaining = iter(answers)

    def read_line(prompt):
        if prompts is not None:
            prompts.append(prompt)
        for answer in remaining:
            return answer
        raise EOFError

    return ask_command(cli.parser(), name, project, list(global_options), read_line)


def test_numbers_pick_analyses_and_options_follow(project, capsys):
    assert ask("1", "top10", "--copy", "y", name="derive", project=project) == ["derive", "base", "top10", "--copy"]
    assert "snakemolt derive base top10 --copy" in capsys.readouterr().out


def test_names_can_be_typed(project):
    assert ask("kid", "", "y", name="show-config", project=project) == ["show-config", "kid"]


def test_restore_takes_several_analyses_or_none(project):
    assert ask("1 kid", "", "y", name="restore", project=project) == ["restore", "base", "kid"]
    assert ask("", "", "y", name="restore", project=project) == ["restore"]


def test_command_without_arguments_only_asks_to_confirm(project):
    assert ask("y", name="tree", project=project) == ["tree"]


@pytest.mark.parametrize("answers", [("",), ("1", "", "n"), ("1", "", ""), ("1",)])
def test_empty_required_answer_refusal_and_end_of_input_go_back(project, answers):
    assert ask(*answers, name="show-config", project=project) is None


def test_number_outside_the_list_is_asked_again(project):
    assert ask("9", "2", "", "y", name="show-config", project=project) == ["show-config", "kid"]


@pytest.mark.parametrize("bad_options", ["--nope", "'unclosed", "--reuse-results --copy"])
def test_wrong_options_are_reported_and_the_questions_start_again(project, capsys, bad_options):
    answers = ("1", "top10", bad_options, "1", "top10", "", "y")
    assert ask(*answers, name="derive", project=project) == ["derive", "base", "top10"]
    assert capsys.readouterr().err


def test_answer_with_spaces_stays_one_argument(project, capsys):
    assert ask("my results/a b.tsv", "y", name="trace", project=project) == ["trace", "my results/a b.tsv"]
    assert "snakemolt trace 'my results/a b.tsv'" in capsys.readouterr().out


def test_global_options_come_first(project):
    assert ask("y", name="tree", project=project, global_options=["-C", "demo"]) == ["-C", "demo", "tree"]


def test_known_rules_and_fixed_choices_are_numbered(make_project):
    project = make_project(
        {"config/base.yaml": "", "workflow/Snakefile": "rule sort:\n    pass\nrule count:\n    pass\n"}
    )
    assert ask("1", "2", "", "y", name="override", project=project) == ["override", "base", "sort"]
    assert ask("2", "y", name="docs", project=project) == ["docs", "check"]


def test_snakemake_options_are_split_like_a_shell_line(project):
    answers = ("1", "-c1 --config 'label=a b'", "y")
    assert ask(*answers, name="run", project=project) == ["run", "base", "-c1", "--config", "label=a b"]


def test_run_options_prompt_says_that_cores_are_needed(project):
    prompts = []
    assert ask("1", "", "y", name="run", project=project, prompts=prompts) == ["run", "base"]
    assert "Snakemake options, such as -c1 (needed unless a profile sets the cores)> " in prompts


@pytest.mark.parametrize("answer", ["y", "Y", "yes", "YES", " Yes "])
def test_y_and_yes_in_any_case_confirm(project, answer):
    assert ask(answer, name="tree", project=project) == ["tree"]


@pytest.mark.parametrize("answer", ["", "n", "no", "ye", "yess"])
def test_any_other_answer_goes_back(project, answer):
    assert ask(answer, name="tree", project=project) is None


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


def test_home_folder_is_expanded_in_an_answer(home, capsys):
    assert ask("~/demo", "", "y", name="init", project=None) == ["init", f"{home}/demo"]
    assert f"snakemolt init {home}/demo" in capsys.readouterr().out


def test_home_folder_is_expanded_in_options(project, home, capsys):
    answers = ("1", "top10", "--from ~/clone", "y")
    assert ask(*answers, name="derive", project=project) == ["derive", "base", "top10", "--from", f"{home}/clone"]
    assert f"--from {home}/clone" in capsys.readouterr().out


def test_required_option_has_its_own_question(project, capsys):
    prompts = []
    answers = ("It's a try", "--dry-run", "y")
    assert ask(*answers, name="save", project=project, prompts=prompts) == ["save", "--message", "It's a try", "--dry-run"]
    assert prompts[0] == "message> " and "message: what you changed" in capsys.readouterr().out
    assert ask("", name="save", project=project) is None


def test_action_of_a_command_asks_its_own_questions(project):
    arguments = ["workspace", "add", "trial", "base", "--copy"]
    assert ask("1", "trial", "1", "--copy", "y", name="workspace", project=project) == arguments
    assert ask("add", "", name="workspace", project=project) is None
