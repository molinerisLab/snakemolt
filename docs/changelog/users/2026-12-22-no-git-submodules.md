# Git submodules are no longer supported

A module is now always an ordinary folder of your project. If the project's repository contains a Git submodule, `run`, `check` and the commands that change analyses stop, name the folder and explain how to track its files in the project. See [Modules and Git submodules](../../tutorial/reference.md#modules-and-git-submodules).

This also catches a common accident. If you download a module with `git clone` into your project and then use `git add`, Git records only a reference to it: your commits would not contain the module's files, and nothing would tell you.
