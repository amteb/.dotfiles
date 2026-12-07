#!/usr/bin/env bash
# Set up these dotfiles on macOS or Linux: Homebrew, the Brewfile, Claude Code,
# stow, git include and filters, tmux plugins. Safe to rerun.
#   scripts/setup.sh       ask before each step
#   scripts/setup.sh -y    unattended: every step, no prompts
set -euo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
if [[ $REPO != "$HOME/.dotfiles" ]]; then
    echo "Clone this repo to ~/.dotfiles: .zshrc sources \$DOTFILES/.zsh from there." >&2
    exit 1
fi
YES=0
[[ ${1:-} == -y || ${1:-} == --yes ]] && YES=1

has() { command -v "$1" >/dev/null 2>&1; }

ask() {
    [[ $YES == 1 ]] && return 0
    printf '%s? [y/N] ' "$1"
    read -r reply
    [[ $reply =~ ^[Yy] ]]
}

load_brew() {
    local prefix
    for prefix in /opt/homebrew /usr/local /home/linuxbrew/.linuxbrew "$HOME/.linuxbrew"; do
        if [[ -x $prefix/bin/brew ]]; then
            eval "$("$prefix/bin/brew" shellenv)"
            return
        fi
    done
}

if [[ -e /etc/NIXOS ]]; then
    echo "NixOS: packages come from the system flake. Stowing only."
    (cd "$REPO" && stow --no-folding --target="$HOME" .)
    exit 0
fi

# Homebrew on Linux needs a compiler, git, curl and a few basics from the
# system; zsh comes from the system too so it is a valid login shell.
missing=0
for tool in gcc make curl file git zsh; do has "$tool" || missing=1; done
if [[ $OSTYPE == linux* && $missing == 1 ]] && ask "Install Homebrew prerequisites with the system package manager"; then
    if has apt-get; then
        sudo apt-get update
        sudo apt-get install -y build-essential procps curl file git zsh
    elif has dnf; then
        sudo dnf install -y --allowerasing gcc gcc-c++ make procps-ng curl file git zsh which tar
    elif has pacman; then
        sudo pacman -S --needed --noconfirm base-devel procps-ng curl file git zsh
    else
        echo "No apt-get, dnf or pacman: install a compiler, git, curl and zsh yourself."
    fi
fi

load_brew
if ! has brew && ask "Install Homebrew"; then
    if [[ $YES == 1 ]]; then
        NONINTERACTIVE=1 /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
    else
        /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
    fi
    load_brew
fi
has brew || { echo "Homebrew is required: https://brew.sh"; exit 1; }

if ask "Install the Brewfile"; then
    brew bundle --file="$REPO/Brewfile"
fi

if ! has claude && ask "Install Claude Code"; then
    curl -fsSL https://claude.ai/install.sh | bash
fi

if [[ -d $REPO/.git ]] && ask "Set up the git smudge and clean filters"; then
    (cd "$REPO" && sh scripts/setup_smudge_clean.sh)
fi

if ask "Stow the dotfiles into $HOME"; then
    # Stow will not replace plain files, such as a stock ~/.zshrc or one an
    # installer created; move them to a dated backup first.
    backup=$HOME/.dotfiles-backup/$(date +%Y%m%d-%H%M%S)
    (cd "$REPO" && stow --no-folding --target="$HOME" --simulate . 2>&1 || true) |
        sed -n -e 's/.* over existing target \(.*\) since neither a link nor a directory.*/\1/p' \
            -e 's/.*existing target is neither a link nor a directory: \(.*\)$/\1/p' |
        while IFS= read -r f; do
            mkdir -p "$backup/$(dirname "$f")"
            mv "$HOME/$f" "$backup/$f"
            echo "Moved ~/$f to $backup/$f"
        done
    (cd "$REPO" && stow --no-folding --target="$HOME" .)
fi

if [[ ! -f $HOME/.gitconfig ]] || ! grep -q '.gitconfig.dotfiles' "$HOME/.gitconfig"; then
    printf '[include]\n    path = %s/.gitconfig.dotfiles\n' "$HOME" >>"$HOME/.gitconfig"
    echo "Added .gitconfig.dotfiles to ~/.gitconfig"
fi

if has pre-commit && [[ -d $REPO/.git ]]; then
    (cd "$REPO" && pre-commit install)
fi

tpm=$HOME/.config/tmux/plugins/tpm
if has tmux && ask "Install tmux plugins"; then
    [[ -x $tpm/bin/install_plugins ]] || { rm -rf "$tpm"; git clone --depth 1 https://github.com/tmux-plugins/tpm "$tpm"; }
    # Plugins are public: a credential prompt means a bad name, so fail rather than wait.
    GIT_TERMINAL_PROMPT=0 TMUX_PLUGIN_MANAGER_PATH="$HOME/.config/tmux/plugins/" "$tpm/bin/install_plugins"
fi

zsh_path=$(command -v zsh || true)
if [[ -n $zsh_path && ${SHELL:-} != */zsh ]]; then
    if [[ $YES == 1 ]]; then
        echo "Default shell is ${SHELL:-unset}; to change it: chsh -s $zsh_path"
    elif ask "Make zsh your default shell"; then
        chsh -s "$zsh_path"
    fi
fi

echo "Setup complete. Open a new shell."
