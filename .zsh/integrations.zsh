# External Tool Integrations
# This file contains initialization for third-party CLI tools

# jj (Jujutsu VCS) completion
if command -v jj &> /dev/null; then
    source <(COMPLETE=zsh jj)
fi

# Starship prompt
command -v starship >/dev/null && eval "$(starship init zsh)"

# direnv
command -v direnv >/dev/null && eval "$(direnv hook zsh)"

# Zoxide (smart cd)
command -v zoxide >/dev/null && eval "$(zoxide init zsh)"

# Opam (OCaml package manager)
# This section can be safely removed if not using OCaml
[[ -r "$HOME/.opam/opam-init/init.zsh" ]] && source "$HOME/.opam/opam-init/init.zsh" > /dev/null 2> /dev/null
