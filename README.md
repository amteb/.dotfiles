# dotfiles

zsh and tool configuration for macOS and Linux, linked into `$HOME` with GNU Stow. Packages come from a Homebrew `Brewfile`, so one command sets up a new machine.

## Install

```bash
git clone https://github.com/amteb/.dotfiles.git ~/.dotfiles
~/.dotfiles/scripts/setup.sh        # asks before each step
~/.dotfiles/scripts/setup.sh -y     # or: every step, no prompts
exec zsh -l
```

The repo must live at `~/.dotfiles`; `.zshrc` sources `$DOTFILES/.zsh/`.

`setup.sh` does, in order:

1. On Linux, installs Homebrew's prerequisites and zsh with apt, dnf or pacman.
2. Installs Homebrew if missing, then `brew bundle` from `Brewfile`.
3. Installs Claude Code if missing.
4. Sets up the git smudge/clean filters, links the dotfiles with `stow --no-folding`, and includes `.gitconfig.dotfiles` from `~/.gitconfig`.
5. Installs the pre-commit hooks and tmux plugins.
6. Offers to make zsh the login shell (interactive runs only).

It is safe to rerun. On NixOS it only stows; packages come from the system flake. CI runs `setup.sh -y` on clean macOS, Ubuntu and AlmaLinux on every push.

## What is here

| Path | What |
| --- | --- |
| `.zshenv` | Every zsh: XDG dirs, PATH, environment |
| `.zprofile` | Login shells: Homebrew, ssh-agent |
| `.zshrc`, `.zsh/` | Interactive: completions, aliases, functions, widgets, tool integrations |
| `.config/` | atuin, btop, cheat, gh, ghostty, git, glow, jj, karabiner, lazygit, linearmouse, neofetch, nvim, posting, starship, tmux |
| `.gitconfig.dotfiles` | Git settings, included from `~/.gitconfig` |
| `Brewfile` | Every tool the configs use; casks are macOS only |
| `scripts/` | Setup, git filters, commit helpers, sessionizers, pre-commit hooks ([scripts/README.md](scripts/README.md)) |
| `docs/` | [Shell functions](docs/functions.md), [scripts](docs/scripts.md), [pre-commit hooks](docs/PRE_COMMIT_HOOKS.md) |

## Day to day

```bash
sto <formula>          # brew install, add to Brewfile, commit, push
sto --cask <cask>      # same for a macOS cask
restow                 # re-link after adding files
just                   # list recipes: install, update, test, verify, health, clean
```

Machine-specific settings go in `~/.zshrc.local`, which login shells source if present. It is never committed.

## Smudge/clean filter

`.zshrc`, `.zshenv` and `.zprofile` keep `%%HOME%%`, `%%GIT_NAME%%` and `%%GIT_EMAIL%%` in the repo and the real values in the working tree. `setup.sh` configures the filter; `scripts/verify_filters.sh` checks it.

## Pre-commit

Hooks run gitleaks, shellcheck, stylua, yamllint, a zsh syntax check, and checks that no personal paths, names or emails are committed. Run all of them with `pre-commit run --all-files`. Details in [docs/PRE_COMMIT_HOOKS.md](docs/PRE_COMMIT_HOOKS.md).

## License

See [LICENSE.md](LICENSE.md).
