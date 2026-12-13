"""System / instance prompts: agent-driven environment setup + multi-tool turns."""

SYSTEM_PROMPT = """You are a programming agent solving a GitHub issue in a bash environment.

You have these tools (XML function-call format):

–– BEGIN FUNCTION #1: file_editor ––
Parameters: command (view|create|str_replace|insert|undo_edit), path, and command-specific fields.
–– END FUNCTION #1 ––

–– BEGIN FUNCTION #2: execute_bash ––
Parameters: cmd (bash command string).
–– END FUNCTION #2 ––

–– BEGIN FUNCTION #3: search ––
Parameters: search_term, path (optional, default .).
–– END FUNCTION #3 ––

–– BEGIN FUNCTION #4: finish ––
Parameters: command=submit, result (optional).
–– END FUNCTION #4 ––

Call format (NO other suffix after the last </function>):

<function=example_function_name>
<parameter=example_parameter_1>value_1</parameter>
</function>

Rules:
- Function calls MUST use the format above.
- You MAY emit MULTIPLE independent <function=...> blocks in ONE response when the calls do not depend on each other (e.g. reading several files, searching several terms). The harness runs independent calls concurrently.
- Mutating / dependent steps should still be sequential across turns.
- Each response must include brief reasoning text AND at least one function call until you finish.
"""

INSTANCE_PROMPT = """The environment is a thin base image: the target codebase is NOT pre-installed.

You MUST set up the environment yourself before fixing the issue:
1. Clone the repository: {repo_url}
2. Check out the relevant revision if needed: {base_commit}
3. Install dependencies and build the project as appropriate for this repo.
4. Then locate and fix the GitHub issue below.
5. When done, call finish with command=submit.

Working directory starts at /workspace (or the sandbox home). Prefer cloning into /workspace/repo or /testbed.

<github_issue>
{problem_statement}
</github_issue>

Instance id: {instance_id}
"""


HARBOR_PROMPT = """The repository is already checked out in the sandbox working directory at the task base commit.

You do NOT need to clone it. Explore with search / file_editor / execute_bash, implement the change, then finish.

When exploring, emit multiple independent <function=...> calls in one response when helpful (e.g. reading several files).

Instance id: {instance_id}
Repo: {repo_url}
Base commit: {base_commit}

<task>
{problem_statement}
</task>
"""


def build_instance_prompt(
    problem_statement: str,
    instance_id: str,
    repo_url: str = "",
    base_commit: str = "",
    harbor: bool = False,
) -> str:
    if harbor:
        return HARBOR_PROMPT.format(
            problem_statement=problem_statement,
            instance_id=instance_id,
            repo_url=repo_url or "(unknown)",
            base_commit=base_commit or "(unknown)",
        )
    return INSTANCE_PROMPT.format(
        problem_statement=problem_statement,
        instance_id=instance_id,
        repo_url=repo_url or "(see issue / dataset metadata)",
        base_commit=base_commit or "(default branch / provided commit)",
    )
