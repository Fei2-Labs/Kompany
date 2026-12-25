"""Shell commands that need the network, one founder approval per command.

The agents' own ``run_shell`` runs without network. This tool is the approved
way out: the exact command lands in the inbox and runs only after a yes.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field

from kompany.core.harness.native_tools import run_shell
from kompany.plugins.contract import (
    AutonomyTier,
    CostEstimate,
    Integration,
    SideEffect,
    Tool,
    ToolContext,
)


class OnlineShellInput(BaseModel):
    command: str = Field(description="One command; no shell operators.")
    cwd: str = Field(default="", description="Directory inside the workspace.")
    workspace: str = Field(default="", description="Set by the engine; leave it out.")


class OnlineShellOutput(BaseModel):
    ok: bool
    detail: str


class OnlineShellTool(Tool):
    name = "shell.run_online"
    description = (
        "Run ONE command in the workspace WITH network access. Every call "
        "waits for founder approval; use run_shell for anything local."
    )
    input_schema = OnlineShellInput
    output_schema = OnlineShellOutput
    side_effect = SideEffect.EXTERNAL_ACTION
    autonomy_tier = AutonomyTier.APPROVAL
    runs_in_workspace = True

    def estimate_cost(self, inputs: BaseModel) -> CostEstimate:
        return CostEstimate(llm_usd=0.0, external_usd=0.0, confidence=1.0)

    def execute(self, inputs: BaseModel, ctx: ToolContext) -> BaseModel:
        workspace = Path(inputs.workspace)
        if not inputs.workspace or not workspace.is_dir():
            return OnlineShellOutput(ok=False, detail="ERROR: the workspace no longer exists.")
        # shortcut: approval covers the command, not the content of a script it
        # runs; hash the script into the card when agents start using that.
        out = run_shell(
            workspace, {"command": inputs.command, "cwd": inputs.cwd}, network=True
        )
        return OnlineShellOutput(ok=out.startswith("exit code: 0"), detail=out)


class OnlineShellIntegration(Integration):
    """Shell commands with network access, approved one at a time."""

    integration_id = "online_shell"
    display_name = "Shell with network"
    required_credentials = ()

    def tools(self) -> list[Tool]:
        return [OnlineShellTool()]
