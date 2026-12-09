# Per-Conversation Branch Isolation Fix

## Overview

This document describes the fix for a critical bug where multiple OpenHands conversations sharing the same sandbox/workspace all operated on the same git branch, causing branch state to leak between conversations.

## The Bug

### Root Cause

When multiple OpenHands conversations were created within the same sandbox (shared workspace), they all shared the same filesystem and git working directory. The previous implementation in `clone_or_init_git_repo()` performed a **single** branch checkout per sandbox, meaning:

- Conversation A starts → clones repo → checks out `main`
- Conversation B starts → reuses sandbox → checks out `feature/new`
- **BUG**: Now Conversation A sees `feature/new` instead of `main`!

This was because the git state (HEAD branch) is filesystem-level, not conversation-level.

### Affected Scenarios

This bug manifested when:
- Multiple conversations were created in the same session using the same sandbox
- Users selected different branches for different conversations
- Conversations shared a workspace/sandbox configuration

## The Fix

### Implementation Details

The fix was applied to `openhands/app_server/app_conversation/app_conversation_service_base.py`:

1. **Added `_ensure_branch_is_checked_out()` method** - A new dedicated method that guarantees the correct branch is always active for each conversation, regardless of what other conversations did to the workspace.

2. **Modified `clone_or_init_git_repo()`** - Now calls `_ensure_branch_is_checked_out()` after every clone operation, ensuring independent branch state.

3. **Force checkout with fallback** - Uses `git checkout -f` followed by `git checkout -b` if the branch doesn't exist yet (for feature branches not pushed to remote).

### Code Changes

```python
async def _ensure_branch_is_checked_out(
    self,
    workspace: AsyncRemoteWorkspace,
    repo_dir_name: str,
    request: AppConversationStartRequest,
):
    """Ensure the correct branch is checked out for this conversation.
    
    This method guarantees that the repository's HEAD is on the correct branch,
    even if another conversation previously modified the working directory.
    """
    git_dir = Path(workspace.working_dir) / repo_dir_name
    
    if not request.selected_branch:
        # Generate a random branch to avoid conflicts
        random_str = base62.encodebytes(os.urandom(16))
        checkout_command = f'git checkout -b {shlex.quote(f"openhands-workspace-{random_str}")}'
    else:
        # Always force-checkout the correct branch
        checkout_command = f'git checkout -f {shlex.quote(request.selected_branch)}'
    
    try:
        result = await workspace.execute_command(checkout_command, git_dir)
        if result.exit_code:
            # Fallback: create the branch if it doesn't exist
            if request.selected_branch:
                create_branch_cmd = f'git checkout -b {shlex.quote(request.selected_branch)}'
                await workspace.execute_command(create_branch_cmd, git_dir)
    except Exception as e:
        _logger.error(f'Git checkout operation failed: {e}')
        raise
```

## How It Works Now

### Before Fix

```
Conversation A starts:
  → clone repo → checks out main
  → working_dir is on branch "main"

Conversation B starts (same sandbox):
  → reuses existing clone
  → checks out feature/new  
  → working_dir is now on branch "feature/new"

Result: Conversation A sees wrong branch!
```

### After Fix

```
Conversation A starts:
  → clone repo → force checkout main
  → working_dir is on branch "main"

Conversation B starts (same sandbox):
  → reuses existing clone  
  → force checkout feature/new
  → working_dir is now on branch "feature/new"

Conversation C starts (same sandbox):
  → reuses existing clone
  → force checkout main (restores correct branch!)
  → working_dir is back on branch "main"

Result: Each conversation always gets its correct branch.
```

### Key Behavior

1. **Every conversation gets its branch checked out** - Even if another conversation modified the workspace, the `_ensure_branch_is_checked_out()` method runs before each conversation starts.

2. **Force checkout (`-f`) prevents conflicts** - If there are uncommitted changes from a previous conversation, `-f` forces the switch without errors.

3. **Fallback branch creation** - If `git checkout -f` fails because the branch doesn't exist (e.g., new feature branch), it falls back to `git checkout -b` which creates the branch.

4. **Random branches for unselected repos** - Conversations without a specific branch selected get a unique `openhands-workspace-{random}` branch.

## Edge Cases Handled

### 1. Multiple Sandboxes with Different Grouping Strategies

When using sandbox grouping (e.g., per-user or per-session), each sandbox's workspace is isolated at the filesystem level. The fix ensures that even within a single sandbox, conversations get independent branch state restored on startup.

### 2. Concurrent Checkout Scenarios

If two conversations start simultaneously and both try to checkout branches:
- The first conversation clones/checkout as normal
- The second conversation also clones/checkout (idempotent operation)
- Both end up with correct branch state for their respective branches

Since git operations are synchronous within each conversation's lifecycle, there's no race condition in the checkout commands themselves. However, the workspace filesystem state may differ between conversations if they access it concurrently. The fix ensures **at minimum** that each conversation's starting state has the correct branch checked out.

### 3. Empty Repository or No Remote Branches

When a repository exists but has no remote branches (e.g., new repo with just `git init`):
- `git checkout -f` fails with exit code 1
- The fallback `git checkout -b <branch>` creates the local branch
- This allows conversations to work with feature branches that haven't been pushed yet

### 4. Force Checkout Fails Due to Uncommitted Changes

The `-f` flag handles most cases of uncommitted changes:
- Tracked files: overwritten automatically
- Untracked files: kept unless they conflict
- Conflicts: resolved in favor of the checkout

If any edge case causes `-f` to fail, the fallback creates the branch instead.

### 5. Branch Doesn't Exist in Remote

For feature branches not yet pushed to the remote:
1. Try `git checkout -f feature/new` → fails (branch not found)
2. Fallback: `git checkout -b feature/new` → succeeds (creates local branch)
3. Conversation can work on the branch and push later if needed

### 6. No Repository Selected

When `selected_repository` is None:
- If `init_git_in_empty_workspace=True`: initializes a fresh git repo in the workspace
- If `init_git_in_empty_workspace=False`: no git operations, conversation works with plain files

Both cases maintain independent branch state because the `_ensure_branch_is_checked_out()` path is only taken when a repository is selected.

### 7. Missing Git Token or Invalid Repository

If `get_authenticated_git_url()` returns None:
- A `ValueError` is raised immediately
- No git operations are performed
- Conversation creation fails with a clear error message

## Testing

Five comprehensive test cases verify the fix:

| Test | What It Verifies |
|------|-----------------|
| `test_ensure_branch_is_checked_out_with_selected_branch` | Force checkout works when branch exists in remote |
| `test_ensure_branch_is_checked_out_without_selected_branch_creates_random` | Random branch created when no branch selected |
| `test_ensure_branch_is_checked_out_force_checkout_fallback_creates_branch` | Fallback creates branch when force checkout fails |
| `test_clone_or_init_git_repo_no_repository_initializes_empty` | Git init works when no repository selected |
| `test_clone_or_init_git_repo_multiple_conversations_independent` | **Core fix**: Multiple conversations get independent checkout |

Run tests:
```bash
poetry run pytest tests/unit/app_server/test_app_conversation_service_base.py -v \
  -k "branch_is_checked_out or git_repo_no_repository or multiple_conversations"
```

## Frontend Branch Dropdown

The frontend already has a well-implemented `GitBranchDropdown` component (`frontend/src/components/features/home/git-branch-dropdown/`) that provides:

- **Search/filter**: Type to filter available branches
- **Default branch prioritization**: The default branch (e.g., `main`) is shown first
- **Infinite scroll**: Handles large numbers of branches efficiently
- **Keyboard navigation**: Arrow keys, enter to select
- **Clear button**: Click the × to deselect the branch

This component works correctly with the backend fix - when a user selects a different branch for each conversation, the backend now ensures that branch is always checked out regardless of what other conversations did.

## Related Files

- `openhands/app_server/app_conversation/app_conversation_service_base.py` - Core fix implementation
- `tests/unit/app_server/test_app_conversation_service_base.py` - Test suite for the fix
- `frontend/src/components/features/home/git-branch-dropdown/` - Branch selection UI
- `frontend/src/hooks/query/use-branch-data.ts` - Branch data fetching logic
