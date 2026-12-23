# Command menu

`snakemolt` without a command opens a `curses` menu. `guide.py` holds the guide texts and feeds both the menu and every command's `--help`, replacing the description that `promote` had of its own. `menu.py` draws the screen and returns a command name. `command_form.py` asks for arguments and options and returns an argument list after an explicit `y`. `cli.main` passes that list back to itself, so the command runs as if typed.

The subcommand is no longer required by `argparse`. Without a usable terminal the old missing-command error is raised by hand. An unknown option without a command now reports "unrecognized arguments" (status still 2). Every positional argument has help text. Arguments and options are read from the parser through its private `_actions`, in three functions of `guide.py`.

The menu follows the window by checking its size five times a second. It cannot rely on the resize signal: `readline`, loaded for the questions, takes it over and sets `LINES` and `COLUMNS`. Those variables are unset again before the command runs.
