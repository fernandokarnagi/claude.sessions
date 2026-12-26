"""
The prompt a workflow sends, before n8n_calls adds the call command.
"""

from server import workflows

AGENT = {"name": "Builder", "description": "Write the code"}


def wf(instructions=""):
    return {"title": "Feature delivery", "instructions": instructions}


def test_the_prompt_names_the_workflow_and_the_agent():
    text = workflows.compose(wf(), AGENT)
    assert text.startswith("# Workflow: Feature delivery\n\n"
                           "Use the n8n agent Builder — Write the code\n\n")
    assert text.rstrip().endswith(workflows.DEFAULT_INSTRUCTIONS)


def test_own_instructions_replace_the_default():
    text = workflows.compose(wf("Check docs/spec.md."), AGENT)
    assert text.rstrip().endswith("Check docs/spec.md.")
    assert workflows.DEFAULT_INSTRUCTIONS not in text
