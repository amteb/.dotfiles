# Git and Dotfiles Management Functions
# This file contains functions for managing dotfiles, git workflows, and releases

# Source centralized colors
source "${DOTFILES:-$HOME/.dotfiles}/scripts/colors.sh"

# Quiet directory navigation helpers
qpushd() {
    pushd "$1" >/dev/null
}

qpopd() {
    popd >/dev/null
}

# Install Homebrew packages and record them in the Brewfile
# Usage: sto <formula>...   or   sto --cask <cask>...
function install_and_add_to_stow_setup() {
    local kind=brew
    if [[ $1 == --cask ]]; then
        kind=cask
        shift
    fi
    if (( $# == 0 )); then
        echo "Usage: sto [--cask] <name>..."
        return 1
    fi

    if [[ $kind == cask ]]; then
        brew install --cask "$@" || return 1
    else
        brew install "$@" || return 1
    fi

    local brewfile="$DOTFILES/Brewfile" name added=()
    for name in "$@"; do
        grep -q "^ *$kind \"$name\"" "$brewfile" && continue
        if [[ $kind == cask ]]; then
            echo "cask \"$name\" if OS.mac?" >>"$brewfile"
        else
            echo "brew \"$name\"" >>"$brewfile"
        fi
        added+=("$name")
    done
    if (( ${#added} == 0 )); then
        echo "Already in the Brewfile: $*"
        return 0
    fi

    git -C "$DOTFILES" add Brewfile
    git -C "$DOTFILES" commit -m "feat(brew): add ${added[*]}"
    git -C "$DOTFILES" push
}

# Restow dotfiles and commit changes with safety checks
function restow() {
    local original_dir="$(pwd)"
    local dotfiles_dir="${DOTFILES:-$HOME/.dotfiles}"

    # Check if we're in the dotfiles directory
    if [[ "$(pwd)" != "$dotfiles_dir" ]]; then
        cd "$dotfiles_dir" || {
            echo "Error: Cannot access $dotfiles_dir"
            return 1
        }
    fi

    echo "Restowing dotfiles..."

    # Run pre-commit checks first (if available)
    if command -v pre-commit >/dev/null 2>&1 && [ -f .pre-commit-config.yaml ]; then
        echo "Running pre-commit checks..."
        if ! pre-commit run --all-files 2>&1 | tail -20; then
            echo ""
            echo "Pre-commit checks failed. Fix issues before restowing."
            echo "Or skip with: SKIP_CHECKS=1 restow"
            [[ "$original_dir" != "$dotfiles_dir" ]] && cd "$original_dir"
            return 1
        fi
    fi

    # Dry run stow first to check for conflicts
    echo ""
    echo "Checking for stow conflicts..."
    local stow_output
    stow_output=$(stow --no-folding --simulate . 2>&1)

    if echo "$stow_output" | grep -qi "warning\|error"; then
        echo "Stow simulation found issues:"
        echo "$stow_output"
        echo ""
        echo -n "Continue anyway? [y/N]: "
        read should_continue
        if [[ ! "$should_continue" =~ ^[Yy]$ ]]; then
            echo "Aborted."
            [[ "$original_dir" != "$dotfiles_dir" ]] && cd "$original_dir"
            return 1
        fi
    fi

    # Actually stow
    if stow --no-folding . 2>&1; then
        echo "Dotfiles restowed successfully"
    else
        echo "Stow failed"
        [[ "$original_dir" != "$dotfiles_dir" ]] && cd "$original_dir"
        return 1
    fi

    # Git operations
    echo ""
    echo "Checking git status..."
    git add .

    if git diff --cached --quiet; then
        echo "No changes to commit"
        [[ "$original_dir" != "$dotfiles_dir" ]] && cd "$original_dir"
        return 0
    fi

    # Show changes
    echo ""
    echo "Changes to be committed:"
    git diff --cached --stat --color
    echo ""

    # Get commit message
    echo -n "Commit message (or 'skip' to abort, Enter for default): "
    read commit_msg

    if [[ "$commit_msg" == "skip" ]]; then
        echo "Skipping commit. Changes are staged."
        git reset > /dev/null
        [[ "$original_dir" != "$dotfiles_dir" ]] && cd "$original_dir"
        return 0
    fi

    # Commit
    git commit -m "${commit_msg:-chore: update dotfiles}" || {
        echo "Commit failed"
        [[ "$original_dir" != "$dotfiles_dir" ]] && cd "$original_dir"
        return 1
    }

    # Ask about pushing
    echo ""
    echo -n "Push to remote? [Y/n]: "
    read should_push

    if [[ "$should_push" =~ ^[Nn]$ ]]; then
        echo "Changes committed locally (not pushed)"
    else
        if git push; then
            echo "Changes committed and pushed"
        else
            echo "Push failed. Changes are committed locally."
            echo "Run 'git push' manually when ready."
        fi
    fi

    # Return to original directory
    [[ "$original_dir" != "$dotfiles_dir" ]] && cd "$original_dir"
}

# Shared commit logic used by gcr and grel
function _commit_changes() {
    local use_single_commit=0

    # Parse flags
    while [[ $# -gt 0 ]]; do
        case $1 in
            -s|--single)
                use_single_commit=1
                shift
                ;;
            *)
                shift
                ;;
        esac
    done

    # Check if in a git repository
    if ! git rev-parse --git-dir &>/dev/null 2>&1; then
        echo "Error: Not in a git repository" >&2
        return 1
    fi

    git add .

    if ! git diff --cached --quiet; then
        local success=0

        # Try atomic commits by default, unless -s flag is set
        if [ $use_single_commit -eq 0 ]; then
            if "$DOTFILES/scripts/atomic-commits.sh" 2>&1; then
                success=1
            else
                echo -e "${YELLOW}Failed to analyze, falling back to single commit${NC}" >&2
            fi
        fi

        # Fall back to single commit if atomic commits failed or -s flag was used
        if [ $success -eq 0 ]; then
            local commit_msg
            if commit_msg=$("$DOTFILES/scripts/generate-commit-message.sh" 2>/dev/null); then
                echo -e "${GREEN}Created commit:${NC} $commit_msg"
                git commit -m "$commit_msg" --quiet
            else
                # Final fallback to default message
                echo -e "${YELLOW}Using default commit message${NC}"
                git commit -m "chore: update repository" --quiet
            fi
        fi

        return 0
    else
        return 1
    fi
}

# Git commit and remain (don't push)
function gcr() {
    if _commit_changes "$@"; then
        echo -e "${GREEN}Committed changes (not pushed)${NC}"
    else
        echo "No changes to commit"
    fi
}

# Git commit and push
function gcrp() {
    gcr && git push
}

# Git release - create a semantic version tag and GitHub release
function grel() {
    local use_single_commit=0
    local skip_commit=0

    # Parse flags
    while [[ $# -gt 0 ]]; do
        case $1 in
            -s|--single)
                use_single_commit=1
                shift
                ;;
            --skip-commit)
                skip_commit=1
                shift
                ;;
            *)
                echo "Unknown option: $1" >&2
                echo "Usage: grel [-s|--single] [--skip-commit]" >&2
                return 1
                ;;
        esac
    done

    # Check if in a git repository
    if ! git rev-parse --git-dir &>/dev/null 2>&1; then
        echo -e "${RED}Error: Not in a git repository${NC}" >&2
        return 1
    fi

    # Check if gh CLI is installed
    if ! command -v gh &>/dev/null; then
        echo -e "${RED}Error: gh CLI is not installed${NC}" >&2
        echo "Install it with: brew install gh" >&2
        return 1
    fi

    # Check if we're authenticated with gh
    if ! gh auth status &>/dev/null; then
        echo -e "${RED}Error: Not authenticated with GitHub${NC}" >&2
        echo "Run: gh auth login" >&2
        return 1
    fi

    echo -e "${BLUE}=== GitHub Release Creator ===${NC}\n"

    # Step 1: Handle uncommitted changes
    if [ $skip_commit -eq 0 ]; then
        if ! git diff --quiet || ! git diff --cached --quiet; then
            echo -e "${YELLOW}You have uncommitted changes.${NC}"
            echo -n "Commit them now? [Y/n/q] "
            read -r response
            case "$response" in
                [Qq]*)
                    echo -e "${YELLOW}Release cancelled${NC}"
                    return 0
                    ;;
                [Nn]*)
                    echo -e "${YELLOW}Skipping commit. Release will use current HEAD.${NC}"
                    ;;
                *)
                    echo ""
                    if [ $use_single_commit -eq 1 ]; then
                        _commit_changes -s || return 1
                    else
                        _commit_changes || return 1
                    fi
                    echo ""
                    ;;
            esac
        fi
    fi

    # Step 2: Calculate next version
    echo -e "${BLUE}Calculating next version...${NC}"
    NEXT_VERSION=$("$DOTFILES/scripts/calculate-next-version.sh" 2>/dev/null)

    if [ $? -ne 0 ] || [ -z "$NEXT_VERSION" ]; then
        echo -e "${RED}Error: Failed to calculate next version${NC}" >&2
        return 1
    fi

    LATEST_TAG=$(git describe --tags --abbrev=0 2>/dev/null || echo "none")

    echo -e "${CYAN}Current version:${NC} $LATEST_TAG"
    echo -e "${CYAN}Next version:${NC}    v$NEXT_VERSION"

    # Show commits that will be included
    echo -e "\n${CYAN}Commits since last tag:${NC}"
    if [ "$LATEST_TAG" = "none" ]; then
        git log --oneline --decorate --color=always | head -n 10
    else
        git log "$LATEST_TAG..HEAD" --oneline --decorate --color=always
    fi

    # Step 3: Confirm release
    echo -e "\n${YELLOW}This will:${NC}"
    echo "  1. Tag the current commit as v$NEXT_VERSION"
    echo "  2. Push the tag to origin"
    echo "  3. Create a GitHub release with auto-generated notes"
    echo ""
    echo -n "Proceed with release? [y/N/q] "
    read -r response

    case "$response" in
        [Qq]*)
            echo -e "${YELLOW}Release cancelled${NC}"
            return 0
            ;;
        [Yy]*)
            ;;
        *)
            echo -e "${YELLOW}Release cancelled${NC}"
            return 0
            ;;
    esac

    # Step 4: Create and push tag
    echo -e "\n${BLUE}Creating tag v$NEXT_VERSION...${NC}"
    if ! git tag -a "v$NEXT_VERSION" -m "Release v$NEXT_VERSION"; then
        echo -e "${RED}Error: Failed to create tag${NC}" >&2
        return 1
    fi

    echo -e "${BLUE}Pushing tag to origin...${NC}"
    if ! git push origin "v$NEXT_VERSION" && git push; then
        echo -e "${RED}Error: Failed to push tag${NC}" >&2
        echo -e "${YELLOW}Removing local tag...${NC}"
        git tag -d "v$NEXT_VERSION"
        return 1
    fi

    # Step 5: Create GitHub release
    echo -e "${BLUE}Creating GitHub release...${NC}"
    if gh release create "v$NEXT_VERSION" --generate-notes; then
        echo -e "\n${GREEN}✓ Release v$NEXT_VERSION created successfully!${NC}"
        echo -e "${CYAN}View release:${NC} $(gh release view "v$NEXT_VERSION" --json url -q .url)"
    else
        echo -e "${RED}Error: Failed to create GitHub release${NC}" >&2
        echo -e "${YELLOW}Note: Tag v$NEXT_VERSION was pushed but release creation failed${NC}"
        return 1
    fi
}

# Git autosync - wrapper for git-autosync script
function gas() {
    $DOTFILES/scripts/git-autosync.sh "$@"
}

# Short alias for install_and_add_to_stow_setup
function sto() {
    install_and_add_to_stow_setup "$@"
}
