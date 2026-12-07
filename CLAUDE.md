# CLAUDE.md

Guidance for Claude Code in this repository.

## What this is

Public zsh and tool configuration for macOS and Linux, linked into `$HOME` with GNU Stow (`stow --no-folding .` from the repo root; one package, the repo itself). Packages come from `Brewfile`. On NixOS, packages come from the system flake and `scripts/setup.sh` only stows.

This repo is public. Never commit secrets, hostnames, account names, private paths, or anything about private infrastructure. Machine-specific settings go in `~/.zshrc.local` and other `*.local` files, which are not tracked.

## Commands

```bash
./scripts/setup.sh -y                 # set up a machine, unattended
stow --simulate --no-folding .        # check links without changing anything
./scripts/verify_filters.sh           # check the smudge/clean filters
pre-commit run --all-files            # every hook
./scripts/health.sh                   # installation health
just                                  # list the justfile recipes
```

## Layout

- `.zshenv` (every zsh: XDG dirs, PATH, env), `.zprofile` (login: Homebrew, ssh-agent), `.zshrc` (interactive), `.zsh/` (aliases, functions, completions, widgets, tool integrations).
- `.config/`: nvim (Kickstart based, custom modules in `lua/custom/`), tmux, ghostty, starship, atuin, jj, lazygit and others.
- `Brewfile`: every tool the configs use. Add with `sto <formula>` or `sto --cask <cask>`.
- `scripts/`: setup, git filters, commit helpers, sessionizers, pre-commit hooks (`scripts/hooks/`). See `scripts/README.md`; details in `docs/`.
- `.stow-local-ignore`: what is not linked (docs, scripts, repo tooling, all root `*.md`).

## Smudge/clean filter

`.zshrc`, `.zshenv` and `.zprofile` carry `filter=substitution` in `.gitattributes`. On commit, the real `$HOME`, `git config user.name` and `user.email` become `%%HOME%%`, `%%GIT_NAME%%` and `%%GIT_EMAIL%%`; on checkout they are restored. Edit those files with real values; run `scripts/verify_filters.sh` after changing them.

## Conventions

- Keep the three-file zsh split; guard every tool init with `command -v` so a shell starts cleanly before the Brewfile is installed.
- Use XDG paths and `$HOME`, never a literal home path.
- Conventional commits. Pre-commit hooks (gitleaks, shellcheck, stylua, yamllint, the custom checks) must pass.
- CI (`.github/workflows/setup.yml`) runs `scripts/setup.sh -y` on clean macOS, Ubuntu and AlmaLinux and checks that zsh starts with the tools on PATH.
