"""Create (or update) the hosted agent once, and save its IDs to state/agent.json.

Run again after changing the prompt, model or tools in variance/.
"""

import json
from pathlib import Path

import anthropic

from variance.agent import definition, fingerprint

CONFIG = Path(__file__).parent / "state" / "agent.json"


def main() -> None:
    client = anthropic.Anthropic()
    saved = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
    if saved.get("fingerprint") == fingerprint():
        print("Agent is already up to date.")
        return
    CONFIG.parent.mkdir(exist_ok=True)

    def save() -> None:
        CONFIG.write_text(json.dumps(saved, indent=2))

    if "environment_id" not in saved:
        # The agent has no sandbox tools, so its container gets no network access.
        env = client.beta.environments.create(
            name="budget-variance-agent",
            config={"type": "cloud", "networking": {
                "type": "limited", "allow_package_managers": False, "allow_mcp_servers": False}})
        saved["environment_id"] = env.id
        save()

    if "agent_id" in saved:
        agent = client.beta.agents.update(saved["agent_id"], **definition())
    else:
        agent = client.beta.agents.create(**definition())
    saved.update(agent_id=agent.id, agent_version=agent.version, fingerprint=fingerprint())
    save()
    print(f"Agent ready: {agent.id} (version {agent.version})")


if __name__ == "__main__":
    main()
